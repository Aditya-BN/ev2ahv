import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ev2ahv import builder, ngt, prism  # noqa: E402


class FakePrism:
    def __init__(self, states, mount_error=None):
        self.states, self.mount_error, self.calls = list(states), mount_error, []

    def ngt_status(self, vm_id):
        self.calls.append("status")
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def ngt_mount(self, vm_id):
        self.calls.append("mount")
        if self.mount_error:
            raise prism.PrismError(self.mount_error)
        return {"added": "cd1"}

    def ngt_unmount(self, vm_id, added=None):
        self.calls.append(("unmount", added))


class Win:
    def __init__(self, rc, out=""):
        self.rc, self.out = rc, out

    def ps(self, script):
        return self.rc, self.out, ""


NO = {"isInstalled": False, "isReachable": False}
YES = {"isInstalled": True, "isReachable": True, "version": "4.5.1"}


class Install(unittest.TestCase):
    def run_it(self, p, access, **kw):
        t = [0]
        def clock():
            t[0] += 1
            return t[0]
        return ngt.install(p, "vm", "windows", access, sleep=lambda s: None, clock=clock, **kw)

    def test_success_waits_for_prism_and_unmounts(self):
        p = FakePrism([NO, NO, YES])
        r = self.run_it(p, Win(0))
        self.assertEqual((r["status"], r["version"]), ("installed", "4.5.1"))
        self.assertEqual(p.calls[-1], ("unmount", "cd1"))

    def test_already_installed_does_nothing(self):
        p = FakePrism([YES])
        self.assertEqual(self.run_it(p, Win(0))["status"], "already")
        self.assertNotIn("mount", p.calls)

    def test_installer_failure_is_a_result_not_an_exception(self):
        p = FakePrism([NO])
        r = self.run_it(p, Win(1603, "setup.exe exit 1603"))
        self.assertEqual(r["status"], "failed")
        self.assertIn("1603", r["error"])
        self.assertEqual(p.calls[-1], ("unmount", "cd1"))   # still unmounted

    def test_mount_failure_is_a_result(self):
        r = self.run_it(FakePrism([NO], mount_error="no empty CD-ROM"), Win(0))
        self.assertEqual(r["status"], "failed")
        self.assertIn("CD-ROM", r["error"])

    def test_prism_never_reports_ngt(self):
        r = self.run_it(FakePrism([NO]), Win(0), wait=30)
        self.assertEqual(r["status"], "failed")
        self.assertIn("did not report", r["error"])


class Builder(unittest.TestCase):
    def plan(self, ngt_on):
        return {"name": "p", "target": {"vm_name": "ev2ahv-x", "sockets": 1, "cores": 1, "threads": 1, "memory_mib": 1024,
                                        "machine_type": "PC", "firmware": "bios", "disk_bus": "scsi"},
                "disks": [{"name": "d"}], "guest": {"ngt": ngt_on}}

    def test_empty_cdrom_only_when_ngt_is_on(self):
        on = builder.vm_payload(self.plan(True), "c", [(1024 ** 2, "r")], {})
        self.assertEqual(on["cdRoms"], [{"diskAddress": {"busType": "SATA", "index": 0}}])
        self.assertNotIn("cdRoms", builder.vm_payload(self.plan(False), "c", [(1024 ** 2, "r")], {}))


class Cutover(unittest.TestCase):
    def test_install_ngt_failure_does_not_raise_and_records_a_warning(self):
        from ev2ahv.workflow import Migration
        m = Migration.__new__(Migration)
        m.p = {"guest": {"os": "linux", "ngt": True}}   # no address
        events = []
        class S:
            def event(self, kind, **d): events.append((kind, d))
        m.state, m.prism = S(), None
        r = m.install_ngt("vm")
        self.assertEqual(r["status"], "failed")
        self.assertEqual(events[0][0], "ngt-warning")


if __name__ == "__main__":
    unittest.main()
