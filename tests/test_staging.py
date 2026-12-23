"""Staging disks: a step must always get the disk it added, whatever other steps do to the writer at the same time,
and an attach that fails or is killed must not leave a disk behind."""
import fnmatch, json, os, signal, subprocess, sys, tempfile, threading, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE), os.path.join(os.path.dirname(HERE), "server")]
from disk_world import World, attach  # noqa: E402
from ev2ahv import target as tgt  # noqa: E402
from ev2ahv.credentials import Credentials  # noqa: E402
from ev2ahv.prism import Prism, PrismError, TaskFailed  # noqa: E402
from ev2ahv.state import State  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, tgt, "DATA", tgt.DATA)
        self.d = tgt.DATA = tmp.name
        self.w = World(self.d)

    def step(self, plan, size, *args):
        p = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "disk_world.py"), self.d, plan, str(size), *args],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.communicate)
        return p

    def disks(self):
        return {d["by"]: d for d in self.w.look()["disks"] if d["by"]}


class TwoProcesses(Base):
    def test_equal_size_disks_at_the_same_time(self):
        steps = {n: self.step(n, 20) for n in ("a", "b", "c")}
        for name, p in steps.items():
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)
            disk, path = json.loads(out)
            mine = self.disks()[name]
            self.assertEqual((disk, path), (mine["id"], "/by-id/" + mine["serial"]))
        self.assertEqual(tgt.pending_attaches(), {})

    def test_a_step_killed_while_it_holds_the_lock(self):
        p = self.step("killed", 20, "hang")
        deadline = time.time() + 30
        while not (tgt.pending_attaches().get("vm") or {}).get("disk_id"):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        self.assertRaises(RuntimeError, lambda: tgt.disk_lock(timeout=0.3).__enter__())    # it does hold it
        p.send_signal(signal.SIGKILL)
        p.wait()
        attach(self.w, "next", 20)
        self.assertEqual(list(self.disks()), ["p"])      # only the one attached by this process is left
        self.assertEqual(self.w.look()["log"], ["removed id-2"])


