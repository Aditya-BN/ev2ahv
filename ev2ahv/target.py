"""AHV staging disks on the writer VM. A device is only ever chosen by proof, never by name:
it must be new since a baseline taken before the hot-add, exactly the right size, and unused."""
import contextlib, fcntl, glob, json, logging, os, sqlite3, threading, time

from .prism import TaskFailed
from .state import State
from .transport import SshTransport

log = logging.getLogger("ev2ahv.target")
DATA = os.path.expanduser(os.environ.get("EV2AHV_DATA", "~/.local/share/ev2ahv"))
CONFIG = os.path.expanduser(os.environ.get("EV2AHV_CONFIG_DIR", "~/.config/ev2ahv"))


def writer_transport(host, user="nutanix"):
    return SshTransport(host, user=user, key=os.path.join(CONFIG, "id_ed25519"), sudo=True,
                        known_hosts=os.path.join(CONFIG, "known_hosts"))


def block_devices(t):
    t.run("udevadm settle --timeout=20", check=False)
    doc = json.loads(t.run("lsblk -J -b -d -o NAME,SIZE,TYPE,SERIAL,MOUNTPOINT"))
    return {d["name"]: d for d in doc["blockdevices"] if d["type"] == "disk"}


def stable_path(t, name):
    out = t.run(f"find /dev/disk/by-id -lname '*/{name}' -name 'scsi-*NUTANIX_*' ! -name '*-part*'", check=False).split()
    return out[0] if out else f"/dev/{name}"


def serial_of(t, path):
    name = os.path.basename(t.run(f"readlink -f {path}").strip())
    return block_devices(t)[name].get("serial")


def disk_key(d):
    return d.get("serial") or d["name"]


def new_devices(before, after, known=()):
    """Disks in `after` that were not in `before`, by serial: a kernel name like sdb is reused after a disk goes away.
    Serials in `known` belong to disks ev2ahv attached earlier (one that was offline may come back in a rescan)."""
    seen = {disk_key(d) for d in before.values()} | set(known)
    return [d for d in after.values() if disk_key(d) not in seen]


def pick_new_device(before, after, size, known=()):
    """Pure decision logic, unit tested: exactly one new, exact-size, unmounted disk."""
    new = new_devices(before, after, known)
    matches = [d for d in new if int(d["size"]) == int(size) and not d.get("mountpoint")]
    if len(new) != 1 or len(matches) != 1:
        raise RuntimeError(f"cannot identify staging device safely: new={[d['name'] for d in new]}, "
                           f"exact-size matches={[d['name'] for d in matches]}")
    return matches[0]


def recorded_serials():
    """Serials of the staging disks in every plan's state.db. A writer reached over SSH keeps no claims list."""
    out = set()
    for f in glob.glob(os.path.join(DATA, "*", "state.db")):
        try:
            st = State(f)
            try:
                out.update(e["serial"] for e in st.get("staging", {}).values() if e.get("serial"))
            finally:
                st.close()
        except sqlite3.Error as e:
            log.warning("cannot read %s: %s", f, e)
    return out


# ---- one change at a time ---------------------------------------------------
_held = threading.local()


