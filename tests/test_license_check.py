"""An expired everRun license: running VMs keep running but none can be started, so a rollback could not bring the source
back. Prep-check says so, cutover does not shut the source down, and rollback does not power off the AHV VM."""
import json, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ev2ahv.workflow import Migration  # noqa: E402

API = "/opt/venv/bin/python -I /opt/ev2ahv/app/ev2ahv/everrun_api.py --host 192.0.2.1 --user 'a b'"
EXPIRED = {"start_allowed": False, "type": "trial", "expires": 1798043507}


class FakeState(dict):
    def set(self, k, v):
        self[k] = v

    def event(self, *a, **k):
        pass


class FakePrism:
    def __init__(self, calls):
        self.calls = calls

    def power(self, vm, action):
        self.calls.append(action)

    def vm(self, vm):
        return {"powerState": "OFF"}

    def vm_by_name(self, name):
        return None


class LicenseCheckTest(unittest.TestCase):
    def mig(self, lic, source="stopped", start=True):
        m, self.calls = Migration.__new__(Migration), []
        power = {"status": f"{API} status 'vm 1'", "stop": f"{API} stop 'vm 1'"}
        if start:
            power["start"] = f"{API} start 'vm 1'"
        m.p = {"name": "x", "source": {"power": power}, "target": {"vm_name": "ev2ahv-x"}, "disks": []}
        m.state, m.prism, m.dry_run, m.lock = FakeState(target_vm="t", staging={"d": {}}), FakePrism(self.calls), False, lambda: None
        self.source = source

        def run(cmd):
            action = cmd[len(API):].split()[0]
            self.assertTrue(cmd.startswith(API + " "))
            self.calls.append(action)
            if action == "license":
                if isinstance(lic, Exception):
                    raise lic
                return json.dumps(lic)
            if action == "start":
                self.source = "running"
            return self.source
        m._source_run = run
        return m

    def grade(self, lic, **kw):
        return [c["status"] for c in self.mig(lic, **kw).license_checks()]

    def test_prep_check_grades(self):
        self.assertEqual(self.grade(EXPIRED), ["FAIL"])
        self.assertEqual(self.grade(EXPIRED, start=False), ["WARN"])     # a rollback leaves the source off
        self.assertEqual(self.grade(dict(EXPIRED, start_allowed=True)), ["PASS"])
        self.assertEqual(self.grade({"start_allowed": None}), ["WARN"])
        self.assertEqual(self.grade(RuntimeError("no answer")), ["WARN"])
        self.assertIn("trial license, expired 2026-12-23 16:31 UTC", self.mig(EXPIRED).license_checks()[0]["detail"])

    def test_other_power_commands_are_not_checked(self):
        for cmd in (None, "avcli vm-info vm | grep -i state", "/x/fake-source.sh status"):
            m = self.mig(EXPIRED)
            m.p["source"]["power"]["status"] = cmd
            self.assertEqual(m.license_checks(), [])
            self.assertEqual(self.calls, [])

    def test_cutover_leaves_the_source_running(self):
        m = self.mig(EXPIRED, source="running")
        m.prep_check = m.license_checks
        with self.assertRaisesRegex(RuntimeError, "license"):
            m.cutover()
        self.assertEqual(self.calls, ["license"])

    def test_rollback_leaves_the_ahv_vm_on(self):
        with self.assertRaisesRegex(RuntimeError, "AHV VM was not touched"):
            self.mig(EXPIRED).rollback()
        self.assertEqual(self.calls, ["license", "status"])

    def test_rollback_leaves_the_ahv_vm_on_when_everrun_does_not_answer(self):
        with self.assertRaises(RuntimeError):
            self.mig(RuntimeError("no answer")).rollback()
        self.assertEqual(self.calls, ["license"])

    def test_rollback_goes_on_when_no_start_is_refused(self):
        for lic, kw in ((dict(EXPIRED, start_allowed=True), {}), ({"start_allowed": None}, {}),
                        (EXPIRED, {"source": "running"}), (EXPIRED, {"start": False})):
            m = self.mig(lic, **kw)
            m.source_stopped = lambda: self.source == "stopped" and kw.get("start", True)   # no 300 s wait for a source left off
            m.rollback()
            self.assertIn("power-off", self.calls)


if __name__ == "__main__":
    unittest.main()
