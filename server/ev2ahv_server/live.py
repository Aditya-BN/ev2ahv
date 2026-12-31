"""Live mode: real environments and the real engine behind the same API the mock serves.

Each VM in a plan becomes one engine plan (YAML under ~/.local/share/ev2ahv/ui/<plan id>/). Engine steps run
through runner.py in a child process. A worker loop moves every VM through its pipeline:

  Preparing: guest-prep (automatic mode) -> prep-check     Seeding: seed
  Ready to Cutover: resync every schedule.resync_minutes   Cutover in Progress: [discard-target, resync] cutover
  Rolling Back: rollback

Job state is not kept across restarts: a VM whose job vanished is simply resumed, since every engine step can be
rerun (sync continues from its last committed chunk, cutover skips finished steps).
"""
import glob, hashlib, json, logging, os, re, shlex, subprocess, sys, threading, time

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ev2ahv import credentials, everrun, everrun_api, leastpriv, plan as planlib, workflow  # noqa: E402
from . import cutover_sched  # noqa: E402
from ev2ahv.prism import Prism  # noqa: E402
from . import bandwidth  # noqa: E402
from .nicmap import NicMapError, resolve_nic_subnets  # noqa: E402
from . import notify  # noqa: E402

DATA = os.path.expanduser("~/.local/share/ev2ahv/ui")
SECRETS = os.path.expanduser("~/.config/ev2ahv/ui-secrets")
# Name guard: only VMs whose name starts with settings["source_name_prefix"] can be migrated. Empty (no guard) unless
# the setting or EV2AHV_DEFAULT_NAME_PREFIX says otherwise (the lab uses ev2ahv-, because its other VMs belong to someone
# else); api.migrate_name_guard stores ev2ahv- on upgrade for an appliance already in use. Appliance Settings changes it.
# EV2AHV_ALLOW_ANY_SOURCE=1 is the old switch and still overrides the setting (deprecated).
GUARD_PREFIX = os.environ.get("EV2AHV_DEFAULT_NAME_PREFIX", "")
ALLOW_ANY = os.environ.get("EV2AHV_ALLOW_ANY_SOURCE") == "1"


def guard_prefix(settings=None):
    if ALLOW_ANY:
        return ""
    p = (settings or {}).get("source_name_prefix", GUARD_PREFIX)
    return p if isinstance(p, str) else GUARD_PREFIX


def name_allowed(name, settings=None):
    return name.startswith(guard_prefix(settings))
# On the appliance the appliance itself is the writer; elsewhere the lab's helper VM.
DEFAULT_WRITER = ({"local": True} if os.environ.get("EV2AHV_APPLIANCE") == "1"
                  else {"vm": "ev2ahv-writer", "host": "10.12.136.211", "user": "nutanix"})
log = logging.getLogger("ev2ahv.live")


class LiveError(Exception):
    pass


def _node(node, ssh_user="root", storage_path=everrun.DEFAULT_STORAGE):
    return everrun.node_transport(node, ssh_user or "root", None, storage_path or everrun.DEFAULT_STORAGE)


def _ssh(node, cmd, ssh_user="root", storage_path=everrun.DEFAULT_STORAGE):
    t = _node(node, ssh_user, storage_path)
    try:
        return t.run(cmd)
    finally:
        getattr(t, "close", lambda: None)()


def prism_for(provider, secret):
    key, pw = secret(f"provider:{provider['id']}:api_key"), secret(f"provider:{provider['id']}:password")
    c = credentials.Credentials(provider["address"], api_key=key, username=None if key else provider["username"],
                                password=None if key else pw, source="ui")
    return Prism(c)


def prism_env(provider, secret):
    key, pw = secret(f"provider:{provider['id']}:api_key"), secret(f"provider:{provider['id']}:password")
    env = {"NTNX_PC": provider["address"]}
    if key:
        env["NTNX_API_KEY"] = key
    else:
        env.update(NTNX_USERNAME=provider["username"], NTNX_PASSWORD=pw or "")
    return env


# ------------------------------------------------------------------ environments

def probe(body):
    """Validate an environment before saving it. Returns {'version': ...}."""
    if body.type == "aos":
        c = credentials.Credentials(body.address, api_key=body.api_key, username=None if body.api_key else body.username,
                                    password=None if body.api_key else body.password, source="ui")
        try:
            n = len(Prism(c).list_vms(select="name"))
        except Exception as e:
            raise LiveError(f"Cannot reach Prism Central {body.address}: {e}")
        return {"version": f"Prism Central ({n} VMs visible)"}
    if body.type == "plans":
        d = os.path.expanduser(body.address)
        if not os.path.isdir(d):
            raise LiveError(f"{d} is not a directory on the ev2ahv server")
        return {"version": "plan files"}
    errs = []
    user = getattr(body, "ssh_user", "root") or "root"
    sp = getattr(body, "storage_path", everrun.DEFAULT_STORAGE)
    if user != "root":
        try:
            leastpriv.check_inputs(user, sp)
        except ValueError as e:
            raise LiveError(str(e))
    for n in body.node_addresses:
        try:
            t = _node(n, user, sp)
            t.run(everrun.virsh_ro(t, "list", "--all", "--name") + " >/dev/null")
            if user != "root":
                t.caps()   # the root-owned helper from the Least-privilege setup must be installed
        except Exception as e:
            errs.append(f"{n}: {e}")
    if errs:
        raise LiveError("everRun node(s) not reachable over SSH with the ev2ahv key: " + "; ".join(errs)
                        + (f". Run the Least-privilege setup (Environment details) on every node for {user}; see docs/least-privilege.md"
                           if user != "root" else
                           ". Add the key shown on the Health page (Appliance SSH key) to root's authorized_keys on "
                           "every node; see docs/appliance.md, Authorize the appliance SSH key"))
    return {"version": "everRun"}