@contextlib.contextmanager
def disk_lock(timeout=900):
    """Held around every add, remove, rescan and offline of a disk on the writer, by all steps of all plans and the
    self-test: a new disk can only be told from the others while nobody else changes them. It covers the change itself
    (seconds), never the copying. The kernel drops it when the process dies. Nested use in one thread is fine."""
    if getattr(_held, "depth", 0):
        _held.depth += 1
        try:
            yield
        finally:
            _held.depth -= 1
        return
    os.makedirs(DATA, exist_ok=True)
    fd = os.open(os.path.join(DATA, "writer-disks.lock"), os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise RuntimeError("another step has been changing disks on the writer for "
                                       f"{timeout} s; nothing was changed, try again") from None
                time.sleep(0.2)
        _held.depth = 1
        try:
            yield
        finally:
            _held.depth = 0
    finally:
        os.close(fd)


# ---- the attach in progress ---------------------------------------------------
# writer-attach.json holds, per writer VM, the one attach that has started and is not yet recorded in its plan. It is
# written before the disk is added, so a failure or a kill at any point leaves a trace that the next attach settles.

SETTLE_WAIT = 120       # seconds to wait for a Prism task that a killed step left running


def _attach_file():
    return os.path.join(DATA, "writer-attach.json")


def pending_attaches():
    try:
        with open(_attach_file()) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def _set_pending(vm, rec):
    doc = pending_attaches()
    doc.pop(vm, None)
    if rec:
        doc[vm] = rec
    tmp = _attach_file() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(doc, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, _attach_file())


def _recorded(rec):
    """True when the plan that started this attach has its disk on record: then the attach did finish."""
    if not rec.get("state") or not os.path.exists(rec["state"]):
        return False
    st = State(rec["state"])
    try:
        entry = st.get("staging", {}).get(rec["disk"]) or {}
        return bool(entry.get("disk_id")) and entry["disk_id"] not in rec["before"]
    finally:
        st.close()


def _left_behind(prism, vm, rec):
    """Id of the disk that an unfinished attach added, or None. Size alone is no proof, so without a disk id the Prism
    task must say that our disk was added. Raises while that task still runs: the disk may yet turn up."""
    if rec.get("disk_id"):
        return rec["disk_id"]
    if not rec.get("task"):
        log.warning("an attach stopped before Prism answered it. If a disk was added, the Health page lists it")
        return None
    try:
        prism.wait_task(rec["task"], timeout=SETTLE_WAIT)
    except TaskFailed:
        return None
    mine = [d["extId"] for d in prism.vm(vm).get("disks") or [] if d["extId"] not in rec["before"]
            and int((d.get("backingInfo") or {}).get("diskSizeBytes") or 0) == rec["size"]]
    if len(mine) > 1:
        log.warning("cannot tell which of %s an interrupted attach left behind; none was removed", mine)
    return mine[0] if len(mine) == 1 else None


def settle_attach(prism, vm):
    """Remove the disk of an attach that failed or was killed, if it is certain which one that is. When this fails the
    attach stays on record and the next one tries again."""
    with disk_lock():
        rec = pending_attaches().get(vm)
        if not rec:
            return
        if not _recorded(rec):
            disk = _left_behind(prism, vm, rec)
            if disk:
                log.warning("removing disk %s, left behind by an attach that did not finish", disk)
                prism.remove_vm_disk(vm, disk)
        _set_pending(vm, None)


def attach_staging(prism, t, writer_vm, size, container=None, clone_from=None, timeout=90, state=None, disk=None,
                   save=None, poll=2):
    """Hot-add a disk to the writer. Returns (disk extId, stable device path). With `save` (called with the staging
    entry) the disk belongs to a plan from then on: `state` and `disk` name that plan's state.db and disk. Without it,
    the caller must end with detach()."""
    with disk_lock():
        settle_attach(prism, writer_vm)
        t.rescan()      # brings back disks another plan took offline, so they are in the baseline and never look new
        before = block_devices(t)
        rec = {"state": state, "disk": disk, "size": int(size), "task": None, "disk_id": None, "time": time.time(),
               "before": [d["extId"] for d in prism.vm(writer_vm).get("disks") or []]}
        _set_pending(writer_vm, rec)

        def on_task(ext):
            rec["task"] = ext
            _set_pending(writer_vm, rec)
        old = recorded_serials()
        try:
            disk_id = rec["disk_id"] = prism.add_disk(writer_vm, size, container=container, clone_from=clone_from,
                                                      on_task=on_task)
            _set_pending(writer_vm, rec)
            deadline = time.time() + timeout
            while True:
                after, known = block_devices(t), t.claimed() | old
                new = new_devices(before, after, known)
                if new and all(d.get("serial") for d in new):
                    break
                if time.time() > deadline:
                    raise RuntimeError(f"disk {disk_id} did not appear on the writer")
                t.rescan()
                time.sleep(poll)
            dev = pick_new_device(before, after, size, known)
            path = stable_path(t, dev["name"])
            t.claim(dev["serial"])
            log.info("disk %s is %s (%s)", disk_id, path, dev["serial"])
            if save:
                save({"disk_id": disk_id, "path": path, "serial": dev["serial"], "size": int(size)})
                _set_pending(writer_vm, None)
        except Exception:
            try:
                settle_attach(prism, writer_vm)
            except Exception as e:      # still on record: the next attach settles it
                log.warning("could not remove the disk of a failed attach yet: %s", e)
            raise
    return disk_id, path


def detach(prism, writer_vm, disk_id):
    """Remove one of our disks from the writer."""
    with disk_lock():
        prism.remove_vm_disk(writer_vm, disk_id)
        if (pending_attaches().get(writer_vm) or {}).get("disk_id") == disk_id:
            _set_pending(writer_vm, None)


def quiesce_device(t, path):
    """Flush, then drop the device from the guest so the clone is taken from settled data. Call it with the disk lock held
    since the path was looked up."""
    t.offline(path)
