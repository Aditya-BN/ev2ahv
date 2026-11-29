"""D27: CBT confirmation and event, least-privilege (sudo -n exact) commands, snapshot-export commands and plan checks."""
import os, subprocess, sys, tempfile, textwrap, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "server")]
from ev2ahv import everrun, leastpriv, plan as planlib, snapexport, transport  # noqa: E402
from ev2ahv.helper import ev2ahv_helper as helper  # noqa: E402

API = textwrap.dedent("""
    import sys
    sys.path[:0] = [sys.argv[1], sys.argv[1] + "/server"]
    from fastapi import HTTPException
    from ev2ahv_server import api, models as m
    doc = {"id": "p1", "name": "p", "created_by": "t", "created_at": 1.0, "started_at": None, "prep": {}, "schedule": {},
           "vms": [{"id": "a", "name": "ev2ahv-a", "status": "Queued", "checks": []}]}
    api.store.put("plan", api.finish(doc))
    # cbt=auto without the confirmation is refused and nothing changes
    try:
        api.patch_vm_settings("p1", "a", m.VmSettingsPatch(cbt="auto"), who="t"); raise SystemExit("accepted")
    except HTTPException as e:
        assert e.status_code == 422 and "Stratus" in e.detail, e.detail
    assert api.store.get("plan", "p1").get("vm_settings", {}).get("a", {}).get("cbt", "off") == "off"
    # with it: stored, confirmed, and a warning event is logged
    api.patch_vm_settings("p1", "a", m.VmSettingsPatch(cbt="auto", cbt_confirmed=True), who="t")
    vs = api.store.get("plan", "p1")["vm_settings"]["a"]
    assert vs["cbt"] == "auto" and vs["cbt_confirmed"] is True
    ev = [e for e in api.store.events(20) if "enabled changed-block tracking" in e["message"]]
    assert ev and ev[0]["severity"] == "warning" and "QEMU monitor" in ev[0]["message"], ev
    # turning it off clears the confirmation, so turning it on again asks again
    api.patch_vm_settings("p1", "a", m.VmSettingsPatch(cbt="off"), who="t")
    try:
        api.patch_vm_settings("p1", "a", m.VmSettingsPatch(cbt="auto"), who="t"); raise SystemExit("accepted again")
    except HTTPException as e:
        assert e.status_code == 422
    # snapshot export is refused while the feature flag is off
    class B: vm_settings = {"a": m.VmSettings(source_mode="snapshot_export")}
    try:
        api._check_vm_settings(B, None, "t", "p"); raise SystemExit("flag ignored")
    except HTTPException as e:
        assert e.status_code == 422 and "preview" in e.detail
    print("OK")
""")