def subnet_list(pr):
    """Subnets with their type and, for overlay subnets, the VPC name (D8c). VPC names are best effort."""
    try:
        vpcs = {v["extId"]: v.get("name") for v in pr._all("/networking/v4.0/config/vpcs")}
    except Exception:
        vpcs = {}
    out = []
    for s in pr._all("/networking/v4.0/config/subnets"):
        typ = s.get("subnetType") if s.get("subnetType") in ("VLAN", "OVERLAY") else ""
        vpc = s.get("vpcReference") or (s.get("vpc") or {}).get("extId")
        out.append({"id": s["extId"], "name": s["name"], "type": typ,
                    "vpc": (vpcs.get(vpc) or vpc) if typ == "OVERLAY" and vpc else None})
    return sorted(out, key=lambda x: (x["type"] != "VLAN", x["name"].lower()))


def refresh(doc, secret, settings=None):
    t = doc["type"]
    if t == "aos":
        pr = prism_for(doc, secret)
        doc["clusters"] = [{"id": c["extId"], "name": c["name"]} for c in pr._all("/clustermgmt/v4.2/config/clusters")
                           if "PRISM_CENTRAL" not in (c.get("config", {}).get("clusterFunction") or [])]
        doc["containers"] = [{"id": c["containerExtId"], "name": c["name"], "cluster": c.get("clusterExtId")}
                             for c in pr._all("/clustermgmt/v4.2/config/storage-containers")
                             if not c["name"].startswith(("NutanixManagementShare", "SelfServiceContainer"))]
        doc["subnets"] = subnet_list(pr)
        try:
            doc["projects"] = pr.projects()
        except Exception as e:   # a key without project rights still works for everything else
            log.warning("Prism %s: cannot list projects: %s", doc.get("address"), e)
            doc["projects"] = []
        doc["vm_count"] = len(pr.list_vms(select="name"))
    elif t == "plans":
        doc["workloads"] = _plan_file_workloads(os.path.expanduser(doc["address"]), settings)
    else:
        doc["workloads"] = _everrun_workloads(doc["node_addresses"], settings, doc.get("ssh_user", "root"),
                                              doc.get("storage_path", everrun.DEFAULT_STORAGE))
        _fill_availability(doc, secret, settings=settings)
    doc["vm_count"] = len(doc.get("workloads", [])) if t != "aos" else doc["vm_count"]
    doc["status"], doc["error"], doc["last_refreshed"] = "Connected", None, time.time()
    return doc


def _everrun_workloads(nodes, settings=None, ssh_user="root", storage_path=everrun.DEFAULT_STORAGE):
    states = {}
    for n in nodes:
        t = _node(n, ssh_user, storage_path)
        for name in everrun.list_domains(t):
            states.setdefault(name.strip(), {})[n] = everrun.domain_state(t, name.strip())
    out = []
    for name, st in sorted(states.items()):
        running = [n for n, s in st.items() if s == "running"]
        host = running[0] if running else next(iter(st))
        ht = _node(host, ssh_user, storage_path)
        xml = ht.run(everrun.virsh_ro(ht, "dumpxml", name))
        info = everrun.parse_domain(xml)
        windows = "<hyperv" in xml
        warn = []
        if not name_allowed(name, settings):
            warn.append(f"Name guard: only {guard_prefix(settings)}* VMs can be migrated (Appliance Settings)")
        if windows and all(d["dev"].startswith("vd") for d in info["disks"]):
            warn.append("virtio-blk only: boot disk must stay PCI until conversion")
        if len(running) != 1:
            warn.append(f"Not running on exactly one node ({st})")
        size = 0
        for d in info["disks"]:
            try:
                size += everrun.file_size(ht, d["path"]) - everrun.TRAILER_BYTES
            except Exception:
                pass
        out.append({"id": name, "name": name, "os_type": "windows" if windows else "linux",
                    "os_name": "Windows" if windows else "Linux", "power_state": "On" if running else "Off",
                    "availability": "",   # filled from the everRun web API by _fill_availability
                    "active_node": host, "vcpus": info["vcpus"], "memory_mib": info["memory_mib"],
                    "firmware": info["firmware"], "disks": len(info["disks"]), "total_bytes": size,
                    "nics": [{"network": n.get("network") or "sharednetwork", "mac": n["mac"], "ip": None,
                              "model": n.get("model")} for n in info["nics"]],
                    "warnings": warn})
    return out


STOPPED_WARNING = ("Stopped on everRun: libvirt does not define a stopped guest, so its disks, CPU and memory are "
                   "unknown. Start it on everRun and refresh before migrating it")