class OneProcess(Base):
    def test_an_offline_disk_that_comes_back_is_not_the_new_one(self):
        attach(self.w, "a", 20)
        self.w.offline("/by-id/S2")
        disk, path = attach(self.w, "b", 20)           # same size on purpose
        self.assertEqual((disk, path), ("id-3", "/by-id/S3"))

    def test_the_same_on_a_writer_without_a_claims_list(self):
        self.w.claimed = set
        self.test_an_offline_disk_that_comes_back_is_not_the_new_one()

    def test_one_that_comes_back_late_on_a_writer_without_a_claims_list(self):
        os.mkdir(os.path.join(self.d, "a"))
        attach(self.w, "a/state", 20)
        self.w.offline("/by-id/S2")
        self.w.claimed, rescan, n = set, self.w.rescan, []

        def late():                     # the first rescan does not find it, the next ones do
            n.append(1)
            if len(n) > 1:
                rescan()
        self.w.rescan = late
        self.assertEqual(attach(self.w, "b", 20), ("id-3", "/by-id/S3"))

    def test_an_offline_disk_that_comes_back_late_is_known_by_its_claim(self):
        dev = lambda n, s: {"name": n, "serial": s, "size": 20, "mountpoint": None}
        after = {"sdb": dev("sdb", "OLD"), "sdc": dev("sdc", "NEW")}
        self.assertEqual(tgt.pick_new_device({}, after, 20, {"OLD"})["serial"], "NEW")
        with self.assertRaises(RuntimeError):
            tgt.pick_new_device({}, after, 20)

    def test_a_reused_name_is_a_new_disk(self):
        dev = lambda s: {"sdb": {"name": "sdb", "serial": s, "size": 20, "mountpoint": None}}
        self.assertEqual(tgt.pick_new_device(dev("OLD"), dev("NEW"), 20)["serial"], "NEW")

    def test_a_failed_attach_removes_its_disk(self):
        self.w.hidden = True
        with self.assertRaisesRegex(RuntimeError, "did not appear"):
            attach(self.w, "a", 20, timeout=0.2)
        self.assertEqual(self.disks(), {})
        self.assertEqual(tgt.pending_attaches(), {})

    def test_a_disk_that_cannot_be_removed_now_is_removed_by_the_next_attach(self):
        self.w.hidden, remove = True, self.w.remove_vm_disk
        self.w.remove_vm_disk = lambda *a: (_ for _ in ()).throw(OSError("Prism is away"))
        with self.assertRaisesRegex(RuntimeError, "did not appear"):       # the first error, not the second
            attach(self.w, "a", 20, timeout=0.2)
        self.w.hidden, self.w.remove_vm_disk = False, remove
        attach(self.w, "a", 20)
        self.assertEqual(self.w.look()["log"], ["removed id-2"])

    def killed(self, disk_id, *sizes, **rec):
        """A record left by a killed step, and disks that turned up after it was written."""
        tgt._set_pending("vm", dict({"state": None, "disk": None, "size": 20, "disk_id": disk_id, "before": ["id-1"]}, **rec))
        ids = [self.w.put(None, s, by=f"x{i}") for i, s in enumerate(sizes)]
        tgt.settle_attach(self.w, "vm")
        self.assertEqual(tgt.pending_attaches(), {})
        return ids

    def test_killed_before_it_knew_the_disk(self):
        ids = self.killed(None, 20, 30, task="t")
        self.assertEqual(self.w.look()["log"], ["removed " + ids[0]])      # the 30 is somebody else's

    def test_nothing_is_removed_in_doubt(self):
        self.killed(None, 20, 20, task="t")
        self.assertEqual(self.w.look()["log"], [])

    def test_a_disk_somebody_else_added_stays_when_ours_was_never_asked_for(self):
        self.killed(None, 20)
        self.assertEqual(self.w.look()["log"], [])

    def test_the_same_when_prism_refused_ours(self):
        with mock.patch.object(self.w, "wait_task", side_effect=TaskFailed("no space")):
            self.killed(None, 20, task="t")
        self.assertEqual(self.w.look()["log"], [])

    def test_a_disk_that_prism_is_still_adding_is_not_forgotten(self):
        with mock.patch.object(self.w, "wait_task", side_effect=PrismError("timed out")):
            with self.assertRaises(PrismError):
                self.killed(None, task="t")
            with self.assertRaises(PrismError):
                attach(self.w, "a", 20)                 # not while another disk may turn up
        late = self.w.put(None, 20, by="late")
        attach(self.w, "a", 20)
        self.assertEqual(self.w.look()["log"], ["removed " + late])

    def test_the_task_is_on_record_before_the_wait(self):
        p, seen = Prism(Credentials("h", api_key="k")), []
        p._owned_vm = lambda *a, **k: ({"name": "w", "disks": []}, "e")
        p._call = lambda *a, **k: ({"data": {"extId": "t9"}}, {})
        p.wait_task = lambda ext, timeout: (_ for _ in ()).throw(PrismError(f"{ext} timed out after {seen}"))
        with self.assertRaisesRegex(PrismError, r"t9 timed out after \['t9'\]"):
            p.add_disk("vm", 20, on_task=seen.append)
        add = self.w.add_disk
        self.w.add_disk = lambda *a, on_task, **k: (on_task("t9"), seen.append(tgt.pending_attaches()["vm"]["task"]),
                                                    add(*a, on_task=lambda t: None, **k))[2]
        attach(self.w, "a", 20)
        self.assertEqual(seen, ["t9", "t9"])

    def test_killed_right_after_the_plan_recorded_it(self):
        st = State(os.path.join(self.d, "a.db"))
        st.set("staging", {"vda": {"disk_id": "id-2"}})
        st.close()
        self.killed("id-2", 20, state=os.path.join(self.d, "a.db"), disk="vda")
        self.assertEqual(self.w.look()["log"], [])


