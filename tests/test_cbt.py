"""D5: dirty-bitmap tracker logic and the changed-block pass (no QEMU needed; tools/cbt_bench.py covers QEMU)."""
import os, sys, tempfile, unittest, unittest.mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ev2ahv import engine  # noqa: E402
from ev2ahv.cbt import BitmapLost, QemuBitmap, find_node, parse_map, ranges_to_chunks  # noqa: E402
from ev2ahv.readers import LocalReader  # noqa: E402
from ev2ahv.state import State  # noqa: E402
from ev2ahv.transport import BlockEndpoint, LocalTransport  # noqa: E402

C = 64 * 1024


class FakeQmp:
    def __init__(self):
        self.bitmaps, self.calls = [], []

    def __call__(self, execute, arguments=None):
        self.calls.append((execute, arguments))
        if execute == "query-block":
            return []
        if execute == "query-named-block-nodes":
            return [{"node-name": "disk0", "dirty-bitmaps": [{"name": n} for n in self.bitmaps]}]
        if execute == "block-dirty-bitmap-add":
            self.bitmaps.append(arguments["name"])
        if execute == "block-dirty-bitmap-remove":
            self.bitmaps.remove(arguments["name"])
        if execute == "transaction":
            for a in arguments["actions"]:
                if a["type"] == "block-dirty-bitmap-add":
                    self.bitmaps.append(a["data"]["name"])
        return {}


class TrackerTest(unittest.TestCase):
    def test_ranges_to_chunks(self):
        self.assertEqual(ranges_to_chunks([(0, 1), (C - 1, 2), (5 * C, C), (9 * C + 10, 0)], C), [0, 1, 5])

    def test_parse_map_takes_data_false_as_dirty(self):
        m = [{"start": 0, "length": 100, "data": True}, {"start": 100, "length": 50, "data": False}]
        self.assertEqual(parse_map(m), [(100, 50)])

    def test_rotate_names_and_lost_bitmap(self):
        q = FakeQmp()
        b = QemuBitmap(q, "disk0", "/nbd.sock")
        q.bitmaps.append("ev2ahv-cbt-7")        # stale one from an earlier run
        self.assertEqual(b.start(), "ev2ahv-cbt-0")
        self.assertEqual(q.bitmaps, ["ev2ahv-cbt-0"])
        self.assertEqual(b.rotate(), "ev2ahv-cbt-0")
        self.assertEqual(b.rotate(), "ev2ahv-cbt-1")
        tx = [a for e, a in q.calls if e == "transaction"][-1]["actions"]
        self.assertEqual([a["type"] for a in tx], ["block-dirty-bitmap-add", "block-dirty-bitmap-disable"])
        q.bitmaps.clear()                        # guest restarted: bitmaps are gone
        with self.assertRaises(BitmapLost):
            b.rotate()

    def test_dirty_removes_its_export_even_on_failure(self):
        q = FakeQmp()

        def boom(argv):
            raise RuntimeError("qemu-img failed")
        with self.assertRaises(RuntimeError):
            QemuBitmap(q, "disk0", "/nbd.sock", map_cmd=boom).dirty("ev2ahv-cbt-0")
        self.assertEqual(q.calls[-1][0], "block-export-del")


