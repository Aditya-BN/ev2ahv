"""D25 agent mode: install and remove the in-guest agent, hold a filesystem freeze during the final sync.

Everything runs over ssh to the guest. Nothing here touches the hypervisor or the everRun nodes."""
import datetime, json, logging, os, shlex, subprocess, time

from .helper import ev2ahv_helper, ev2ahv_agent
from .transport import AgentTransport

log = logging.getLogger("ev2ahv.agent")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(ROOT, "prep", "agent-linux.sh")
REMOTE_DIR = "/root/ev2ahv/agent"


def agent_key(plan_dir, src):
    """Per-plan key: the 'token' of this plan. Generated once, never leaves the appliance (only the .pub goes to the guest)."""
    path = (src.get("agent") or {}).get("key") or os.path.join(plan_dir, "agent_ed25519")
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ev2ahv-agent", "-f", path], check=True)
    return path


def install_args(plan, key, appliance_ip=None):
    a = plan["source"].get("agent") or {}
    days = int(a.get("lease_days", 14))
    expire = (datetime.date.today() + datetime.timedelta(days=days)).strftime("%Y%m%d")
    args = ["install", "--pubkey-file", f"{REMOTE_DIR}/agent.pub", "--src", REMOTE_DIR,
            "--disks", ",".join(d["path"] for d in plan["disks"]), "--expire", expire]
    if a.get("from") or appliance_ip:
        args += ["--from", a.get("from") or appliance_ip]
    return args


def run_installer(plan, plan_dir, mode, dry_run=False, access=None):
    """mode: install | remove | status. `access` is a guestlib.LinuxGuest (root or sudo ssh). Returns the installer's JSON."""
    from . import guest as guestlib
    g = plan.get("guest") or {}
    host = g.get("address") or plan["source"]["host"]
    if access is None:
        access = guestlib.LinuxGuest(host, g.get("user", "root"),
                                     os.path.expanduser(g.get("ssh_key") or os.path.join(guestlib.CONFIG, "id_ed25519")))
    key = agent_key(plan_dir, plan["source"])
    access.put(INSTALLER, f"{REMOTE_DIR}/agent-linux.sh")
    for src, name in ((ev2ahv_agent.__file__, "ev2ahv_agent.py"), (ev2ahv_helper.__file__, "ev2ahv_helper.py"),
                      (key + ".pub", "agent.pub")):
        access.put(src, f"{REMOTE_DIR}/{name}")
    args = install_args(plan, key) if mode == "install" else [mode]
    if dry_run and mode != "status":
        args.append("--dry-run")
    rc, out = access.run_script(f"{REMOTE_DIR}/agent-linux.sh", args)
    facts = None
    for line in reversed(out.splitlines()):
        if line.startswith("EV2AHV-JSON:"):
            facts = json.loads(line[12:])
            break
    if rc or facts is None:
        raise RuntimeError(f"agent {mode} failed (exit {rc}): {out.strip()[-400:]}")
    facts["output"] = [l for l in out.splitlines() if l.startswith(("[CHG", "[dry-run"))]
    return facts


class Freeze:
    """Context manager around `ev2ahv-agent quiesce`: freezes the guest's filesystems, keeps them frozen until
    released, and can prove they stayed frozen (`still_frozen`). The connection that runs it is opened first and
    reused (ControlMaster) by the readers, so no login happens on a frozen guest."""

    def __init__(self, transport, timeout=900):
        self.t, self.timeout, self.proc = transport, int(timeout), None

    def __enter__(self):
        self.t.run(self.t.helper_cmd("version"), timeout=60)       # open the shared ssh connection before anything is frozen
        self.proc = subprocess.Popen(self.t.argv(self.t.helper_cmd("quiesce", "--max-seconds", self.timeout)),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = self.proc.stdout.readline().decode(errors="replace").strip()
        if not line.startswith("frozen"):
            err = self.proc.stderr.read().decode(errors="replace")
            self._kill()
            raise RuntimeError(f"could not freeze the guest: {line or err.strip()[-300:]}")
        self.what = line
        log.info("guest %s", line)
        return self

    def still_frozen(self):
        try:
            self.proc.stdin.write(b"status\n")
            self.proc.stdin.flush()
            return self.proc.stdout.readline().decode().strip() == "frozen"
        except (OSError, ValueError):
            return False

    def _kill(self):
        try:
            self.proc.kill()
        except OSError:
            pass
        self.proc.wait()

    def release(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.write(b"thaw\n")
            self.proc.stdin.flush()
            self.proc.stdin.close()
            self.proc.wait(timeout=60)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            self._kill()      # EOF or SIGKILL: the in-guest watchdog thaws either way
        self.proc = None

    def __exit__(self, *exc):
        self.release()
        return False
