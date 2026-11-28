"""D25 agent mode: plan validation, the agent's argument gate and allowlist, freeze ordering, power provider, readers."""
import copy, os, shlex, subprocess, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from ev2ahv import plan as planlib, readers, transport  # noqa: E402
from ev2ahv.helper import ev2ahv_agent as agent  # noqa: E402

BASE = {"name": "a1", "writer": {"local": True},
        "source": {"type": "agent", "host": "10.0.0.5", "power": {"provider": "prism", "vm": "ev2ahv-agentsrc-1"}},
        "disks": [{"name": "boot", "path": "/dev/sda"}, {"name": "data", "path": "/dev/sdb"}],
        "target": {"vm_name": "ev2ahv-a1", "cluster": "c", "container": "x"}}


def plan(**over):
    p = copy.deepcopy(BASE)
    for k, v in over.items():
        sec, _, key = k.partition("__")
        if key:
            p[sec][key] = v
        else:
            p[sec] = v
    return p


class PlanTest(unittest.TestCase):
    def test_defaults(self):
        a = planlib.validate(plan())["source"]["agent"]
        self.assertEqual((a["final"], a["freeze_timeout"]), ("freeze", 900))

    def test_agent_needs_host_and_power(self):
        with self.assertRaisesRegex(planlib.PlanError, "source.host"):
            planlib.validate(plan(source={"type": "agent", "power": {"stop": "x"}}))
        with self.assertRaisesRegex(planlib.PlanError, "freeze needs source.power"):
            planlib.validate(plan(source={"type": "agent", "host": "h"}))

    def test_shutdown_needs_fallback(self):
        s = {"type": "agent", "host": "h", "power": {"stop": "x"}, "agent": {"final": "shutdown"}}
        with self.assertRaisesRegex(planlib.PlanError, "fallback"):
            planlib.validate(plan(source=s))
        s["agent"]["fallback"] = {"type": "direct", "host": "node1"}
        with self.assertRaisesRegex(planlib.PlanError, "fallback_path"):
            planlib.validate(plan(source=s))

    def test_bad_values(self):
        for agent_cfg in ({"final": "snap"}, {"freeze_timeout": 1}, {"freeze_timeout": "x"}):
            s = dict(BASE["source"], agent=agent_cfg)
            with self.assertRaises(planlib.PlanError):
                planlib.validate(plan(source=s))
        with self.assertRaisesRegex(planlib.PlanError, "provider"):
            planlib.validate(plan(source=dict(BASE["source"], power={"provider": "magic"})))


class AgentGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.allow = os.path.join(self.tmp.name, "allow")
        with open(self.allow, "w") as fh:
            fh.write("# comment\n/dev/sdb\n")
        self.patches = [mock.patch.object(agent, "ALLOW_FILE", self.allow),
                        mock.patch.object(agent.stat, "S_ISBLK", lambda m: True),
                        mock.patch.object(agent.os, "stat", lambda p: mock.Mock(st_mode=0)),
                        mock.patch.object(agent.os.path, "realpath", lambda p: p)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_allowed_read(self):
        sub, args, devs = agent.parse(["hash", "/dev/sdb", "--chunk", "4194304", "--algo", "sha256", "--start", "0"])
        self.assertEqual(sub, "hash")
        self.assertEqual(args[0], "/dev/sdb")
        self.assertEqual(devs, ["/dev/sdb"])

    def test_refusals(self):
        bad = [["hash", "/dev/sda"], ["hash", "/dev/sdb/../sda"], ["hash", "/etc/shadow"], ["write", "/dev/sdb"],
               ["hash", "/dev/sdb", "--chunk", "1;id"], ["hash", "/dev/sdb", "--algo", "md5"], ["hash"],
               ["size", "/dev/sdb", "/dev/sdb"], ["hash", "/dev/sdb", "--evil", "1"], ["caps", "/dev/sdb"], [],
               ["read", "/dev/sdb", "--chunk", "99999999999999999999"]]
        for argv in bad:
            with self.assertRaises(agent.Refused, msg=argv):
                agent.parse(argv)

    def test_nothing_allowed_without_file(self):
        os.remove(self.allow)
        with self.assertRaises(agent.Refused):
            agent.parse(["size", "/dev/sdb"])

    def test_gate_runs_sudo_on_this_file_only(self):
        calls = []
        env = {"SSH_ORIGINAL_COMMAND": "ev2ahv-agent size /dev/sdb"}
        with mock.patch.dict(os.environ, env), mock.patch.object(agent.os, "execv", lambda p, a: calls.append((p, a))):
            agent.gate()
        path, argv = calls[0]
        self.assertEqual(path, "/usr/bin/sudo")
        self.assertEqual(argv[:5], ["sudo", "-n", "/usr/bin/python3", "-I", "-B"])
        self.assertEqual(argv[6:], ["size", "/dev/sdb"])

    def test_gate_refuses_other_commands(self):
        for cmd in ("", "bash -c id", "ev2ahv-agent; id", "ev2ahv-agent write /dev/sdb", "ev2ahv-agent size '/dev/sdb"):
            with mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": cmd}), \
                    mock.patch.object(agent.os, "execv", side_effect=AssertionError("ran")):
                with self.assertRaises(agent.Refused, msg=cmd):
                    agent.gate()

    def test_quiesce_needs_root(self):
        with mock.patch.object(agent.os, "geteuid", lambda: 1000):
            with self.assertRaises(agent.Refused):
                agent.cmd_quiesce(["/dev/sdb"])


class FreezeOrderTest(unittest.TestCase):
    def test_children_first_and_only_plan_disks(self):
        mounts = [("/", "xfs", "/dev/sda4"), ("/boot", "xfs", "/dev/sda3"), ("/data", "ext4", "/dev/sdb"),
                  ("/data/sub", "ext4", "/dev/sdb"), ("/other", "ext4", "/dev/sdc")]
        base = {"/dev/sda4": {"/dev/sda"}, "/dev/sda3": {"/dev/sda"}, "/dev/sdb": {"/dev/sdb"}, "/dev/sdc": {"/dev/sdc"}}
        with mock.patch.object(agent, "mounts", lambda: mounts), mock.patch.object(agent, "base_disks", lambda d: base[d]), \
                mock.patch.object(agent.os.path, "realpath", lambda p: p):
            got = [m[0] for m in agent.freeze_targets(["/dev/sda", "/dev/sdb"])]
        self.assertEqual(got, ["/data/sub", "/boot", "/data", "/"])


class WiringTest(unittest.TestCase):
    def test_reader_uses_agent_command_and_no_upload(self):
        r = readers.make_reader({"type": "agent", "host": "h", "agent": {"key": "/k"}}, {"path": "/dev/sdb"}, 4096, "/d", "/kh")
        self.assertIsInstance(r.t, transport.AgentTransport)
        self.assertEqual(r.t.helper_cmd("hash", "/dev/sdb", "--chunk", 4096), "ev2ahv-agent hash /dev/sdb --chunk 4096")
        argv = r.t.argv("ev2ahv-agent caps")
        self.assertIn("ControlMaster=auto", argv)
        self.assertEqual(argv[-1], "ev2ahv-agent caps")
        self.assertTrue(any(a.endswith("ev2ahv-agent@h") for a in argv))
        self.assertIn("/k", argv)

    def test_installer_script_syntax_and_non_root_refusal(self):
        script = os.path.join(ROOT, "prep", "agent-linux.sh")
        self.assertEqual(subprocess.run(["bash", "-n", script]).returncode, 0)
        if os.geteuid() != 0:
            r = subprocess.run(["bash", script, "status"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn("Run as root", r.stdout)

    def test_install_args(self):
        from ev2ahv import agent as ag
        p = planlib.validate(plan())
        a = ag.install_args(p, "/k", "10.1.1.1")
        self.assertIn("/dev/sda,/dev/sdb", a)
        self.assertEqual(a[a.index("--from") + 1], "10.1.1.1")
        self.assertRegex(a[a.index("--expire") + 1], r"^\d{8}$")

    def test_prism_power_provider(self):
        from ev2ahv import workflow
        m = workflow.Migration.__new__(workflow.Migration)
        calls = []

        class P:
            extra_owned = set()
            def vm_by_name(self, n): return {"extId": "id1", "powerState": "ON"}
            def power(self, i, a): calls.append((i, a))
        m.prism, m.state = P(), mock.Mock(get=lambda k, d=None: None)
        pw = {"provider": "prism", "vm": "ev2ahv-x"}
        self.assertEqual(m._prism_power(pw, "status"), "running")
        m._prism_power(pw, "stop")
        m.state = mock.Mock(get=lambda k, d=None: 1.0)
        m._prism_power(pw, "stop")
        self.assertEqual(calls, [("id1", "guest-shutdown"), ("id1", "power-off")])


if __name__ == "__main__":
    unittest.main()