class EverrunShapeTest(unittest.TestCase):
    def test_nbd_server_started_and_stopped_around_the_export(self):
        q = FakeQmp()
        QemuBitmap(q, "disk0", "/nbd.sock", map_cmd=lambda argv: "[]", start_server=True).dirty("ev2ahv-cbt-0")
        names = [e for e, _ in q.calls]
        self.assertEqual(names, ["nbd-server-start", "block-export-add", "block-export-del", "nbd-server-stop"])
        self.assertEqual(q.calls[0][1], {"addr": {"type": "unix", "data": {"path": "/nbd.sock"}}})

    def test_nbd_server_is_stopped_when_a_later_call_fails(self):
        for broken in ("block-export-add", "block-export-del"):
            q, seen = FakeQmp(), []

            def qmp(execute, arguments=None):
                seen.append(execute)
                if execute == broken:
                    raise RuntimeError("no")
                return q(execute, arguments)
            with self.assertRaises(RuntimeError):
                QemuBitmap(qmp, "disk0", "/nbd.sock", map_cmd=lambda argv: "[]", start_server=True).dirty("ev2ahv-cbt-0")
            self.assertEqual(seen[-1], "nbd-server-stop", broken)

    def test_find_node_takes_the_format_node_not_the_file_node(self):
        nodes = [{"node-name": "libvirt-4-storage", "drv": "file", "file": "/d/a"},
                 {"node-name": "libvirt-4-format", "drv": "raw", "file": "/d/a"}]
        self.assertEqual(find_node(lambda *a: nodes, "/d/a"), "libvirt-4-format")
        with self.assertRaises(BitmapLost):
            find_node(lambda *a: nodes, "/d/other")