def _fill_availability(doc, secret, api=everrun_api.EverRun, settings=None):
    """FT or HA per workload from the everRun web API (virsh shows a paused partner for both, so it cannot tell),
    and the guests virsh cannot see because they are stopped (D22). Best effort: on any error the column stays blank,
    stopped guests stay unlisted, and discovery still works."""
    pw = secret(f"provider:{doc['id']}:password") if doc.get("id") else None
    if not (pw and doc.get("address")):
        return
    try:
        client = api(doc["address"], doc.get("username") or "admin", pw, timeout=30)
        inv = client.inventory() if hasattr(client, "inventory") else \
            {n: {"state": "", "availability": a} for n, a in client.availability().items()}
    except Exception as e:
        log.warning("everRun %s: cannot read FT/HA from the web API: %s", doc["address"], e)
        return
    try:   # D19: "everRun 8.1.1-285" instead of just "everRun"
        ver = client.system_version() if hasattr(client, "system_version") else ""
        if ver:
            doc["version"] = f"everRun {ver}"
    except Exception as e:
        log.warning("everRun %s: cannot read the version: %s", doc["address"], e)
    workloads = doc.setdefault("workloads", [])
    seen = {w["name"] for w in workloads}
    for w in workloads:
        w["availability"] = (inv.get(w["name"]) or {}).get("availability", "")
    for name, v in sorted(inv.items()):
        if name in seen or v["state"].lower() not in ("stopped", "shutoff", "off", "powered off", "halted"):
            continue
        warn = [STOPPED_WARNING]
        if not name_allowed(name, settings):
            warn.insert(0, f"Name guard: only {guard_prefix(settings)}* VMs can be migrated (Appliance Settings)")
        workloads.append({"id": name, "name": name, "os_type": "other", "os_name": "unknown (stopped)",
                          "power_state": "Off", "availability": v["availability"], "active_node": "",
                          "vcpus": 1, "memory_mib": 1024, "firmware": "bios", "disks": 0, "total_bytes": 0,
                          "nics": [], "warnings": warn})


def _plan_file_workloads(d, settings=None):
    out = []
    for f in sorted(glob.glob(os.path.join(d, "*.yaml"))):
        try:
            p = planlib.load(f)
        except Exception as e:
            out.append({"id": os.path.basename(f), "name": os.path.basename(f), "os_type": "other",
                        "power_state": "Off", "warnings": [f"Invalid plan: {e}"]})
            continue
        g = p.get("guest") or {}
        t = p["target"]
        warn = ([] if name_allowed(t["vm_name"], settings)
                else [f"Name guard: target must be {guard_prefix(settings)}* (Appliance Settings)"])
        out.append({"id": os.path.basename(f), "name": p["name"], "os_type": g.get("os", "other"),
                    "os_name": f"{g.get('os', 'unknown')} ({os.path.basename(f)})", "power_state": "On",
                    "availability": "", "active_node": p["source"].get("host", ""),
                    "vcpus": int(t.get("cores", 1)) * int(t.get("sockets", 1)), "memory_mib": int(t["memory_mib"]),
                    "firmware": t.get("firmware", "bios"), "disks": len(p["disks"]),
                    "total_bytes": sum(int(x.get("size_bytes") or 0) for x in p["disks"]),
                    "nics": [{"network": n["subnet"], "mac": n.get("mac", ""), "ip": g.get("address")}
                             for n in p.get("nics") or []], "warnings": warn,
                    "_file": f, "_target": t["vm_name"]})
    return out


# ------------------------------------------------------------------ engine plans

