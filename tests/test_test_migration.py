"""D8d: test migration clones the staging disks into <target>-test on the test subnet (fakes, no Prism)."""
import os, sys, tempfile, threading, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ev2ahv import target  # noqa: E402
from ev2ahv.state import State  # noqa: E402
from ev2ahv.workflow import Migration  # noqa: E402

G = 1 << 30


class FakeWriter:
    def __init__(self):
        self.offlined = []

    def offline(self, path):
        self.offlined.append(path)


class FakePrism:
    def __init__(self, existing=()):
        self.extra_owned, self.created, self.powered, self.deleted = set(), [], [], []
        self.vms = {n: {"extId": "x-" + n, "name": n} for n in existing}

    def cluster_id(self, name):
        return "c1"

    def subnet_id(self, name, cluster):
        return "sn-" + name

    def disk_ref(self, vm, disk):
        return {"vm": vm, "disk": disk}

    def vm_by_name(self, name):
        return self.vms.get(name)

    def create_vm(self, payload):
        self.created.append(payload)
        return "test-vm-1"

    def power(self, vm, action):
        self.powered.append((vm, action))

    def delete_vm(self, vm):
        self.deleted.append(vm)


def migration(prism, state, transfer="hotadd", test_subnet="ISOLATED"):
    m = Migration.__new__(Migration)
    m.p = {"name": "p", "disks": [{"name": "vda"}, {"name": "vdb"}],
           "nics": [{"subnet": "VLAN136", "mac": "50:6b:8d:00:00:01", "keep_mac": True}],
           "target": {"vm_name": "ev2ahv-x", "cluster": "C", "transfer": transfer, "test_subnet": test_subnet,
                      "sockets": 1, "cores": 2, "threads": 1, "memory_mib": 2048, "machine_type": "PC",
                      "firmware": "bios", "disk_bus": "scsi"}}
    m.prism, m.state, m.dry_run = prism, state, False
    m._writer = FakeWriter()
    m.lock = lambda: None
    m.writer_vm = lambda: "writer-1"
    m.device_for = lambda entry: entry["path"]
    state.set("staging", {d: {"disk_id": "d-" + d, "path": "/dev/" + d, "size": G} for d in ("vda", "vdb")})
    return m


class TestMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(setattr, target, "DATA", target.DATA)
        target.DATA = self.tmp.name
        self.state = State(os.path.join(self.tmp.name, "s.db"))

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_clone_on_test_subnet_with_new_macs(self):
        p = FakePrism()
        m = migration(p, self.state)
        r = m.test()
        self.assertEqual(r, {"test_vm": "test-vm-1", "name": "ev2ahv-x-test", "subnet": "ISOLATED", "subnets": ["ISOLATED"]})
        pay = p.created[0]
        self.assertEqual(pay["name"], "ev2ahv-x-test")
        self.assertEqual([n["networkInfo"]["subnet"]["extId"] for n in pay["nics"]], ["sn-ISOLATED"])
        self.assertNotIn("macAddress", pay["nics"][0]["backingInfo"])            # never the source's MAC
        refs = [d["backingInfo"]["dataSource"]["reference"] for d in pay["disks"]]
        self.assertEqual([(x["vm"], x["disk"]) for x in refs], [("writer-1", "d-vda"), ("writer-1", "d-vdb")])
        self.assertEqual(m._writer.offlined, ["/dev/vda", "/dev/vdb"])            # flushed before the clone
        self.assertEqual(p.powered, [("test-vm-1", "power-on")])
        self.assertIn("ev2ahv-x-test", p.extra_owned)
        self.assertEqual(self.state.get("test_vm"), "test-vm-1")
        self.assertEqual(m.p["target"]["vm_name"], "ev2ahv-x")                   # the real plan is untouched

    def test_nobody_can_rescan_while_the_disks_are_cloned(self):
        """Another VM's seed rescans when it adds its disk, and that brings an offline disk back."""
        def other_vm():
            try:
                with target.disk_lock(timeout=0.3):
                    got.append("rescanned")
            except RuntimeError:
                got.append("waits")

        def create_vm(payload):
            t = threading.Thread(target=other_vm)
            t.start()
            t.join()
            self.assertEqual(m._writer.offlined, ["/dev/vda", "/dev/vdb"])
            return "vm-1"
        got, p = [], FakePrism()
        m = migration(p, self.state)
        p.create_vm = create_vm
        m.test()
        self.state.set("cutover_step", "quiesced")          # the cutover, resumed after a restart before the clone
        m._writer.offlined.clear()
        m.source_stopped, m.create_plan = lambda: True, lambda: m.p
        m.p["sync"] = {}
        p.power = lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)       # far enough
        with self.assertRaises(KeyboardInterrupt):
            m.cutover()
        self.assertEqual(got, ["waits", "waits"])

    def test_refuses_without_a_test_subnet_and_never_uses_the_plan_subnet(self):
        """D30b: the old fallback put the clone on the production subnet, next to the running source."""
        p = FakePrism()
        with self.assertRaisesRegex(RuntimeError, "no test network"):
            migration(p, self.state, test_subnet=None).test()
        self.assertEqual(p.created, [])
        self.assertEqual(p.powered, [])

    def test_each_nic_gets_its_own_test_subnet(self):
        p = FakePrism()
        m = migration(p, self.state, test_subnet="ISOLATED")
        m.p["nics"] = [{"subnet": "VLAN136", "test_subnet": "T0", "mac": "50:6b:8d:00:00:01", "keep_mac": True},
                       {"subnet": "VLAN135", "mac": "50:6b:8d:00:00:02", "keep_mac": True}]
        m.test()
        self.assertEqual([n["networkInfo"]["subnet"]["extId"] for n in p.created[0]["nics"]], ["sn-T0", "sn-ISOLATED"])

    def test_refusals(self):
        with self.assertRaises(RuntimeError):
            migration(FakePrism(), self.state, transfer="image").test()
        with self.assertRaises(RuntimeError):
            migration(FakePrism(existing=["ev2ahv-x-test"]), self.state).test()
        m = migration(FakePrism(), self.state)
        self.state.set("staging", {})
        with self.assertRaises(RuntimeError):
            m.test()

    def test_discard_deletes_only_the_test_vm(self):
        p = FakePrism(existing=["ev2ahv-x-test", "ev2ahv-x"])
        m = migration(p, self.state)
        self.assertEqual(m.discard_test()["discarded"], "x-ev2ahv-x-test")
        self.assertEqual(p.deleted, ["x-ev2ahv-x-test"])
        self.assertEqual(migration(FakePrism(), self.state).discard_test()["discarded"], None)


if __name__ == "__main__":
    unittest.main()
