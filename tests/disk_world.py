"""A writer VM and its Prism, kept in a directory so that several processes can share them (test_staging.py).

Run as a script it is one migration step that attaches a staging disk: disk_world.py DIR PLAN SIZE [hang]"""
import contextlib, fcntl, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ev2ahv import target as tgt  # noqa: E402
from ev2ahv.state import State  # noqa: E402


class World:
    """Both sides at once: the calls target.py makes on Prism and on the writer's transport."""
    def __init__(self, d, plan="p", hidden=False):
        self.d, self.plan, self.hidden = d, plan, hidden      # hidden: a disk this process adds never shows up
        self.f = os.path.join(d, "world.json")
        if not os.path.exists(self.f):
            with open(self.f, "w") as fh:
                json.dump({"n": 0, "disks": [], "claims": [], "log": []}, fh)
            self.put("SYS", 50, online=True)

    @contextlib.contextmanager
    def world(self):
        with open(self.f + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            with open(self.f) as fh:
                w = json.load(fh)
            yield w
            with open(self.f + ".tmp", "w") as fh:
                json.dump(w, fh)
            os.replace(self.f + ".tmp", self.f)

    def look(self):
        with self.world() as w:
            return w

    def put(self, serial, size, online=False, by=None):
        with self.world() as w:
            w["n"] += 1
            d = {"id": f"id-{w['n']}", "serial": serial or f"S{w['n']}", "size": size, "name": None, "by": by,
                 "seen_at": float("inf") if by and self.hidden else time.time() + 0.3}
            w["disks"].append(d)
            if online:
                self.online(w, d)
            return d["id"]

    @staticmethod
    def online(w, d):
        if not d["name"]:
            used = {x["name"] for x in w["disks"]}
            d["name"] = next(n for n in ("sd" + c for c in "abcdefghijkl") if n not in used)

    # Prism
    def vm(self, vm):
        return {"disks": [{"extId": d["id"], "backingInfo": {"diskSizeBytes": d["size"]},
                           "diskAddress": {"busType": "SCSI", "index": i}} for i, d in enumerate(self.look()["disks"])]}

    def add_disk(self, vm, size, container=None, clone_from=None, on_task=None):
        on_task("task-1")
        return self.put(None, size, by=self.plan)

    def wait_task(self, task, timeout):
        """Every task has succeeded, unless a test says otherwise."""

    def remove_vm_disk(self, vm, disk):
        with self.world() as w:
            w["disks"] = [d for d in w["disks"] if d["id"] != disk]
            w["log"].append("removed " + disk)

    # the writer
    def run(self, cmd, check=True):
        w = self.look()
        if cmd.startswith("lsblk"):
            return json.dumps({"blockdevices": [{"name": d["name"], "size": d["size"], "type": "disk", "mountpoint": None,
                                                 "serial": d["serial"]} for d in w["disks"] if d["name"]]})
        if cmd.startswith("find"):
            return "".join(f"/by-id/{d['serial']}" for d in w["disks"] if d["name"] and f"*/{d['name']}'" in cmd)
        return ""

    def rescan(self):
        with self.world() as w:
            for d in w["disks"]:
                if d["seen_at"] <= time.time():
                    self.online(w, d)

    def offline(self, path):
        with self.world() as w:
            next(d for d in w["disks"] if d["serial"] == os.path.basename(path))["name"] = None

    def claim(self, serial):
        with self.world() as w:
            w["claims"].append(serial)

    def claimed(self):
        return set(self.look()["claims"])


def attach(w, plan, size, **kw):
    path = os.path.join(w.d, plan + ".db")
    st = State(path)
    try:
        return tgt.attach_staging(w, w, "vm", size, state=path, disk="vda", poll=0.05,
                                  save=lambda e: st.set("staging", {"vda": e}), **kw)
    finally:
        st.close()


if __name__ == "__main__":
    d, plan, size = sys.argv[1], sys.argv[2], int(sys.argv[3])
    tgt.DATA = d
    print(json.dumps(attach(World(d, plan, hidden="hang" in sys.argv), plan, size)))