def remove_secret_files():
    """Before 0.3.11 the Windows password of a plan was also kept in ui-secrets/<plan id>.env. Steps now get it from the
    encrypted store through their environment."""
    for f in glob.glob(os.path.join(SECRETS, "*.env")) + glob.glob(os.path.join(SECRETS, "*.env.tmp")):
        if re.match(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.env(\.tmp)?$", os.path.basename(f)):
            os.remove(f)


def engine_plan(plan, vm, src, wl, secret, settings):
    """Build (or rebuild) the engine plan for one VM and return its path."""
    vs = (plan.get("vm_settings") or {}).get(vm["id"]) or {}
    prep = plan["prep"]
    nm = plan.get("network_map") or []
    if src["type"] == "plans":
        p = planlib.load(wl["_file"])
        if (settings.get("writer") or DEFAULT_WRITER).get("local"):
            p["writer"] = {"local": True}
    else:
        if not name_allowed(vm["name"], settings):
            raise LiveError(f"Name guard: only {guard_prefix(settings)}* source VMs can be migrated. "
                            "Change it in Appliance Settings")
        info = everrun.discover(vm["name"], src["node_addresses"], ssh_user=src.get("ssh_user", "root"),
                                storage_path=src.get("storage_path", everrun.DEFAULT_STORAGE))
        p = everrun.build_plan(info, vs.get("target_name") or vm["name"], None, "avcli",
                               writer=settings.get("writer") or DEFAULT_WRITER, disk_bus=vs.get("disk_bus") or "scsi",
                               plan_name=engine_for(plan, vm), ssh_user=src.get("ssh_user", "root"),
                               storage_path=src.get("storage_path", everrun.DEFAULT_STORAGE))
        # everRun web API (no Java); the password reaches the command only through EV2AHV_EVERRUN_PASS
        api = (f"{shlex.quote(sys.executable)} -I {shlex.quote(os.path.join(ROOT, 'ev2ahv', 'everrun_api.py'))} "
               f"--host {shlex.quote(src['address'])} --user {shlex.quote(src['username'])}")
        q = shlex.quote(vm["name"])
        p["source"]["power"].update(status=f"{api} status {q}", stop=f"{api} stop {q}", start=f"{api} start {q}")
    if vs.get("source_mode") == "snapshot_export" and src["type"] == "everrun":
        if not settings.get("feature_snapshot_export"):
            raise LiveError("Snapshot export is a preview feature that is off (Appliance Settings)")
        ex = settings.get("snapshot_export") or {}
        if not (ex.get("node_path") and ex.get("appliance_path")):
            raise LiveError("Snapshot export needs the export share paths: settings snapshot_export.node_path (as the "
                            "everRun node mounts it) and appliance_path (as this appliance mounts it)")
        p["source"].update(type="snapshot_export", preview=True, vm=vm["name"], everrun_user=src["username"],
                           export={"node_path": ex["node_path"], "appliance_path": ex["appliance_path"],
                                   "format": ex.get("format", "vhdx")})
        p["source"].pop("qemu_domain", None)
    # D28: the bandwidth policy in force now. The rate file lets the engine follow a schedule change mid-pass; the server
    # rewrites it every few seconds while a job runs (Live.tick)
    eff = bandwidth.effective_limit(settings, src.get("id"), plan)
    p["source"]["max_mbps"] = eff["limit_mbps"]
    p["source"]["rate_file"] = rate_path(plan, vm)
    bandwidth.write_rate_file(p["source"]["rate_file"], eff["limit_mbps"])
    t = p["target"]
    if vs.get("target_name"):
        t["vm_name"] = vs["target_name"]
    if plan.get("project") and plan["project"] != "None":
        t["project"] = plan["project"]
    tests = [m.get("test_subnet") for m in plan.get("network_map") or [] if m.get("test_subnet")]
    if tests:   # D8d: test migration boots the clone here (new MACs); NICs without a test subnet of their own use this one
        t["test_subnet"] = tests[0]
    for k_ui, k_eng in (("vcpus", "cores"), ("memory_mib", "memory_mib"), ("firmware", "firmware"),
                        ("disk_bus", "disk_bus"), ("convert_to_scsi", "convert_to_scsi")):
        if vs.get(k_ui) is not None:
            t[k_eng] = vs[k_ui]
    if vs.get("vcpus"):
        t["sockets"] = 1
    if vs.get("rollback_source") == "leave_off":
        # D8b: a rollback powers the AHV VM off and then leaves the source as it is (stopped). The engine starts the
        # source only when the plan has source.power.start.
        (p["source"].get("power") or {}).pop("start", None)
    if vs.get("final_verify") in ("full", "sample", "none"):
        p.setdefault("sync", {})["final_verify"] = vs["final_verify"]
    if vs.get("cbt") == "auto" and vs.get("cbt_confirmed") and p["source"].get("type") == "direct" \
            and p["source"].get("qemu_domain") and p["source"].get("sudo") != "exact":
        p.setdefault("sync", {})["cbt"] = "auto"   # default stays off; the plan validator rejects auto elsewhere
    if plan.get("cluster"):
        t["cluster"] = plan["cluster"]
    if plan.get("container"):
        t["container"] = plan["container"]
    nics = p.get("nics") or []
    if nm or vs.get("nic_subnets") or src["type"] != "plans":   # a plan file with no mapping keeps its own subnets
        # D29: plan files have no source network names; their NICs are matched by position only through overrides
        try:
            picks, warns = resolve_nic_subnets([{"network": n.get("source_network"), "mac": n.get("mac")} for n in nics],
                                               nm, vs.get("nic_subnets"))
        except NicMapError as e:
            raise LiveError(str(e))
        for w in warns:
            log.warning("%s: %s", vm["name"], w)
        for n, (sub, test_sub) in zip(nics, picks):
            n["subnet"] = sub
            if test_sub:
                n["test_subnet"] = test_sub
            else:
                n.pop("test_subnet", None)
    for n in nics:
        # D23: a NIC without a known MAC (plan-file sources) cannot keep one, whatever the wizard says
        n["keep_mac"] = bool(prep.get("retain_mac", True)) and bool(n.get("mac"))
    if src["type"] == "plans" and not p.get("guest"):
        p.pop("guest", None)   # plan file without guest handling (e.g. the fake source): keep it that way
        return _write(plan, vm, p)
    g = p.get("guest") or {}
    if src["type"] != "plans":
        g = {"os": wl["os_type"] if wl["os_type"] in ("windows", "linux") else "linux"}
        addr = vs.get("guest_address") or next((n.get("ip") for n in wl.get("nics", []) if n.get("ip")), None)
        if addr:
            g["address"] = addr
            p["verify"] = {"ip": addr, "port": 5985 if g["os"] == "windows" else 22, "timeout": 900,
                           **({"ssh_user": "root", "commands": ["hostname"]} if g["os"] == "linux" else {})}
    g["prep"] = "none" if prep.get("bypass_guest_ops") else ("auto" if prep.get("mode") == "automatic" else "manual")
    if g["prep"] == "auto" and not g.get("address"):
        g["prep"] = "manual"   # no address to reach the guest: the UI says so in the checks
    g["ngt"] = bool(prep.get("install_ngt"))
    if prep.get("virtio_source"):
        g["virtio_iso"] = prep["virtio_source"]
    winpw, linpw = secret(f"plan:{plan['id']}:windows_password"), secret(f"plan:{plan['id']}:linux_password")
    if g.get("os") == "windows":
        g["user"] = prep.get("windows_user") or "Administrator"
        if winpw:
            g["password_env"] = "EV2AHV_WIN_PASS"       # set by Live._env, never written to disk
            g.pop("password_file", None)
    elif g.get("os") == "linux":
        g["user"] = prep.get("linux_user") or "root"
    p["guest"] = g
    return _write(plan, vm, p)


def plan_path(plan, vm):
    return os.path.join(DATA, plan["id"], re.sub(r"[^\w.-]", "_", vm["id"]) + ".yaml")


def new_engine_name(pid, plan_name, vm):
    """Name of a VM's engine plan: its data folder, image and bitmap names. Chosen once, when the plan is first saved,
    and stored in the VM as "engine", so renaming the plan does not lose the seeded data. The hash keeps names apart
    that would read the same (plan app, VM prod-db and plan app-prod, VM db); the length suits a socket path."""
    slug = lambda s, n: re.sub(r"[^A-Za-z0-9.-]", "_", s)[:n]
    h = hashlib.sha256(f"{pid}/{vm['id']}".encode()).hexdigest()[:8]
    return f"ui-{slug(plan_name, 24)}-{slug(vm['name'], 32)}-{h}"


def engine_for(plan, vm):
    return vm.get("engine") or engine_name(plan, vm) or new_engine_name(plan["id"], plan["name"], vm)


def migrate_engine_names(store):
    """Plans saved before 0.3.11 have no stored names. A VM whose engine plan exists keeps the name in it."""
    for p in store.all("plan"):
        old = [v for v in p["vms"] if not v.get("engine")]
        for v in old:
            v["engine"] = engine_for(p, v)
        if old:
            store.put("plan", p)


def has_engine_state(plan, vm):
    """True when an engine step has run for this VM, so it may have staging disks. The name in the engine
    plan file counts: a plan that came from a file keeps its own name, whatever the VM has stored."""
    name = engine_name(plan, vm) or vm.get("engine")
    return bool(name) and os.path.exists(os.path.join(workflow.plan_dir(name), "state.db"))


def engine_name(plan, vm):
    """Name in the VM's engine plan file, or None before its first step wrote one."""
    try:
        with open(plan_path(plan, vm)) as fh:
            return (yaml.safe_load(fh) or {}).get("name")
    except FileNotFoundError:
        return None


def rate_path(plan, vm):
    return os.path.join(DATA, plan["id"], re.sub(r"[^\w.-]", "_", vm["id"]) + ".rate")


def _write(plan, vm, p):
    planlib.validate(p)
    path = plan_path(plan, vm)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    planlib.dump(p, path)
    return path


# Steps that run while the source is (or may be) stopped. everRun undefines a stopped guest in libvirt, so discovery
# cannot see it; these steps reuse the engine plan written when the VM was seeded (same disks, same source).
REUSE_PLAN_STEPS = {"rollback", "cutover", "discard-target", "guest-cleanup", "cleanup", "status", "discard-test",
                    "cleanup-staging"}
# After a rollback the source is stopped or still booting, so its first resyncs also reuse the seeded plan (D16),
# and a failed one is retried a few times (the source may not answer yet) instead of marking the VM Failed.
ROLLBACK_RESYNC_RETRIES = 20
ROLLBACK_RESYNC_RETRY_SECONDS = 60


TIMINGS = ("downtime_seconds", "final_sync_seconds", "image_upload_seconds", "conversion_seconds", "last_resync_seconds")


def cutover_summary(r, now=None):
    """Reduce the engine's cutover result to what the plan keeps (models.CutoverResult).

    The engine returns {"vm", "timings", "verify", "conversion"}; verify may hold command output, so only its
    short scalar fields (power, reachable) are kept."""
    t = r.get("timings") or {}
    verify = {k: val for k, val in (r.get("verify") or {}).items() if isinstance(val, (str, int, float, bool))}
    out = {"completed_at": now or time.time(), "target_vm_id": r.get("vm"), "verify": verify}
    out.update({k: t[k] for k in TIMINGS if t.get(k) is not None})
    n = r.get("ngt")
    if n:
        out["ngt"] = {k: n[k] for k in ("status", "version", "error") if n.get(k) is not None}
    if t.get("final_verify") in ("full", "sample", "none"):
        out["final_verify"] = t["final_verify"]
    fs = [d for d in (r.get("final_sync") or {}).values() if isinstance(d, dict)]
    if fs:   # per disk: bytes sent, verified passes, and how the target was checked (sample->full if the sample differed)
        out["final_sync_sent_bytes"] = sum(int(d.get("sent_bytes") or 0) for d in fs)
        out["final_verified_rounds"] = min(int(d.get("verified_rounds") or 0) for d in fs)
        out["final_verify"] = next((d["final_verify"] for d in fs if d.get("final_verify") == "sample->full"),
                                   fs[0].get("final_verify") or out.get("final_verify"))
    return out


def keep_cutover(v, now=None):
    """A rollback clears cutover_result (the VM is no longer cut over). Its numbers stay for the migration report."""
    if v.get("cutover_result"):
        v.setdefault("past_cutovers", []).append(dict(v["cutover_result"], rolled_back_at=now or time.time()))


# ------------------------------------------------------------------ jobs and the worker loop

SEED_WAITS = "waiting for another seed"
ETA_WINDOW = 120   # seconds of recent progress the ETA is based on


def eta_seconds(hist, now, frac, window=ETA_WINDOW):
    """Remaining seconds from the progress rate over the last `window` seconds (D20). A since-start average was far off
    on sparse disks, where holes go by fast and allocated data slowly. hist is a list of (time, fraction), updated."""
    hist.append((now, frac))
    while len(hist) > 2 and now - hist[1][0] >= window:
        hist.pop(0)
    t0, f0 = hist[0]
    if frac < 0.02 or now - t0 < 10 or frac <= f0:
        return None
    return int((1 - frac) * (now - t0) / (frac - f0))


class Live:
    def __init__(self, store, lock, finish, bump):
        self.store, self.lock, self.finish, self.bump = store, lock, finish, bump
        self.jobs = {}   # (plan id, vm id) -> {"proc", "action", "started"}

    def settings(self):
        return self.store.get("settings", "settings") or {}

    def _status(self, plan, vm):
        p = self.store.get("plan", plan["id"]) or {}
        return next((v["status"] for v in p.get("vms", []) if v["id"] == vm["id"]), None)

    # -- helpers to read-modify-write one VM under the lock
    def _update(self, pid, vid, fn, job=None):
        """Returns False when nothing was saved: the plan is gone, or the user stopped `job` in the meantime, and what
        the user chose (paused, cancelled) must not be replaced by what the job wanted to say."""
        with self.lock:
            p = self.store.get("plan", pid)
            if not p or (job and job["cancelled"]):
                return False
            for v in p["vms"]:
                if v["id"] == vid:
                    fn(p, v)
            self.store.put("plan", self.finish(p))
        self.bump()
        return True

    def _env(self, plan):
        env = dict(os.environ)
        tgt = self.store.get("provider", (plan.get("target") or {}).get("id"))
        src = self.store.get("provider", (plan.get("source") or {}).get("id"))
        if tgt:
            env.update(prism_env(tgt, self.store.secret))
        if src and src["type"] == "everrun":
            env["EV2AHV_EVERRUN_PASS"] = self.store.secret(f"provider:{src['id']}:password") or ""
        winpw = self.store.secret(f"plan:{plan['id']}:windows_password")
        if winpw:
            env["EV2AHV_WIN_PASS"] = winpw
        env["PYTHONPATH"] = os.path.join(ROOT, "server") + os.pathsep + ROOT
        return env

    def ensure_plan(self, plan, vm, step=None):
        existing = plan_path(plan, vm)
        if step == "rollback" and os.path.exists(existing):
            return existing   # the source is stopped after a cutover: never rediscover it
        src = self.store.get("provider", plan["source"]["id"])
        wl = next((w for w in src.get("workloads", []) if w["id"] == vm["id"]), None)
        try:
            if not wl:
                raise LiveError(f"{vm['name']} is no longer in {src['name']}. Refresh the environment")
            return engine_plan(plan, vm, src, wl, self.store.secret, self.settings())
        except Exception as e:
            reuse = step in REUSE_PLAN_STEPS or (step == "resync" and vm.get("rolled_back"))
            if reuse and os.path.exists(existing):
                log.warning("%s: %s; using the engine plan from the seed (%s)", vm["name"], e, existing)
                return existing
            raise

    def launch(self, plan, vm, steps, on_done, force=False):
        """Run engine steps for one VM in sequence in a background thread."""
        key = (plan["id"], vm["id"])
        env = self._env(plan)
        with self.lock:
            if key in self.jobs:
                return
            job = self.jobs[key] = {"action": steps[0], "started": time.time(), "proc": None, "cancelled": False}

        def run():
            try:
                work()
            except Exception:
                log.exception("job of %s failed", vm["name"])
            finally:
                # only now, after the outcome is saved: a VM without a job and with its old status would run again
                with self.lock:
                    self.jobs.pop(key, None)

        def work():
            logf = os.path.join(DATA, plan["id"], re.sub(r"[^\w.-]", "_", vm["id"]) + ".log")
            result, error = None, None
            try:
                path = self.ensure_plan(plan, vm, steps[0])
                guest = planlib.load(path).get("guest") or {}
                ran = []
                for step in steps:
                    if step == "guest-prep" and guest.get("prep") != "auto":
                        continue   # manual, bypassed, or no guest handling in this plan

                    job["action"] = step
                    ran.append(step)
                    if not self._update(plan["id"], vm["id"], lambda p, v: v.update(phase=step, stage=None), job):
                        return
                    argv = [sys.executable, "-m", "ev2ahv_server.runner", path, step]
                    if force and step == "cutover":
                        argv.append("--force")
                    self.store.event("info", f"{step} started", plan=plan["name"], vm=vm["name"])
                    with open(logf, "a") as lf:
                        lf.write(f"\n=== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {step}\n")
                        lf.flush()
                        with self.lock:      # stop() either sees the process or keeps it from starting
                            if job["cancelled"]:
                                return
                            proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=lf, text=True)
                            job["proc"] = proc
                        result, error = None, None
                        for line in proc.stdout:
                            if not line.startswith("EV2AHV "):
                                continue
                            msg = json.loads(line[7:])
                            if "progress" in msg:
                                self._progress(plan["id"], vm["id"], step, msg["progress"], job)
                            if "stage" in msg:
                                self._update(plan["id"], vm["id"], lambda p, v, s=msg["stage"]: v.update(stage=s), job)
                            result, error = msg.get("result", result), msg.get("error", error)
                        rc = proc.wait()
                    if job["cancelled"]:
                        return
                    if rc in (-15, -1):
                        # stopped by a service stop or reboot, not by the user: leave the status as it is so the
                        # worker resumes the step after restart (every step can be rerun safely)
                        self.store.event("warning", f"{step} interrupted by a service stop; it resumes on restart",
                                         plan=plan["name"], vm=vm["name"])
                        job["cancelled"] = True
                        return
                    if rc != 0:
                        error = error or f"{step} exited with {rc}. See the job log"
                        break
                    if step == "prep-check":
                        self._update(plan["id"], vm["id"], lambda p, v: v.update(checks=result or []), job)
            except Exception as e:
                error = str(e)
            if job["cancelled"]:
                return
            if error and job["action"] == "resync" and self._retry_resync(plan, vm, error, job):
                return
            if error and job["action"] == "guest-cleanup":
                # D8b: automatic cleanup after a cutover. The migration itself is done and verified, so a failed
                # cleanup must not turn the VM Failed; it is reported and can be run by hand.
                self.store.event("error", f"guest-cleanup failed: {error}. The VM stays Completed; run the cleanup "
                                 "script by hand", plan=plan["name"], vm=vm["name"])
                self._update(plan["id"], vm["id"], lambda p, v: v.update(cleanup_done=True, cleanup_error=error[:300],
                                                                        phase=None, stage=None), job)
            elif error:
                self.store.event("error", f"{job['action']} failed: {error}", plan=plan["name"], vm=vm["name"])
                notify.emit(self.store, "failed", plan["name"], vm["name"], f"{job['action']}: {error}")
                self._update(plan["id"], vm["id"],
                             lambda p, v: v.update(fail_from=v["status"], status="Failed", error=f"{job['action']}: {error}",
                                                  phase=None, stage=None), job)
            else:
                self.store.event("info", f"{' + '.join(ran)} finished", plan=plan["name"], vm=vm["name"])
                prev = []

                def done(p, v):
                    prev.append(v.get("status"))
                    on_done(p, v, result)
                    v.update(phase=None, stage=None)
                if not self._update(plan["id"], vm["id"], done, job):
                    return
                kind = {("Seeding", "Ready to Cutover"): "ready", ("Cutover in Progress", "Completed"): "cutover",
                        ("Rolling Back", "Ready to Cutover"): "rollback"}.get((prev[0] if prev else None, self._status(plan, vm)))
                if kind:
                    notify.emit(self.store, kind, plan["name"], vm["name"])

        threading.Thread(target=run, daemon=True, name=f"job-{vm['name']}").start()

    def _retry_resync(self, plan, vm, error, job=None):
        """After a rollback the source may take minutes to boot. Keep the VM Ready to Cutover and let the worker try
        the resync again in a minute, up to ROLLBACK_RESYNC_RETRIES times. Returns True when a retry was scheduled."""
        if not vm.get("rolled_back"):
            return False
        resync = 60 * int((plan.get("schedule") or {}).get("resync_minutes") or 60)
        left = []

        def fn(p, v):
            n = v.get("resync_retries", 0)
            if v.get("rolled_back") and v.get("status") == "Ready to Cutover" and n < ROLLBACK_RESYNC_RETRIES:
                v.update(resync_retries=n + 1, phase=None,
                         last_sync_at=time.time() - resync + ROLLBACK_RESYNC_RETRY_SECONDS)
                left.append(n + 1)
        self._update(plan["id"], vm["id"], fn, job)
        if left:
            self.store.event("warning", f"resync after rollback failed ({error}); retry {left[0]} of "
                             f"{ROLLBACK_RESYNC_RETRIES} in {ROLLBACK_RESYNC_RETRY_SECONDS} s",
                             plan=plan["name"], vm=vm["name"])
        return bool(left)

    def _progress(self, pid, vid, step, pr, job):
        frac = pr["done"] / max(pr["total"], 1)
        eta = eta_seconds(job.setdefault("hist", []), time.time(), frac)

        def fn(p, v):
            if step == "seed":
                v["seed_percent"] = round(100 * frac, 1)
                v["data_transferred_bytes"] = int(frac * (v.get("total_bytes") or 0))
            v["eta_seconds"] = eta
            v["sync_progress"] = round(100 * frac, 1)
        self._update(pid, vid, fn, job)

    def stop(self, pid, vid):
        with self.lock:
            job = self.jobs.get((pid, vid))
            if job:
                job["cancelled"] = True
                if job["proc"] and job["proc"].poll() is None:
                    job["proc"].terminate()
                return job["action"]

    def precheck(self, plan):
        for v in plan["vms"]:
            if (plan["id"], v["id"]) not in self.jobs:
                self.launch(plan, v, ["prep-check"], lambda p, vm, r: None)

    # -- the worker loop
    def loop(self):
        while True:
            time.sleep(2)
            try:
                self.tick()
            except Exception:
                log.exception("worker tick failed")

    def tick(self):
        now = time.time()
        for p in self.store.all("plan"):
            if p.get("deleting"):   # D24: waiting for staging cleanup; start nothing else, delete when done
                with self.lock:
                    cur = self.store.get("plan", p["id"])
                    gone = bool(cur) and not any(v.get("cleanup_pending") or (p["id"], v["id"]) in self.jobs
                                                 for v in cur["vms"])
                    if gone:
                        self.store.delete("plan", p["id"])
                    elif cur and not any((p["id"], v["id"]) in self.jobs for v in cur["vms"]):
                        self._delete_failed(cur)
                if gone:
                    self.store.event("info", f"plan {p['name']} deleted after its staging disks were removed "
                                     "(target VMs are kept)", plan=p["name"])
                    self.bump()
                continue
            if not p.get("started_at"):
                due = lambda x: (x.get("armed") and not x.get("started_at")
                                 and 0 < ((x.get("schedule") or {}).get("seed_at") or 0) <= now)
                if due(p):
                    with self.lock:
                        cur = self.store.get("plan", p["id"])
                        if not cur or not due(cur):    # edited, started or deleted since the list was read
                            continue
                        cur["started_at"] = now
                        for v in cur["vms"]:
                            v["status"] = "Preparing"
                        self.store.put("plan", self.finish(cur))
                    self.store.event("info", f"Scheduled plan {p['name']} started", plan=p["name"])
                    self.bump()
                continue
            resync = 60 * int((p.get("schedule") or {}).get("resync_minutes") or 60)
            for v in p["vms"]:
                with self.lock:
                    running = (p["id"], v["id"]) in self.jobs
                    seeding = any(j["action"] == "seed" for j in self.jobs.values())
                if running:
                    self._follow_policy(p, v, now)
                    continue
                s = v["status"]
                if s in ("Queued", "Preparing"):
                    steps = (["guest-prep"] if p["prep"].get("mode") == "automatic"
                             and not p["prep"].get("bypass_guest_ops") else []) + ["prep-check"]
                    self._go(p, v, steps, self._prepared)
                elif s == "Seeding":
                    # one seed at a time (T9: several at once are not tested yet). Only seeds wait here; resyncs,
                    # cutovers and rollbacks of other VMs go ahead
                    if seeding:
                        if v.get("phase") != SEED_WAITS:
                            self._update(p["id"], v["id"], lambda p_, v_: v_["status"] == "Seeding" and
                                         v_.update(phase=SEED_WAITS, stage=None))
                    else:
                        self._go(p, v, ["seed"], self._seeded)
                elif s == "Ready to Cutover" and now - (v.get("last_sync_at") or 0) > resync:
                    self._go(p, v, ["resync"], self._seeded)
                elif s == "Scheduled for Cutover":
                    self._scheduled(p, v, now)
                elif s == "Completed" and self._wants_cleanup(p, v):
                    self._go(p, v, ["guest-cleanup"], self._cleaned)
                elif s == "Cutover in Progress":
                    steps = (["discard-target", "resync"] if v.get("rolled_back") else []) + ["cutover"]
                    self._go(p, v, steps, self._cut)
                elif s == "Rolling Back":
                    self._go(p, v, ["rollback"], self._rolled_back)
                elif s == "Testing":
                    self._go(p, v, ["test"], self._tested)

    def _delete_failed(self, p):
        """The staging cleanup of a plan being deleted failed, or a restart ended it. Give the plan back, so it can be
        deleted again. Its VMs must not sync any more: some of their disks may be gone."""
        left = [v["name"] for v in p["vms"] if v.get("cleanup_pending")]
        p.pop("deleting")
        for v in p["vms"]:
            if v.pop("cleanup_pending", None) or v.get("cleaned"):
                was = v.get("fail_from") if v["status"] == "Failed" else v["status"]
                v.update(status="Completed" if was == "Completed" else "Cancelled", phase=None, stage=None)
        self.store.put("plan", self.finish(p))
        self.store.event("error", f"plan {p['name']} was not deleted: the staging disks of {', '.join(left)} could not "
                         "be removed. Delete it again to retry", plan=p["name"])
        self.bump()

    def _go(self, p, v, steps, on_done):
        """Launch from the tick, unless the VM changed since the tick read it (an edit, a cancel, a job that just
        ended); the next tick looks again."""
        with self.lock:
            cur = self.store.get("plan", p["id"])
            cv = next((x for x in (cur or {}).get("vms", []) if x["id"] == v["id"]), None)
            if cv == v and not cur.get("deleting"):
                self.launch(cur, cv, steps, on_done, force=bool(cv.get("force")) and steps[-1] == "cutover")

    def _follow_policy(self, p, v, now):
        """D28: keep the running job's rate file at the limit in force now, so a schedule boundary or a policy edit
        takes effect within seconds, in the middle of a seed or resync."""
        job = self.jobs.get((p["id"], v["id"]))
        if not job or job.get("action") not in ("seed", "resync"):
            return
        eff = bandwidth.effective_limit(self.settings(), (p.get("source") or {}).get("id"), p, now)
        old = job.get("limit")
        if old == eff["limit_mbps"]:
            return
        job["limit"] = eff["limit_mbps"]
        bandwidth.write_rate_file(rate_path(p, v), eff["limit_mbps"])
        if old is not None:
            what = "unlimited" if eff["unlimited"] else f"{eff['limit_mbps']:g} MiB/s"
            self.store.event("info", f"bandwidth limit now {what} ({eff['policy'] or eff['origin']})",
                             plan=p["name"], vm=v["name"])

    @staticmethod
    def _prepared(p, v, checks):
        v["status"] = "Seeding"

    def _scheduled(self, p, v, now):
        """D8b: one tick for a VM in Scheduled for Cutover (rules in cutover_sched.tick_vm). Works on a fresh copy of
        the plan, because the caller's copy may predate an API edit (cancel schedule, new time)."""
        ev = lambda sev, msg: self.store.event(sev, msg, plan=p["name"], vm=v["name"])
        with self.lock:
            cur = self.store.get("plan", p["id"])
            cv = next((x for x in (cur or {}).get("vms", []) if x["id"] == v["id"]), None)
            if not cv or cv["status"] != "Scheduled for Cutover":
                return
            act = cutover_sched.tick_vm(cur, cv, now, ev)
            if act != "wait":
                self.store.put("plan", self.finish(cur))
            if act == "resync":
                self.launch(cur, cv, ["resync"], self._seeded)
        if act != "wait":
            self.bump()

    @staticmethod
    def _wants_cleanup(p, v):
        """D8b: run the guest cleanup once after a verified cutover when the VM's cutover settings ask for it
        (automatic guest preparation only: manual mode only produces the script, so there is nothing to run)."""
        vs = (p.get("vm_settings") or {}).get(v["id"]) or {}
        return (bool(vs.get("post_cutover_cleanup")) and not v.get("cleanup_done") and p["prep"].get("mode") == "automatic"
                and not p["prep"].get("bypass_guest_ops") and bool(v.get("cutover_result")))

    @staticmethod
    def _cleaned(p, v, r):
        v.update(cleanup_done=True, cleanup_error=None)

    @staticmethod
    def _seeded(p, v, r):
        v.pop("resync_retries", None)
        # only a seed changes the status. A resync keeps what is there: a schedule, or a cutover or test that was asked
        # for while it ran and starts next
        v.update(status="Ready to Cutover" if v["status"] == "Seeding" else v["status"],
                 seed_percent=100.0, last_sync_at=time.time(), eta_seconds=None,
                 data_transferred_bytes=v.get("total_bytes") or v.get("data_transferred_bytes", 0))

    def _cut(self, p, v, r):
        r = r or {}
        v.update(status="Completed", rolled_back=None, force=None, cleanup_done=None, cutover_result=cutover_summary(r))
        tgt = self.store.get("provider", (p.get("target") or {}).get("id")) or {}
        if r.get("vm"):
            v["target_vm_id"] = r["vm"]
            v["target_vm_url"] = f"https://{tgt.get('address')}:9440/console/#page/explore/s/vms"

    @staticmethod
    def _tested(p, v, r):
        v.update(status="Tested", test_vm_id=(r or {}).get("test_vm"))

    @staticmethod
    def _rolled_back(p, v, r):
        keep_cutover(v)
        v.update(status="Ready to Cutover", rolled_back=True, last_sync_at=0, cutover_result=None)