class FinalVerifyTest(unittest.TestCase):
    """engine.final_sync: the source pass is always exact; final_verify decides how the target is checked."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src, self.dst = os.path.join(self.tmp.name, "s"), os.path.join(self.tmp.name, "d")
        with open(self.src, "wb") as f:
            f.write(os.urandom(512 * C))
        with open(self.dst, "wb") as f:
            f.truncate(512 * C)
        self.state = State(os.path.join(self.tmp.name, "st.db"))
        self.r = LocalReader(self.src, chunk=C)
        self.w = BlockEndpoint(LocalTransport(), self.dst, chunk=C, writable=True)
        engine.sync(self.r, self.w, self.state, "d", "blake2b")

    def tearDown(self):
        self.r.close(); self.w.close(); self.state.close(); self.tmp.cleanup()

    def poke(self, path, idx):
        with open(path, "r+b") as f:
            f.seek(idx * C); f.write(os.urandom(C))

    def same(self):
        self.w.close()
        with open(self.src, "rb") as a, open(self.dst, "rb") as b:
            return a.read() == b.read()

    def final(self, verify):
        return engine.final_sync(self.r, self.w, self.state, "d", "blake2b", verify=verify)

    def test_full_hashes_the_target_and_repairs_it(self):
        self.poke(self.src, 7)
        self.poke(self.dst, 300)                         # the target drifted from what was recorded
        rounds, st = self.final("full")
        self.assertGreaterEqual(rounds, 1)
        self.assertEqual(st["final_verify"], "full")
        self.assertTrue(self.same())

    def test_none_reads_the_source_only_and_sends_what_changed(self):
        self.poke(self.src, 7); self.poke(self.src, 9)
        rounds, st = self.final("none")
        self.assertEqual((rounds, st["final_verify"], st["sent"]), (0, "none", 2))
        self.assertTrue(self.same())                     # exact for the source, whatever the guest wrote

    def test_none_trusts_the_record_so_target_drift_is_not_seen(self):
        self.poke(self.dst, 300)
        rounds, st = self.final("none")
        self.assertEqual(st["sent"], 0)
        self.assertFalse(self.same())                    # why full is the default

    def test_sample_passes_when_the_target_is_clean(self):
        self.poke(self.src, 7)
        rounds, st = self.final("sample")
        self.assertEqual((rounds, st["final_verify"]), (0, "sample"))
        self.assertTrue(self.same())

    def test_sample_escalates_to_the_verified_passes_on_a_difference(self):
        self.poke(self.dst, 300)
        with unittest.mock.patch.object(engine, "SAMPLE_MIN", 512):     # sample = the whole disk
            rounds, st = self.final("sample")
        self.assertEqual(st["final_verify"], "sample->full")
        self.assertGreaterEqual(rounds, 1)
        self.assertTrue(self.same())

    def test_sample_size_and_bad_value(self):
        picked = []
        orig = engine.random.Random.sample
        with unittest.mock.patch.object(engine.random.Random, "sample", lambda self_, pop, k: picked.append(k) or orig(self_, pop, k)):
            engine.sample_check(self.r, self.w, "d", "blake2b", self.state, 512)
        self.assertEqual(picked, [64])                   # min(total, max(64, 1 percent))
        with self.assertRaises(ValueError):
            self.final("maybe")


class WorkflowFinalVerifyTest(unittest.TestCase):
    def test_the_plan_setting_reaches_the_engine_and_cbt_flags_are_not_touched_by_it(self):
        from ev2ahv import workflow
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        src, dst = os.path.join(tmp.name, "s"), os.path.join(tmp.name, "d")
        with open(src, "wb") as f:
            f.write(os.urandom(32 * C))
        with open(dst, "wb") as f:
            f.truncate(32 * C)
        m = workflow.Migration.__new__(workflow.Migration)
        m.state, m.chunk = State(os.path.join(tmp.name, "st.db")), C
        self.addCleanup(m.state.close)
        r, w = LocalReader(src, chunk=C), BlockEndpoint(LocalTransport(), dst, chunk=C, writable=True)
        self.addCleanup(r.close); self.addCleanup(w.close)
        engine.sync(r, w, m.state, "d", "blake2b")
        for mode, rounds in (("none", 0), ("sample", 0), ("full", 1), (None, 1)):   # no setting means full
            m.p = {"name": "t", "sync": {} if mode is None else {"final_verify": mode}}
            st = m._sync_disk({"name": "d", "path": src}, r, w, "blake2b", {"batch": 8, "progress": None}, False, True)
            self.assertEqual((st["verified_rounds"], st["final_verify"]), (rounds, mode or "full"))


class WorkflowCbtTest(unittest.TestCase):
    """Migration._sync_disk: when the dirty pass is used and when it falls back to a full pass."""
    def setUp(self):
        from ev2ahv import workflow
        self.tmp = tempfile.TemporaryDirectory()
        self.src, self.dst = os.path.join(self.tmp.name, "s"), os.path.join(self.tmp.name, "d")
        with open(self.src, "wb") as f:
            f.write(os.urandom(32 * C))
        with open(self.dst, "wb") as f:
            f.truncate(32 * C)
        m = workflow.Migration.__new__(workflow.Migration)
        m.state, m.chunk = State(os.path.join(self.tmp.name, "st.db")), C
        m.p = {"name": "t", "sync": {"cbt": "auto"}}
        self.m, self.disk = m, {"name": "d", "path": self.src}
        self.r = LocalReader(self.src, chunk=C)
        self.w = BlockEndpoint(LocalTransport(), self.dst, chunk=C, writable=True)
        self.kw = {"batch": 8, "progress": None}
        self.bm = mock_bm = unittest.mock.MagicMock()
        mock_bm.rotate.return_value = "f"
        mock_bm.dirty.return_value = []
        m._cbt_for = lambda disk: self.bm

    def tearDown(self):
        self.r.close(); self.w.close(); self.m.state.close(); self.tmp.cleanup()

    def run_pass(self, **kw):
        return self.m._sync_disk(self.disk, self.r, self.w, "blake2b", self.kw, kw.get("verify", False), False)

    def test_first_pass_is_full_and_starts_tracking_before_it(self):
        st = self.run_pass()
        self.assertEqual(st["sent"], 32)
        self.bm.start.assert_called_once()
        self.assertEqual(self.m.state.get("cbt:d"), "tracking")

    def test_resync_uses_the_dirty_pass_then_stays_tracking(self):
        self.run_pass()
        with open(self.src, "r+b") as f:
            f.seek(4 * C); f.write(os.urandom(C))
        self.bm.dirty.return_value = [(4 * C, C)]
        st = self.run_pass()
        self.assertTrue(st["cbt"])
        self.assertEqual((st["read_chunks"], st["sent"]), (1, 1))
        self.bm.drop.assert_called_once_with("f")
        self.assertEqual(self.m.state.get("cbt:d"), "tracking")

    def test_lost_bitmap_falls_back_to_a_full_pass_and_restarts_tracking(self):
        self.run_pass()
        self.bm.rotate.side_effect = BitmapLost("gone")
        st = self.run_pass()
        self.assertNotIn("cbt", st)
        self.assertEqual(st["scanned"], 32)
        self.assertEqual(self.bm.start.call_count, 2)
        self.assertEqual(self.m.state.get("cbt:d"), "tracking")

    def test_verify_pass_is_always_full_and_drops_tracking(self):
        self.run_pass()
        st = self.run_pass(verify=True)
        self.assertEqual(st["scanned"], 32)
        self.assertEqual(self.m.state.get("cbt:d"), "off")

    def test_tracker_unavailable_means_plain_full_pass(self):
        def boom(disk):
            raise BitmapLost("no node")
        self.m._cbt_for = boom
        self.assertEqual(self.run_pass()["sent"], 32)
        self.assertIsNone(self.m.state.get("cbt:d"))


class PlanCbtTest(unittest.TestCase):
    def test_default_off_and_auto_needs_a_domain(self):
        from ev2ahv import plan
        base = plan.load(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plans", "win22.yaml"))
        self.assertEqual(base["sync"]["cbt"], "off")
        bad = dict(base, sync=dict(base["sync"], cbt="auto"))
        with self.assertRaises(plan.PlanError):
            plan.validate(bad)
        ok = dict(bad, source=dict(base["source"], qemu_domain="ev2ahv-src-win22"))
        self.assertEqual(plan.validate(ok)["sync"]["cbt"], "auto")
        self.assertEqual(ok["sync"]["final_verify"], "full")
        with self.assertRaises(plan.PlanError):
            plan.validate(dict(ok, sync=dict(ok["sync"], final_verify="maybe")))


class SyncDirtyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src, self.dst = os.path.join(self.tmp.name, "s"), os.path.join(self.tmp.name, "d")
        with open(self.src, "wb") as f:
            f.write(os.urandom(32 * C))
        with open(self.dst, "wb") as f:
            f.truncate(32 * C)
        self.state = State(os.path.join(self.tmp.name, "st.db"))
        self.r = LocalReader(self.src, chunk=C)
        self.w = BlockEndpoint(LocalTransport(), self.dst, chunk=C, writable=True)

    def tearDown(self):
        self.r.close(); self.w.close(); self.state.close(); self.tmp.cleanup()

    def poke(self, idx):
        with open(self.src, "r+b") as f:
            f.seek(idx * C)
            f.write(os.urandom(C))

    def same(self):
        self.w.close()
        with open(self.src, "rb") as a, open(self.dst, "rb") as b:
            return a.read() == b.read()

    def test_needs_a_full_pass_first(self):
        with self.assertRaises(RuntimeError):
            engine.sync_dirty(self.r, self.w, self.state, "d", "blake2b", [1])

    def test_reads_only_dirty_chunks_and_converges(self):
        engine.sync(self.r, self.w, self.state, "d", "blake2b")
        for i in (3, 17, 30):
            self.poke(i)
        st = engine.sync_dirty(self.r, self.w, self.state, "d", "blake2b", [3, 17, 30, 99, -1])
        self.assertEqual((st["read_chunks"], st["sent"]), (3, 3))
        self.assertTrue(self.same())
        full = engine.sync(BlockEndpoint(LocalTransport(), self.src, chunk=C), BlockEndpoint(
            LocalTransport(), self.dst, chunk=C, writable=True), self.state, "d", "blake2b")
        self.assertEqual(full["sent"], 0)        # the records the dirty pass wrote are right

    def test_dirty_but_unchanged_chunk_is_not_sent(self):
        engine.sync(self.r, self.w, self.state, "d", "blake2b")
        st = engine.sync_dirty(self.r, self.w, self.state, "d", "blake2b", [5])
        self.assertEqual((st["read_chunks"], st["sent"], st["skipped"]), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