class CbtApiTest(unittest.TestCase):
    def test_confirmation_flag_and_event(self):
        with tempfile.TemporaryDirectory() as t:
            env = dict(os.environ, EV2AHV_SERVER_MODE="live", EV2AHV_DATA=t, EV2AHV_SERVER_DB=os.path.join(t, "s.db"),
                       EV2AHV_CONFIG_DIR=os.path.join(t, "cfg"), EV2AHV_ETC=os.path.join(t, "etc"), HOME=t)
            r = subprocess.run([sys.executable, "-B", "-c", API, ROOT], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertIn("OK", r.stdout)

    def test_warning_text(self):
        from ev2ahv_server import models as m
        self.assertEqual(m.CBT_WARNING, "Uses QEMU monitor commands on everRun nodes, which Stratus documentation advises "
                                        "against. Keep off unless Stratus has agreed.")


class LeastPrivilegeTest(unittest.TestCase):
    def test_commands_are_sudo_n_with_exact_argv(self):
        t = transport.SudoExactTransport("10.0.0.1", "ev2ahv", storage_path="/mnt/everrun")
        self.assertEqual(t.virsh("domstate", "vm 1"), "sudo -n /usr/bin/virsh -r domstate 'vm 1'")
        self.assertEqual(t.helper_cmd("hash", "/mnt/everrun/a.img", "--chunk", 4194304),
                         "sudo -n /usr/bin/python3 -I /usr/local/libexec/ev2ahv/ev2ahv_helper.py hash /mnt/everrun/a.img --chunk 4194304")
        self.assertEqual(everrun.virsh_ro(t, "list", "--all", "--name"), "sudo -n /usr/bin/virsh -r list --all --name")
        self.assertNotIn("sh -c", " ".join(t.argv(t.helper_cmd("caps"))))   # never `sudo sh -c`
        root = transport.SshTransport("h")
        self.assertEqual(everrun.virsh_ro(root, "dumpxml", "x"), "virsh -r dumpxml x")   # root mode unchanged

    def test_factory_and_nothing_is_copied(self):
        self.assertIsInstance(transport.ssh_transport("h", "u", sudo="exact"), transport.SudoExactTransport)
        self.assertIs(type(transport.ssh_transport("h", "root")), transport.SshTransport)
        t = transport.SudoExactTransport("h", "u")
        t.setup(); t.close()   # no scp, no rm on the node
        self.assertFalse(t.installed)

    def test_every_engine_command_matches_the_allowlist(self):
        rules = leastpriv.allowlist("/mnt/everrun")
        t = transport.SudoExactTransport("h", "u")
        built = [t.virsh("list", "--all", "--name"), t.virsh("domstate", "vm"), t.virsh("dumpxml", "vm"),
                 t.helper_cmd("caps"), t.helper_cmd("size", "/mnt/everrun/x/a.img"),
                 t.helper_cmd("hash", "/mnt/everrun/x/a.img", "--chunk", 1), t.helper_cmd("read", "/mnt/everrun/x/a.img")]
        import fnmatch
        for cmd in built:
            argv = cmd[len("sudo -n "):]
            self.assertTrue(any(fnmatch.fnmatchcase(argv, r) or fnmatch.fnmatchcase(argv, r + " *") or argv == r
                                for r in rules), argv)
        # nothing that writes is allowed
        self.assertFalse(any(" write" in r or "qemu-monitor" in r or "sh -c" in r for r in rules))

    def test_snippet(self):
        s = leastpriv.sudoers_snippet("ev2ahv", "/mnt/everrun")
        self.assertIn("ev2ahv ALL=(root) NOPASSWD: EV2AHV_READ", s)
        self.assertIn("/usr/bin/virsh -r dumpxml *", s)
        self.assertIn("ev2ahv_helper.py read /mnt/everrun/*", s)
        self.assertNotIn("ALL, ", s)
        for bad in ("root", "a b", "ev2ahv;x", ""):
            with self.assertRaises(ValueError):
                leastpriv.sudoers_snippet(bad, "/mnt/everrun")
        for bad in ("/mnt", "mnt/everrun", "/mnt/../etc", "/mnt/ev run"):
            with self.assertRaises(ValueError):
                leastpriv.sudoers_snippet("ev2ahv", bad)
        self.assertIn("visudo -cf", leastpriv.setup_commands("ev2ahv"))

    def test_build_plan_marks_exact_sudo(self):
        info = {"name": "v", "active_host": "h", "vcpus": 1, "memory_mib": 512, "firmware": "bios",
                "disks": [{"dev": "vda", "path": "/mnt/everrun/a", "guest_bytes": 1 << 30}], "nics": []}
        p = everrun.build_plan(info, "v", "S", "avcli", ssh_user="ev2ahv")
        self.assertEqual((p["source"]["user"], p["source"]["sudo"]), ("ev2ahv", "exact"))
        self.assertNotIn("sudo", everrun.build_plan(info, "v", "S", "avcli")["source"])
        p["source"]["qemu_domain"] = "v"; p["sync"]["cbt"] = "auto"
        p["writer"] = {"local": True}
        with self.assertRaises(planlib.PlanError):
            planlib.validate(p)

    def test_helper_confinement(self):
        with tempfile.TemporaryDirectory() as t:
            conf = os.path.join(t, "prefix"); inside = os.path.join(t, "vols"); os.mkdir(inside)
            open(conf, "w").write(inside + "\n")
            helper.confine("read", os.path.join(inside, "a.img"), conf)
            for bad in (os.path.join(inside, "..", "x"), "/etc/shadow", inside + "-other/a"):
                with self.assertRaises(SystemExit):
                    helper.confine("read", bad, conf)
            with self.assertRaises(SystemExit):
                helper.confine("write", os.path.join(inside, "a.img"), conf)
            helper.confine("write", "/dev/null", os.path.join(t, "absent"))   # no file, no confinement


class SnapshotExportTest(unittest.TestCase):
    def test_avcli_commands(self):
        c = snapexport.export_cmd("admin", "ev2ahv-p-seed", "/mnt/x/p-seed", "vhdx")
        self.assertIn("vm-snapshot-export --wait --format vhdx --path /mnt/x/p-seed ev2ahv-p-seed", c)
        self.assertNotIn("secret", c)
        self.assertIn('-p "$EV2AHV_PW"', c)   # the password is read from stdin, never in the argv
        self.assertIn("vm-snapshot-create --name ev2ahv-p-seed vm1", snapexport.create_cmd("admin", "vm1", "ev2ahv-p-seed"))
        with self.assertRaises(ValueError):
            snapexport.export_cmd("admin", "s", "/p", "raw")

    def test_ovf_disks(self):
        ovf = ('<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1">'
               '<References><File ovf:href="a.vhdx" ovf:id="f1"/><File ovf:href="b.vhdx" ovf:id="f2"/>'
               '<File ovf:href="note.txt" ovf:id="f3"/></References></Envelope>')
        self.assertEqual(snapexport.ovf_disks(ovf), ["a.vhdx", "b.vhdx"])

    def _plan(self, **src):
        return {"name": "p", "writer": {"local": True}, "disks": [{"name": "d", "path": "/mnt/everrun/a"}],
                "target": {"vm_name": "x", "cluster": "C", "container": "K"},
                "source": dict({"type": "snapshot_export", "preview": True, "vm": "v", "host": "h", "user": "u",
                                "export": {"node_path": "/mnt/ev2ahv-export", "appliance_path": "/srv/ev2ahv-export"}}, **src)}

    def test_plan_validation(self):
        self.assertEqual(planlib.validate(self._plan())["source"]["type"], "snapshot_export")
        for bad in ({"preview": False}, {"export": {"node_path": "/x", "appliance_path": "/srv/a/b"}},
                    {"export": {"node_path": "/a/b", "appliance_path": "/a/b", "format": "raw"}}):
            with self.assertRaises(planlib.PlanError):
                planlib.validate(self._plan(**bad))

    def test_exporter_flow_with_fake_transports(self):
        calls = []
        class Fake:
            def __init__(self, out): self.out = out
            def run(self, cmd, check=True, input=None, timeout=600):
                calls.append((cmd, input)); return self.out(cmd)
        ovf = '<E xmlns:ovf="o"><References><File ovf:href="a.vhdx"/></References></E>'
        local = Fake(lambda c: "p-seed.ovf a.vhdx" if c.startswith("ls") else ovf if c.startswith("cat") else "")
        node = Fake(lambda c: "")
        src = {"vm": "v", "host": "h", "everrun_user": "adm", "export": {"node_path": "/n/x", "appliance_path": "/a/x"}}
        e = snapexport.SnapshotExporter(src, "p", "pw", node=node, local=local)
        r = e.export("seed", expected=1)
        self.assertEqual(r["files"], ["/a/x/p-seed/a.vhdx"])
        kinds = [c.split("vm-snapshot-")[1].split()[0] for c, _ in calls if "vm-snapshot-" in c]
        self.assertEqual(kinds, ["create", "export", "delete"])
        self.assertTrue(all(i == b"pw\n" for c, i in calls if "vm-snapshot-" in c))
        self.assertFalse(any("pw" in c for c, _ in calls if "vm-snapshot-" in c))
        with self.assertRaises(RuntimeError):
            snapexport.SnapshotExporter(src, "p", "pw", node=node, local=local).export("seed", expected=2)


if __name__ == "__main__":
    unittest.main()