class SeedQueue(unittest.TestCase):
    def test_only_seeds_wait(self):
        from ev2ahv_server import live
        now = time.time()
        vm = lambda i, s, **k: dict({"id": i, "name": i, "status": s, "last_sync_at": now, "checks": []}, **k)
        vms = [vm("s1", "Seeding"), vm("s2", "Seeding"), vm("r", "Ready to Cutover", last_sync_at=0),
               vm("due", "Scheduled for Cutover", cutover_at=now - 1, last_sync_at=now - 5), vm("back", "Rolling Back"),
               vm("cut", "Cutover in Progress")]
        plan = {"id": "p", "name": "p", "started_at": 1.0, "prep": {}, "vms": vms, "schedule": {"resync_minutes": 60}}

        class Store:
            get = staticmethod(lambda kind, i: plan if kind == "plan" else None)
            all = staticmethod(lambda kind: [plan] if kind == "plan" else [])
            put = event = staticmethod(lambda *a, **k: None)
        w = live.Live(Store(), threading.RLock(), lambda p: p, lambda: None)

        def launch(p, v, steps, done, force=False):
            w.jobs[(p["id"], v["id"])] = {"action": steps[0], "proc": None, "cancelled": False}
        w.launch, w._follow_policy = launch, lambda *a: None

        class Jobs(dict):       # a job thread changes it at any moment
            def __contains__(s, k):
                self.assertTrue(w.lock._is_owned())
                return dict.__contains__(s, k)

            def values(s):
                self.assertTrue(w.lock._is_owned())
                return dict.values(s)
        w.jobs = Jobs()
        w.tick()
        w.tick()
        actions = {k[1]: j["action"] for k, j in w.jobs.items()}
        self.assertEqual(actions, {"s1": "seed", "r": "resync", "due": "cutover", "back": "rollback", "cut": "cutover"})
        self.assertEqual(vms[1]["phase"], live.SEED_WAITS)
        del w.jobs[("p", "s1")]
        vms[0]["status"] = "Ready to Cutover"
        w.tick()
        self.assertEqual(w.jobs[("p", "s2")]["action"], "seed")


class UnknownDisks(Base):
    def test_only_disks_no_listed_plan_knows(self):
        from ev2ahv_server import appliance, live
        self.addCleanup(setattr, live, "DATA", live.DATA)
        self.addCleanup(setattr, appliance.workflow, "DATA_DIR", appliance.workflow.DATA_DIR)
        appliance.workflow.DATA_DIR, live.DATA = self.d, os.path.join(self.d, "ui")
        os.makedirs(os.path.join(self.d, "ui", "p1"))
        with open(os.path.join(self.d, "ui", "p1", "v.yaml"), "w") as fh:
            fh.write("name: ui-listed-v\n")
        for name, disk in (("ui-listed-v", "id-2"), ("ui-deleted-v", "id-3")):
            st = State(os.path.join(self.d, name, "state.db"))
            st.set("staging", {"vda": {"disk_id": disk}})
            st.close()
        for _ in range(3):
            self.w.put(None, 20)
        got = appliance.unknown_disks(self.w.vm("vm"), [{"id": "p1", "vms": [{"id": "v"}, {"id": "never-started"}]}])
        self.assertEqual([(d["id"], d["engine_plan"]) for d in got], [("id-3", "ui-deleted-v"), ("id-4", None)])
        with mock.patch.object(appliance, "system_slots", lambda: {("SCSI", 3)}):       # what the guest itself knows
            got = appliance.unknown_disks(self.w.vm("vm"), [])
        self.assertEqual([d["id"] for d in got], ["id-1", "id-2", "id-3"])

    def test_the_system_disk_as_the_guest_sees_it(self):
        from ev2ahv_server import appliance
        f = os.path.join(self.d, "system-disks")
        with open(f, "w") as fh:
            fh.write("NFS_1_a\nsdc\n")
        links = {"/dev/disk/by-id/scsi-1NUTANIX_NFS_1_a": "/dev/sdb",
                 "/sys/block/sdb/device": "/sys/devices/pci0000:00/0000:00:05.0/virtio2/host0/target0:0:2/0:0:2:0",
                 "/sys/block/sdc/device": "/sys/devices/pci0000:00/0000:00:01.1/ata1/host1/target1:0:0/1:0:0:0"}
        with mock.patch.object(appliance, "SYSTEM_DISKS", f), \
                mock.patch.object(appliance.glob, "glob", lambda p: [k for k in links if fnmatch.fnmatch(k, p)]), \
                mock.patch.object(appliance.os.path, "realpath", lambda p: links.get(p, p)):
            self.assertEqual(appliance.system_slots(), {("SCSI", 2)})
        with mock.patch.object(appliance, "SYSTEM_DISKS", f + ".gone"):
            self.assertEqual(appliance.system_slots(), set())


if __name__ == "__main__":
    unittest.main()
