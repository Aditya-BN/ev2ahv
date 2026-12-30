"""ev2ahv web API (Move-shaped, /api/v2). Mock mode simulates progress; live mode drives the engine (C4.2).

Run: python -m ev2ahv_server [--mock] [--port 8443]
"""
import asyncio, functools, hmac, io, json, os, secrets, sys, threading, time, zipfile
from typing import Optional

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from ev2ahv import __version__, web as oldweb  # noqa: E402  (login file + hashing shared with the CLI console)

from . import bandwidth, cutover_sched, live, models as m  # noqa: E402
from ev2ahv import leastpriv, transport  # noqa: E402
from .nicmap import NicMapError, resolve_nic_subnets  # noqa: E402
from . import notify, report as reportlib  # noqa: E402
from .store import Store  # noqa: E402
from .users import UserError, Users, ldap_login, ldap_settings_ok, ldap_target, public as users_public, write_allowed  # noqa: E402

MODE = os.environ.get("EV2AHV_SERVER_MODE", "mock")
DIST = os.path.join(ROOT, "web", "dist")
SESSION_SECONDS = 12 * 3600
COOKIE = "ev2ahv_session"

store = Store()
sessions = {}
change = {"version": 0}
lock = threading.RLock()

app = FastAPI(title="ev2ahv API", version=__version__, docs_url="/api/v2/docs", openapi_url="/api/v2/openapi.json",
              redoc_url=None)


def bump():
    change["version"] += 1


def locked(fn):
    """For routes that read a plan, an environment or the settings, change it and write it back whole: the worker and
    other requests do the same, and the one that writes last would undo the others."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with lock:
            return fn(*a, **kw)
    return wrapper


# ---------------------------------------------------------------- auth

def user(ev2ahv_session: Optional[str] = Cookie(None)):
    s = sessions.get(ev2ahv_session or "")
    if not s or s["exp"] < time.time():
        raise HTTPException(401, "login required")
    return s["user"]


APPLIANCE = os.environ.get("EV2AHV_APPLIANCE") == "1"
DATA = os.path.expanduser(os.environ.get("EV2AHV_DATA", "~/.local/share/ev2ahv"))
DEFAULT_USER, DEFAULT_PASSWORD = "nutanix", "nutanix/4u"


users = Users(store)


def _ensure_users():
    """First start imports the 0.2.0 login (ui.json) as an admin. The console tool can request a reset (it drops a
    ui.reset file, which only root and the app can write): the default account gets the default password back."""
    reset = os.path.join(DATA, "ui.reset")
    users.ensure(DEFAULT_USER, DEFAULT_PASSWORD, must_change_default=APPLIANCE, reset=os.path.exists(reset))
    if os.path.exists(reset):
        os.remove(reset)
        for t in [t for t, s_ in sessions.items() if s_["user"] == DEFAULT_USER]:
            sessions.pop(t)
        store.event("warning", "UI password of the default account reset from the console")


def admin(ev2ahv_session: Optional[str] = Cookie(None)):
    s = sessions.get(ev2ahv_session or "")
    if not s or s["exp"] < time.time():
        raise HTTPException(401, "login required")
    if s.get("role") != "admin":
        raise HTTPException(403, "admin role required")
    return s["user"]


@app.middleware("http")
async def force_password_change(request: Request, call_next):
    s = sessions.get(request.cookies.get(COOKIE, ""))
    if s and s.get("must_change") and request.url.path.startswith("/api/") and request.url.path not in (
            "/api/v2/password", "/api/v2/logout", "/api/v2/appinfo", "/api/v2/token"):
        return JSONResponse({"message": "Change the default password first", "must_change": True}, status_code=403)
    if s and not write_allowed(s.get("role"), request.method, request.url.path):
        return JSONResponse({"message": "Your role (viewer) is read only"}, status_code=403)
    return await call_next(request)


@app.post("/api/v2/token")
def login(body: m.Login, response: Response):
    _ensure_users()
    u = users.check(body.username, body.password) or ldap_login(store.get("settings", "settings"), body.username,
                                                               body.password, secret=store.secret)
    if not u:
        store.event("warning", f"failed login for {body.username!r}")
        raise HTTPException(401, "Invalid username or password")
    tok = secrets.token_urlsafe(32)
    must = bool(u.get("must_change"))
    sessions[tok] = {"user": u["username"], "role": u["role"], "source": u.get("source", "local"), "exp": time.time() + SESSION_SECONDS,
                     "must_change": must}
    response.set_cookie(COOKIE, tok, httponly=True, secure=True, samesite="strict", max_age=SESSION_SECONDS)
    store.event("info", f"{u['username']} logged in")
    return {"user": u["username"], "role": u["role"], "must_change": must}


@app.post("/api/v2/logout")
def logout(response: Response, ev2ahv_session: Optional[str] = Cookie(None)):
    sessions.pop(ev2ahv_session or "", None)
    response.delete_cookie(COOKIE)
    return {}


@app.post("/api/v2/password")
def change_password(body: dict, who=Depends(user), ev2ahv_session: Optional[str] = Cookie(None)):
    if (sessions.get(ev2ahv_session or "") or {}).get("source") == "ldap":
        raise HTTPException(400, "This account comes from the directory (LDAP); change its password there")
    try:
        users.change_own(who, str(body.get("current", "")), str(body.get("new", "")), banned=(DEFAULT_PASSWORD,))
    except UserError as e:
        raise HTTPException(400, str(e))
    for s_ in sessions.values():
        if s_["user"] == who:
            s_["must_change"] = False
    store.event("info", f"{who} changed their password")
    return {}


# ---------------------------------------------------------------- users (admin)

def _drop_sessions(username, keep=None):
    for t in [t for t, s_ in sessions.items() if s_["user"] == username and t != keep]:
        sessions.pop(t)


@app.get("/api/v2/users")
def list_users(who=Depends(admin)):
    return {"entities": [users_public(u) for u in users.all()]}


@app.post("/api/v2/users")
def add_user(body: dict, who=Depends(admin)):
    try:
        u = users.create(str(body.get("username", "")), body.get("password"), str(body.get("role", "viewer")))
    except UserError as e:
        raise HTTPException(400, str(e))
    store.event("info", f"{who} added user {u['username']} ({u['role']})")
    return users_public(u)


@app.put("/api/v2/users/{name}")
def edit_user(name: str, body: dict, who=Depends(admin)):
    try:
        u = users.update(name, role=body.get("role"), password=body.get("password"), actor=who)
    except UserError as e:
        raise HTTPException(400, str(e))
    for s_ in sessions.values():
        if s_["user"] == name:
            s_["role"] = u["role"]
    if body.get("password") is not None and name != who:
        _drop_sessions(name)
    store.event("info", f"{who} changed user {name}" + (f" (role {u['role']})" if body.get("role") else "")
                + (" (password reset)" if body.get("password") is not None else ""))
    return users_public(u)


@app.delete("/api/v2/users/{name}")
def remove_user(name: str, who=Depends(admin)):
    try:
        users.delete(name, actor=who)
    except UserError as e:
        raise HTTPException(400, str(e))
    _drop_sessions(name)
    store.event("warning", f"{who} deleted user {name}")
    return {}


@app.get("/api/v2/appinfo", response_model=m.AppInfo)
def appinfo(ev2ahv_session: Optional[str] = Cookie(None)):
    s = sessions.get(ev2ahv_session or "")
    return m.AppInfo(version=__version__, mode=MODE, user=s["user"] if s else None, role=s.get("role") if s else None,
                     must_change=bool(s and s.get("must_change")), appliance=APPLIANCE)


# ---------------------------------------------------------------- environments (providers)

def _provider_out(p):
    return m.Provider(**{k: v for k, v in p.items() if k in m.Provider.model_fields})


@app.get("/api/v2/providers")
def providers(who=Depends(user)):
    ps = [_provider_out(p) for p in store.all("provider")]
    return {"entities": ps, "total": len(ps)}


def _probe(body: m.ProviderIn):
    if not body.address:
        raise HTTPException(400, "Address is required")
    if not (body.password or body.api_key) and body.type != "plans":
        raise HTTPException(400, "Password or API key is required")
    if body.type == "everrun" and not body.node_addresses:
        raise HTTPException(400, "everRun needs at least one node address for disk access")
    if MODE == "live":
        try:
            return dict(ok=True, **live.probe(body))
        except live.LiveError as e:
            raise HTTPException(400, str(e))
    return {"ok": True, "version": "8.1.1" if body.type == "everrun" else "pc.2025.1"}


@app.post("/api/v2/providers/validate")
def validate_provider(body: m.ProviderIn, who=Depends(user)):
    return _probe(body)


@app.post("/api/v2/providers", response_model=m.Provider)
def add_provider(body: m.ProviderIn, who=Depends(user)):
    info = _probe(body)

    def free():
        if any(p["name"] == body.name for p in store.all("provider")):
            raise HTTPException(409, f"An environment named {body.name} already exists")
    free()
    pid = store.new_id()
    _save_secrets(pid, body)
    doc = _new_provider(pid, body, info["version"])     # slow: reads the inventory
    with lock:
        try:
            free()
        except HTTPException:
            store.delete("provider", pid)       # its secrets
            raise
        store.put("provider", doc)
    store.event("info", f"{who} added environment {body.name}")
    bump()
    return _provider_out(doc)


def _new_provider(pid, body, version):
    role = "target" if body.type == "aos" else "source"
    doc = {"id": pid, "name": body.name, "type": body.type, "role": role, "address": body.address,
           "username": body.username, "auth": "api_key" if body.api_key else "password", "status": "Connected",
           "version": version, "node_addresses": body.node_addresses, "ssh_user": body.ssh_user or "root",
           "storage_path": body.storage_path, "last_refreshed": time.time(),
           "clusters": [], "containers": [], "subnets": [], "vm_count": 0, "workloads": []}
    if MODE == "mock":
        from . import mock
        mock.fill_provider(doc)
    else:
        _live_refresh(doc)
    return doc


def _live_refresh(doc):
    try:
        live.refresh(doc, store.secret, current_settings())
    except Exception as e:
        doc["status"], doc["error"] = "Error", str(e)


def _save_secrets(pid, body):
    store.set_secret(f"provider:{pid}:password", body.password)
    store.set_secret(f"provider:{pid}:api_key", body.api_key)


def _provider(pid):
    p = store.get("provider", pid)
    if not p:
        raise HTTPException(404, "Environment not found")
    return p


@app.get("/api/v2/least-privilege")
def least_privilege(ssh_user: str = "ev2ahv", storage_path: str = "/mnt/everrun", who=Depends(user)):
    """The exact sudoers allowlist and one-time node setup for a non-root everRun account (Environment details)."""
    try:
        return leastpriv.setup_doc(ssh_user, storage_path)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/v2/least-privilege/helper")
def least_privilege_helper(who=Depends(user)):
    return FileResponse(transport.HELPER_PATH, media_type="text/x-python", filename="ev2ahv_helper.py")


@app.get("/api/v2/providers/{pid}", response_model=m.Provider)
def get_provider(pid: str, who=Depends(user)):
    return _provider_out(_provider(pid))


@app.put("/api/v2/providers/{pid}", response_model=m.Provider)
def edit_provider(pid: str, body: m.ProviderIn, who=Depends(user)):
    _provider(pid)
    if body.password or body.api_key:
        _probe(body)
    with lock:
        p = _provider(pid)
        kept = [k for k in ("password", "api_key") if store.secret(f"provider:{pid}:{k}")]
        moved = body.address != p["address"] or set(body.node_addresses) - set(p.get("node_addresses") or [])
        if moved and kept and not (body.password or body.api_key):
            raise HTTPException(400, "The address changed. Enter the password or API key again, so the stored one is "
                                     "not sent to another system")
        if body.password or body.api_key:       # only what was entered now stays: a stored API key is used before a password
            for k in kept:
                store.drop_secret(f"provider:{pid}:{k}")
        p.update(name=body.name, address=body.address, username=body.username, node_addresses=body.node_addresses,
                 ssh_user=body.ssh_user or "root", storage_path=body.storage_path)
        if body.api_key:
            p["auth"] = "api_key"
        elif body.password:
            p["auth"] = "password"
        _save_secrets(pid, body)
        store.put("provider", p)
    store.event("info", f"{who} edited environment {p['name']}")
    bump()
    return _provider_out(p)


@app.delete("/api/v2/providers/{pid}")
@locked
def delete_provider(pid: str, who=Depends(user)):
    p = _provider(pid)
    used = [pl["name"] for pl in store.all("plan")
            if pid in ((pl.get("source") or {}).get("id"), (pl.get("target") or {}).get("id"))]
    if used:
        raise HTTPException(409, "Environment is used by plan(s): " + ", ".join(used))
    store.delete("provider", pid)
    store.event("info", f"{who} removed environment {p['name']}")
    bump()
    return {}


@app.post("/api/v2/providers/{pid}/refresh", response_model=m.Provider)
def refresh_provider(pid: str, who=Depends(user)):
    p = _provider(pid)
    p["last_refreshed"] = time.time()
    p["status"] = "Connected"
    asked = {k: p.get(k) for k in ("address", "username", "node_addresses", "ssh_user", "storage_path")}
    if MODE == "live":
        _live_refresh(p)        # slow: the environment may be edited or removed meanwhile
    with lock:
        cur = _provider(pid)
        if any(cur.get(k) != v for k, v in asked.items()):
            raise HTTPException(409, "The environment was edited during the refresh. Refresh it again")
        p["name"], p["auth"] = cur["name"], cur["auth"]
        store.put("provider", p)
    store.event("info", f"Refreshed inventory of {p['name']}")
    bump()
    return _provider_out(p)


@app.get("/api/v2/providers/{pid}/workloads")
def workloads(pid: str, who=Depends(user)):
    p = _provider(pid)
    if p["role"] != "source":
        raise HTTPException(400, "Workloads are listed for source environments only")
    w = [m.Workload(**{k: v for k, v in x.items() if not k.startswith("_")}) for x in p.get("workloads", [])]
    return {"entities": w, "total": len(w)}


# ---------------------------------------------------------------- plans

VM_ACTIONS = {
    "Queued": ["cancel"],
    "Preparing": ["pause", "cancel"],
    "Seeding": ["pause", "cancel"],
    "Paused": ["resume", "cancel"],
    "Ready to Cutover": ["cutover", "resync", "test", "pause", "cancel"],
    "Scheduled for Cutover": ["cutover", "unschedule", "cancel"],
    "Testing": [],
    "Tested": ["cutover", "resync", "test", "discard", "cancel"],
    "Cutover in Progress": [],
    "Rolling Back": [],
    "Completed": ["rollback"],
    "Failed": ["retry", "cancel"],
    "Cancelled": [],
}


# Test migration (D8d) works in live mode too: the engine clones the staging disks onto the test subnet.
LIVE_UNSUPPORTED = set()


def finish(plan):
    """Derive plan status, counts, per-VM actions and the plan-row menu from VM states."""
    vms = plan["vms"]
    c = {"total": len(vms), "in_progress": 0, "ready_to_cutover": 0, "failed": 0, "paused": 0, "completed": 0}
    for v in vms:
        s = v["status"]
        v["actions"] = [a for a in VM_ACTIONS.get(s, []) if a not in LIVE_UNSUPPORTED] if plan.get("started_at") else []
        if s in ("Preparing", "Seeding", "Cutover in Progress", "Testing", "Rolling Back") or (s == "Queued" and plan.get("started_at")):
            c["in_progress"] += 1
        elif s in ("Ready to Cutover", "Tested", "Scheduled for Cutover"):
            c["ready_to_cutover"] += 1
        elif s == "Failed":
            c["failed"] += 1
        elif s == "Paused":
            c["paused"] += 1
        elif s == "Completed":
            c["completed"] += 1
    plan["counts"] = c
    plan["data_migrated_bytes"] = sum(v.get("data_transferred_bytes", 0) for v in vms)
    states = {v["status"] for v in vms}
    if not plan.get("started_at"):
        sched = (plan.get("schedule") or {}).get("seed_at")
        plan["status"] = "Scheduled" if sched and sched > time.time() and plan.get("armed") else "Not Started"
    elif vms and states <= {"Cancelled"}:
        plan["status"] = "Cancelled"
    elif vms and states <= {"Completed", "Cancelled"}:
        plan["status"] = "Completed"
    elif "Failed" in states:
        plan["status"] = "Failed"
    elif vms and states <= {"Paused", "Completed", "Cancelled"}:
        plan["status"] = "Paused"
    else:
        plan["status"] = "In Progress"
    if plan["status"] in ("Not Started", "Scheduled"):
        plan["actions"] = ["Start", "Edit", "Delete"]
    elif plan["status"] in ("Completed", "Cancelled"):
        plan["actions"] = ["Delete"]
    else:
        plan["actions"] = ["Edit", "Delete"]
    return plan


def _plan(pid):
    p = store.get("plan", pid)
    if not p:
        raise HTTPException(404, "Plan not found")
    return p


def _plan_out(p):
    out = {k: v for k, v in finish(p).items() if k in m.Plan.model_fields}
    out["bandwidth"] = bandwidth.effective_limit(current_settings(), (p.get("source") or {}).get("id"), p)
    return m.Plan(**out)


@app.get("/api/v2/plans")
def plans(status: Optional[str] = None, who=Depends(user)):
    ps = [_plan_out(p) for p in store.all("plan")]
    if status and status != "All Plans":
        ps = [p for p in ps if p.status == status]
    ps.sort(key=lambda p: -p.created_at)
    return {"entities": ps, "total": len(ps)}


@app.get("/api/v2/plans/vms")
def plan_vms(status: Optional[str] = None, who=Depends(user)):
    """Dashboard drill-down (/all-plan-vms/{status}): every VM across plans, optionally by status."""
    out = []
    for p in store.all("plan"):
        p = finish(p)
        for v in p["vms"]:
            if not status or v["status"] == status or (status == "In Progress" and v["status"] in
                                                         ("Queued", "Preparing", "Seeding", "Cutover in Progress", "Testing")):
                out.append(dict(v, plan_id=p["id"], plan_name=p["name"]))
    return {"entities": out, "total": len(out)}


def cbt_gate(vs, was_on=False):
    """cbt=auto needs the operator's explicit confirmation of the Stratus warning (D27). Returns True if newly enabled."""
    if vs.get("cbt") != "auto":
        return False
    if not was_on and not vs.get("cbt_confirmed"):
        raise HTTPException(422, "Changed-block tracking needs confirmation (cbt_confirmed: true). " + m.CBT_WARNING)
    return not was_on


def _check_vm_settings(body, old=None, who="", plan_name=""):
    old_vs = (old or {}).get("vm_settings") or {}
    for vid, vs in body.vm_settings.items():
        d = vs.model_dump()
        if cbt_gate(d, (old_vs.get(vid) or {}).get("cbt") == "auto"):
            store.event("warning", f"{who} enabled changed-block tracking (QEMU monitor commands on everRun nodes) "
                        f"for {vid} in plan {plan_name}: " + m.CBT_WARNING, plan=plan_name)
        if d.get("source_mode") == "snapshot_export" and not current_settings().get("feature_snapshot_export"):
            raise HTTPException(422, "Snapshot export is a preview feature that is off. Turn on feature_snapshot_export in Appliance Settings first")
def check_nic_mapping(doc):
    """D29: every NIC of every VM must resolve to a target subnet, else the plan does not start. Returns warnings
    (old plans whose single mapping stands in for all NICs)."""
    src = store.get("provider", doc["source"]["id"]) if doc.get("source") else None
    wl = {w["id"]: w for w in (src or {}).get("workloads", [])}
    warns = []
    for v in doc["vms"]:
        w = wl.get(v["id"])
        if not w or not w.get("nics"):
            continue
        vs = doc.get("vm_settings", {}).get(v["id"]) or {}
        try:
            _, ws = resolve_nic_subnets(w["nics"], doc.get("network_map"), vs.get("nic_subnets"))
        except NicMapError as e:
            raise HTTPException(400, f"{w['name']}: {e}")
        warns += [f"{w['name']}: {x}" for x in ws]
    return warns


def _build(body: m.PlanIn, pid, who, created=None, engines={}):
    src = store.get("provider", body.source_id) if body.source_id else None
    tgt = store.get("provider", body.target_id) if body.target_id else None
    wl = {w["id"]: w for w in (src or {}).get("workloads", [])}
    missing = [i for i in body.vm_ids if i not in wl]
    if missing:
        raise HTTPException(400, "Unknown VM(s): " + ", ".join(missing))
    vms = []
    for i in body.vm_ids:
        w = wl[i]
        vms.append({"id": i, "name": w["name"], "os_type": w["os_type"], "status": "Queued", "seed_percent": 0,
                    "data_transferred_bytes": 0, "total_bytes": w["total_bytes"], "checks": checks(w, body),
                    "actions": [], "engine": engines.get(i) or live.new_engine_name(pid, body.name, w)})
    return {"id": pid, "name": body.name, "created_by": who, "created_at": created or time.time(),
            "source": {"id": src["id"], "name": src["name"]} if src else None,
            "target": {"id": tgt["id"], "name": tgt["name"]} if tgt else None,
            "cluster": body.cluster, "container": body.container, "project": body.project,
            "network_map": [n.model_dump() for n in body.network_map], "test_network": body.test_network,
            "prep": body.prep.model_dump(exclude={"windows_password", "linux_password"}),
            "vm_settings": {k: v.model_dump() for k, v in body.vm_settings.items()},
            "schedule": body.schedule.model_dump(), "status": "Not Started", "started_at": None, "vms": vms}


def checks(w, body: m.PlanIn):
    """Mock prep-check (PASS/WARN/FAIL). In live mode the engine's prep-check replaces these when the VM is
    prepared, or on POST /plans/{id}/precheck."""
    vs = body.vm_settings.get(w["id"], m.VmSettings())
    out = [m.Check(name="Source reachable", status="PASS", detail=w.get("active_node", "")).model_dump()]
    if body.prep.bypass_guest_ops:
        out.append(m.Check(name="Guest preparation", status="WARN",
                           detail="Bypassed: drivers, IP and MAC retention are your responsibility").model_dump())
    elif body.prep.mode == "manual":
        out.append(m.Check(name="Guest preparation", status="WARN",
                           detail="Manual: run the downloaded script in the guest, then refresh").model_dump())
    else:
        out.append(m.Check(name="Guest preparation", status="PASS", detail="Automatic over "
                           + ("WinRM" if w["os_type"] == "windows" else "SSH")).model_dump())
    if w["os_type"] == "windows" and vs.disk_bus == "scsi" and "virtio-blk only" in " ".join(w.get("warnings", [])):
        out.append(m.Check(name="Boot driver", status="FAIL",
                           detail="No bound vioscsi driver: use PCI with SCSI conversion").model_dump())
    else:
        out.append(m.Check(name="Boot driver", status="PASS", detail=vs.disk_bus.upper()).model_dump())
    for wn in w.get("warnings", []):
        out.append(m.Check(name="Source warning", status="WARN", detail=wn).model_dump())
    try:   # D29: one line per NIC; the old single-mapping fallback is a WARN, an unmapped NIC a FAIL
        picks, nw = resolve_nic_subnets(w.get("nics") or [], [n.model_dump() for n in body.network_map], vs.nic_subnets)
        if picks:
            out.append(m.Check(name="Network mapping", status="WARN" if nw else "PASS",
                               detail="; ".join(nw) or ", ".join(f"NIC {i} → {s}" for i, (s, _) in enumerate(picks))).model_dump())
    except NicMapError as e:
        out.append(m.Check(name="Network mapping", status="FAIL", detail=str(e)).model_dump())
    return out


@app.post("/api/v2/plans", response_model=m.Plan)
@locked
def create_plan(body: m.PlanIn, who=Depends(user)):
    if any(p["name"] == body.name for p in store.all("plan")):
        raise HTTPException(409, f"A plan named {body.name} already exists")
    pid = store.new_id()
    _check_vm_settings(body, None, who, body.name)
    doc = _build(body, pid, who)
    if body.start:
        check_nic_mapping(doc)
    _plan_secrets(pid, body)
    store.put("plan", doc)
    store.event("info", f"{who} created plan {body.name}", plan=body.name)
    if body.start:
        _start(doc, who)
    bump()
    return _plan_out(doc)


def _check_guest_password(body, old):
    """The stored guest password goes to the address of the VM. A new address needs the password again."""
    was = old.get("vm_settings") or {}
    moved = [vid for vid, vs in body.vm_settings.items()
             if vs.guest_address and vs.guest_address != (was.get(vid) or {}).get("guest_address")]
    if body.source_id != (old.get("source") or {}).get("id"):
        moved = moved or body.vm_ids        # the addresses come from the source
    for kind in ("windows", "linux"):
        if moved and store.secret(f"plan:{old['id']}:{kind}_password") and not getattr(body.prep, f"{kind}_password"):
            raise HTTPException(400, f"The guest address of {', '.join(moved)} changed. Enter the {kind.capitalize()} "
                                     "password again, so the stored one is not sent to another system")


def _plan_secrets(pid, body):
    store.set_secret(f"plan:{pid}:windows_password", body.prep.windows_password)
    store.set_secret(f"plan:{pid}:linux_password", body.prep.linux_password)


@app.get("/api/v2/plans/{pid}", response_model=m.Plan)
def get_plan(pid: str, who=Depends(user)):
    return _plan_out(_plan(pid))


@app.put("/api/v2/plans/{pid}", response_model=m.Plan)
@locked
def edit_plan(pid: str, body: m.PlanIn, who=Depends(user)):
    old = _plan(pid)
    if any(p["name"] == body.name and p["id"] != pid for p in store.all("plan")):
        raise HTTPException(409, f"A plan named {body.name} already exists")
    if old.get("deleting"):
        raise HTTPException(409, "This plan is being deleted")
    if old.get("started_at"):
        keep = {v["id"]: v for v in old["vms"]}
        if set(body.vm_ids) != set(keep):
            raise HTTPException(409, "VMs cannot be changed after the plan has started")
    _check_vm_settings(body, old, who, body.name)
    _check_guest_password(body, old)
    doc = _build(body, pid, who, created=old["created_at"], engines={v["id"]: v.get("engine") for v in old["vms"]})
    doc["created_by"] = old["created_by"]
    if old.get("started_at"):
        doc["started_at"], doc["vms"] = old["started_at"], old["vms"]
    elif body.start:
        check_nic_mapping(doc)
    _plan_secrets(pid, body)
    store.put("plan", doc)
    store.event("info", f"{who} edited plan {doc['name']}", plan=doc["name"])
    if body.start and not old.get("started_at"):
        _start(doc, who)
    bump()
    return _plan_out(doc)


@app.patch("/api/v2/plans/{pid}/vms/{vid}/settings", response_model=m.Plan)
@locked
def patch_vm_settings(pid: str, vid: str, body: m.VmSettingsPatch, who=Depends(user)):
    """Change one VM setting of an existing plan without resending the whole plan (cbt, final_verify)."""
    doc = _plan(pid)
    v = next((x for x in doc["vms"] if x["id"] == vid), None)
    if not v:
        raise HTTPException(404, "VM not in this plan")
    vs = doc.setdefault("vm_settings", {}).setdefault(vid, m.VmSettings().model_dump())
    changed = []
    if body.cbt == "auto" and cbt_gate({"cbt": "auto", "cbt_confirmed": bool(body.cbt_confirmed)}, vs.get("cbt") == "auto"):
        store.event("warning", f"{who} enabled changed-block tracking (QEMU monitor commands on everRun nodes) for "
                    f"{v['name']}: " + m.CBT_WARNING, plan=doc["name"])
    if body.cbt == "off":
        vs["cbt_confirmed"] = False
    for key, label in (("cbt", "changed-block tracking"), ("final_verify", "final verify")):
        val = getattr(body, key)
        if val is not None:
            vs[key] = val
            if key == "cbt" and val == "auto":
                vs["cbt_confirmed"] = True
            changed.append(f"{label} to {val}")
    if not changed:
        raise HTTPException(422, "Nothing to change: send cbt and/or final_verify")
    store.put("plan", doc)
    store.event("info", f"{who} set {' and '.join(changed)} for {v['name']}", plan=doc["name"])
    bump()
    return _plan_out(doc)


# VM states that may have staging disks on the writer (seeding started)
STAGED = ("Seeding", "Ready to Cutover", "Scheduled for Cutover", "Tested", "Completed", "Failed", "Paused",
          "Rolling Back", "Cancelled")


@app.delete("/api/v2/plans/{pid}")
@locked
def delete_plan(pid: str, cleanup: bool = False, who=Depends(user)):
    """D24: in live mode a plan whose VMs were seeded has staging disks on the writer (or appliance). Deleting it
    then needs cleanup=true, which removes them first (engine `cleanup`, target VMs are kept) and deletes the plan
    when every VM is done; without it the call is refused instead of leaving disks behind."""
    p = finish(_plan(pid))
    busy = [v["name"] for v in p["vms"] if v["status"] in ("Cutover in Progress", "Testing", "Rolling Back")
            or (MODE == "live" and worker.jobs.get((pid, v["id"])))]
    if busy:
        raise HTTPException(409, "Wait for these VMs to finish: " + ", ".join(busy))
    staged = [v for v in p["vms"] if v["status"] in STAGED and not v.get("cleaned")
              # cancelled before its first step: nothing to clean, and no engine plan to do it with
              and (v["status"] != "Cancelled" or live.has_engine_state(p, v))] if MODE == "live" else []
    if staged and not cleanup:
        raise HTTPException(409, {"message": "These VMs have staging disks on the writer: "
                                  + ", ".join(v["name"] for v in staged) + ". Delete with cleanup to remove them "
                                  "(target VMs are kept; rollback is no longer possible afterwards).",
                                  "staging": [v["name"] for v in staged]})
    if staged:
        names = {v["id"] for v in staged}
        with lock:
            doc = _plan(pid)
            doc["deleting"] = True
            for v in doc["vms"]:
                if v["id"] in names:
                    v["cleanup_pending"] = True
            store.put("plan", doc)
        store.event("warning", f"{who} is deleting plan {p['name']}: removing staging disks first", plan=p["name"])
        for v in staged:
            worker.launch(doc, v, ["cleanup-staging"], _staging_cleaned)
        bump()
        return {"cleanup_started": [v["name"] for v in staged]}
    store.delete("plan", pid)
    store.event("info", f"{who} deleted plan {p['name']} (target VMs are kept)", plan=p["name"])
    bump()
    return {}


def _staging_cleaned(p, v, r):
    """Job callback (runs inside the worker's plan update): mark the VM clean; the worker deletes the plan."""
    v.update(cleanup_pending=None, cleaned=True)


def _start(doc, who):
    sched = doc["schedule"].get("seed_at")
    if sched and sched > time.time():
        doc["armed"] = True
        store.event("info", f"{who} scheduled plan {doc['name']}", plan=doc["name"])
    else:
        doc["started_at"] = time.time()
        doc["started_by"] = who
        for v in doc["vms"]:
            v["status"] = "Preparing"
        store.event("info", f"{who} started plan {doc['name']}", plan=doc["name"])
    store.put("plan", doc)


@app.post("/api/v2/plans/{pid}/start", response_model=m.Plan)
@locked
def start_plan(pid: str, who=Depends(user)):
    doc = _plan(pid)
    if doc.get("started_at"):
        raise HTTPException(409, "Plan already started")
    check_nic_mapping(doc)
    doc["schedule"]["seed_at"] = None
    _start(doc, who)
    bump()
    return _plan_out(doc)


@app.post("/api/v2/plans/{pid}/action", response_model=m.Plan)
def plan_action(pid: str, body: m.ActionIn, who=Depends(user)):
    with lock:
        doc = finish(_plan(pid))
        targets = [v for v in doc["vms"] if (not body.vm_ids or v["id"] in body.vm_ids)
                   and body.action in v["actions"]]
        if not targets:
            raise HTTPException(409, f"'{body.action}' does not apply to the selected VMs")
        if body.action == "test" and not any(n.get("test_subnet") for n in doc.get("network_map") or []):
            # D30b: never fall back to the production subnet; the copy would share the running source's IP and MAC
            raise HTTPException(409, "This plan has no test network, so the test is refused: a test copy on the "
                                "production network would clash with the running source VM. Add a test network to the "
                                "plan (Edit plan, Network mapping, Test network) and try again.")
        if body.action == "cutover" and not body.force:
            failing = [f"{v['name']}: {c['name']}" for v in targets for c in v["checks"] if c["status"] == "FAIL"]
            if failing:
                raise HTTPException(409, {"message": "Prep-check failed. Fix it, or cut over with force.",
                                          "failing": failing})
        nxt = {"pause": "Paused", "cancel": "Cancelled", "cutover": "Cutover in Progress", "test": "Testing",
               "retry": "Preparing", "rollback": "Rolling Back"}
        for v in targets:
            a = body.action
            if MODE == "live" and a in ("pause", "cancel"):
                worker.stop(doc["id"], v["id"])
            if a == "retry":
                v["status"] = v.pop("fail_from", None) or "Preparing"
                v["error"] = None
            elif a == "resume":
                v["status"] = v.pop("resume_to", "Seeding")
            elif a == "pause":
                v["resume_to"] = v["status"]
                v.update(status="Paused", phase=None, stage=None)
            elif a == "resync":
                # D18: the worker resyncs a seeded VM whose last sync is older than the plan interval, so marking it
                # as never synced makes the next tick (2 s) start one; a resync already running absorbs the request
                v["last_sync_at"] = 0
            elif a == "unschedule":
                v["status"] = v.get("sched_from") or "Ready to Cutover"
                _clear_schedule(v)
            elif a == "discard":
                if MODE == "live":   # D8d: delete the test VM in the background
                    worker.launch(doc, v, ["discard-test"], lambda p_, vm_, r: None)
                v["test_vm_id"] = None
                v["status"] = "Ready to Cutover"
            else:
                v.update(status=nxt[a], error=None, phase=None, stage=None)
                v["phase_t"] = time.time()
            if a in ("cutover", "cancel"):
                _clear_schedule(v)   # a manual cutover (or a cancel) replaces any schedule
            if a == "cutover":
                v["force"] = body.force or None
            store.event("warning" if a in ("cancel", "rollback") else "info",
                        f"{who}: {a} {v['name']}" + (" (forced past prep-check FAIL)" if body.force else ""),
                        plan=doc["name"], vm=v["name"])
        store.put("plan", doc)
        bump()
        return _plan_out(doc)


def _clear_schedule(v):
    for k in ("cutover_at", "cutover_postponed_from", "sched_resync", "sched_force", "sched_from"):
        v.pop(k, None)


@app.put("/api/v2/plans/{pid}/cutover-settings", response_model=m.Plan)
def cutover_settings(pid: str, body: m.CutoverSettingsIn, who=Depends(user)):
    """D8b, Edit Cutover Settings: save per-VM cutover settings and, with cutover_at, schedule the cutover.
    Only VMs that can be cut over (Ready to Cutover, Tested, Scheduled for Cutover) are scheduled; the settings are
    saved for every selected VM."""
    now = time.time()
    with lock:
        doc = finish(_plan(pid))
        if not doc.get("started_at"):
            raise HTTPException(409, "Start the plan first: cutover is scheduled for VMs that finished seeding")
        sel = [v for v in doc["vms"] if not body.vm_ids or v["id"] in body.vm_ids]
        if body.vm_ids and len(sel) != len(set(body.vm_ids)):
            raise HTTPException(404, "VM not in this plan")
        want = body.schedule and body.cutover_at is not None
        targets = [v for v in sel if v["status"] in cutover_sched.SCHEDULABLE]
        if want:
            if body.cutover_at < now - 60:
                raise HTTPException(422, "Pick a cutover time in the future")
            if not targets:
                raise HTTPException(409, "No selected VM is ready for cutover (Ready to Cutover or Tested)")
            failing = [f"{v['name']}: {c['name']}" for v in targets for c in v["checks"] if c["status"] == "FAIL"]
            if failing and not body.force:
                raise HTTPException(409, {"message": "Prep-check failed. Fix it, or schedule with force.",
                                          "failing": failing})
        if body.edit_window:
            doc["schedule"]["cutover_window"] = body.cutover_window.model_dump() if body.cutover_window else None
        tz = doc["schedule"].get("timezone")
        for v in sel:
            vs = doc.setdefault("vm_settings", {}).setdefault(v["id"], m.VmSettings().model_dump())
            for key in ("final_verify", "rollback_source", "post_cutover_cleanup"):
                if getattr(body, key) is not None:
                    vs[key] = getattr(body, key)
            if want and v in targets:
                if v["status"] != "Scheduled for Cutover":
                    v["sched_from"] = v["status"]
                v.update(status="Scheduled for Cutover", cutover_at=body.cutover_at, error=None,
                         sched_force=body.force or None, sched_resync=None, cutover_postponed_from=None)
                store.event("info", f"{who} scheduled the cutover of {v['name']} for "
                            f"{cutover_sched.fmt_local(body.cutover_at, tz)}", plan=doc["name"], vm=v["name"])
        if not want:
            store.event("info", f"{who} changed cutover settings for {', '.join(v['name'] for v in sel) or 'the plan'}",
                        plan=doc["name"])
        store.put("plan", finish(doc))
        bump()
        return _plan_out(doc)


@app.post("/api/v2/plans/{pid}/precheck", response_model=m.Plan)
@locked
def precheck(pid: str, who=Depends(user)):
    doc = _plan(pid)
    if MODE == "live":
        worker.precheck(doc)
    store.event("info", "Prep-check requested", plan=doc["name"])
    bump()
    return _plan_out(doc)


def _prep_file(os_type: str):
    name = "prep-windows.ps1" if os_type == "windows" else "prep-linux.sh"
    return FileResponse(os.path.join(ROOT, "prep", name), filename=name, media_type="application/octet-stream")


@app.get("/api/v2/plans/{pid}/prep-script")
def prep_script(pid: str, os_type: str = "linux", who=Depends(user)):
    _plan(pid)
    return _prep_file(os_type)


@app.get("/api/v2/prep-script")
def prep_script_any(os_type: str = "linux", who=Depends(user)):
    """Same scripts without a plan, for the wizard before the plan is saved."""
    return _prep_file(os_type)


@app.get("/api/v2/plans/{pid}/events")
def plan_events(pid: str, who=Depends(user)):
    ev = store.plan_events(_plan(pid), 2000)
    return {"entities": ev, "total": len(ev)}


@app.get("/api/v2/plans/{pid}/report")
def plan_report(pid: str, format: str = "html", vm: Optional[str] = None, who=Depends(user)):
    """Migration report: format=html (printable), pdf (the same page with a Print / Save as PDF note; the appliance
    has no PDF renderer) or csv (one row per VM). vm= limits it to one VM."""
    if format not in ("html", "pdf", "csv"):
        raise HTTPException(422, "format must be html, pdf or csv")
    doc = _plan_out(_plan(pid)).model_dump()
    if vm and not any(v["id"] == vm for v in doc["vms"]):
        raise HTTPException(404, "VM not in this plan")
    raw = _plan(pid)
    doc["started_by"] = raw.get("started_by")
    past = {v["id"]: v.get("past_cutovers") for v in raw["vms"]}
    for v in doc["vms"]:
        v["past_cutovers"] = past.get(v["id"]) or []
    known = [store.secret(o) for (o,) in store.db.execute("SELECT owner FROM secrets")]
    rep = reportlib.redacted(reportlib.build(doc, store.plan_events(raw), [_provider_out(p).model_dump() for p in store.all("provider")],
                                             current_settings(), __version__, vm_id=vm), known)
    import re as _re
    safe = lambda x: _re.sub(r"[^\w.-]", "_", x)  # noqa: E731
    stem = safe(doc["name"]) + ("-" + safe(vm) if vm else "") + "-report"
    if format == "csv":
        return Response(reportlib.render_csv(rep), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.csv"'})
    return Response(reportlib.render_html(rep, pdf_note=format == "pdf"), media_type="text/html; charset=utf-8",
                    headers={"Content-Disposition": f'inline; filename="{stem}.html"', "Cache-Control": "no-store"})


@app.get("/api/v2/plans/{pid}/vms/{vid}/log", response_class=PlainTextResponse)
def vm_log(pid: str, vid: str, lines: int = 400, who=Depends(user)):
    """Engine log of one VM (live mode): every step's output, UTC timestamps."""
    _plan(pid)
    import re as _re
    f = os.path.join(os.path.expanduser("~/.local/share/ev2ahv/ui"), pid, _re.sub(r"[^\w.-]", "_", vid) + ".log")
    if not os.path.exists(f):
        return "No engine log yet." if MODE == "live" else "Mock mode: no engine log."
    with open(f, errors="replace") as fh:
        return "".join(fh.readlines()[-lines:])


# ---------------------------------------------------------------- events, settings, support

@app.get("/api/v2/events")
def events(limit: int = 500, who=Depends(user)):
    ev = store.events(limit)
    return {"entities": ev, "total": len(ev)}


DEFAULT_SETTINGS = {"id": "settings", "resync_minutes": 60, "bandwidth_policies": [], "timezone": "Asia/Jakarta",
                    # name guard: "" (no guard) on a fresh appliance. A lab sets EV2AHV_DEFAULT_NAME_PREFIX=ev2ahv-; an
                    # appliance already in use keeps the guard it had (migrate_name_guard). live.name_allowed reads it
                    "source_name_prefix": os.environ.get("EV2AHV_DEFAULT_NAME_PREFIX", ""),
                    "feature_snapshot_export": False,   # D27 preview source mode, off by default
                    "writer": {"local": True} if os.environ.get("EV2AHV_APPLIANCE") == "1" else
                    {"vm": "ev2ahv-writer", "host": "10.12.136.211", "user": "nutanix"}}


LEGACY_NAME_PREFIX = "ev2ahv-"   # what every appliance enforced before D30, stored or not


def migrate_name_guard(st):
    """D30a upgrade: an appliance in use that never stored a prefix was running with the old built-in `ev2ahv-`. Store it, so
    the new empty default only reaches appliances with nothing configured yet. Returns True when it stored something."""
    doc = st.get("settings", "settings")
    if doc is not None and "source_name_prefix" in doc:
        return False
    if doc is None and not (st.all("provider") or st.all("plan")):
        return False   # fresh appliance: the new default applies
    st.put("settings", {**DEFAULT_SETTINGS, **(doc or {}), "source_name_prefix": LEGACY_NAME_PREFIX})
    st.event("info", f"VM name guard kept at {LEGACY_NAME_PREFIX!r}* on upgrade (new appliances start with no guard). "
             "Change it in Appliance Settings")
    return True


def current_settings():
    """Stored settings over the defaults, so a key added later (source_name_prefix) has its default on old databases."""
    return {**DEFAULT_SETTINGS, **(store.get("settings", "settings") or {})}


@app.get("/api/v2/settings")
def get_settings(who=Depends(user)):
    d = current_settings()
    if "notifications" in d:   # the SMTP password and webhook URL never leave the secret store
        d = {**d, "notifications": notify.public(store, d["notifications"])}
    return d


@app.put("/api/v2/settings")
@locked
def put_settings(body: dict, who=Depends(user)):
    doc = dict(current_settings())
    if "feature_snapshot_export" in body:
        new = bool(body["feature_snapshot_export"])
        if new != bool(doc.get("feature_snapshot_export")):
            store.event("warning", f"{who} turned the snapshot-export source mode (preview) " + ("on" if new else "off"))
        doc["feature_snapshot_export"] = new
    for k in ("resync_minutes", "timezone", "writer"):
        if k in body:
            doc[k] = body[k]
    if "bandwidth_policies" in body:
        try:
            doc["bandwidth_policies"] = bandwidth.validate_policies(body["bandwidth_policies"])
        except ValueError as e:
            raise HTTPException(422, str(e))
    if "ldap" in body:   # D13; the bind password is write-only and goes to the secret store
        cfg = dict(body["ldap"] or {})
        pw = cfg.pop("bind_password", None)
        try:
            doc["ldap"] = ldap_settings_ok(cfg)
        except UserError as e:
            raise HTTPException(422, str(e))
        if not pw and ldap_target(doc["ldap"]) != ldap_target(current_settings().get("ldap")) \
                and store.secret("ldap:bind_password"):
            raise HTTPException(422, "The LDAP server or its encryption changed. Enter the bind password again")
        if pw:
            store.set_secret("ldap:bind_password", str(pw))
        store.event("warning", f"{who} changed the LDAP sign-in settings (enabled: {doc['ldap'].get('enabled')})")
    if "notifications" in body:
        try:
            doc["notifications"] = notify.save(store, doc.get("notifications"), body["notifications"])
        except notify.NotifyError as e:
            raise HTTPException(422, str(e))
        store.event("info", f"{who} changed the notification settings (enabled: {doc['notifications']['enabled']})")
    if "source_name_prefix" in body:
        new = body["source_name_prefix"]
        if not isinstance(new, str) or len(new) > 64:
            raise HTTPException(422, "source_name_prefix must be a string of at most 64 characters")
        new = new.strip()
        if new != doc.get("source_name_prefix"):
            store.event("warning", f"{who} changed the VM name guard from {doc.get('source_name_prefix')!r}* to "
                        + (f"{new!r}*" if new else "any VM"))
        doc["source_name_prefix"] = new
    store.put("settings", doc)
    store.event("info", f"{who} changed settings")
    bump()
    return get_settings(who)


@app.post("/api/v2/notifications/test")
def notifications_test(who=Depends(admin)):
    """Send one test message to every configured channel now (one attempt, no retry) and say what happened."""
    cfg = current_settings().get("notifications") or {}
    if not (cfg.get("smtp") or {}).get("host") and not store.secret(notify.SECRET_URL):
        raise HTTPException(422, "Configure SMTP or a webhook URL first, and save")
    res = notify.deliver(store, "ready", "test-plan", "test-vm", "This is a test message from ev2ahv")
    bad = [f"{c}: {e}" for c, e in res if e]
    store.event("warning" if bad else "info", f"{who} sent a test notification" + (f" (failed: {'; '.join(bad)})" if bad else ""))
    if bad:
        raise HTTPException(502, "Test failed. " + "; ".join(bad))
    return {"sent": [c for c, _ in res]}


@app.get("/api/v2/supportbundle")
def supportbundle(who=Depends(admin)):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        known = [store.secret(o) for (o,) in store.db.execute("SELECT owner FROM secrets").fetchall()]
        for name, doc in (("events", store.events(5000)), ("plans", [_plan_out(p).model_dump() for p in store.all("plan")]),
                          ("environments", [_provider_out(p).model_dump() for p in store.all("provider")])):
            z.writestr(name + ".json", json.dumps(_appliance.redact_doc(doc, known), indent=1))
        z.writestr("appinfo.json", json.dumps({"version": __version__, "mode": MODE, "time": time.time()}))
        import glob as _glob
        logs = _glob.glob(os.path.join(os.path.expanduser("~/.local/share/ev2ahv/ui"), "*", "*.log"))
        logs += _glob.glob("/var/log/ev2ahv/*.log")
        for f in logs[-200:]:
            with open(f, errors="replace") as fh:
                z.writestr("logs/" + f.replace("/", "_").lstrip("_"), _appliance.redact(fh.read()[-2_000_000:], known))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="ev2ahv-support-{stamp}.zip"'})


@app.get("/api/v2/logs", response_class=PlainTextResponse)
def logs(lines: int = 300, who=Depends(user)):
    ev = reversed(store.events(lines))
    return "\n".join(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(e['time']))} {e['severity'].upper():7} "
                     f"{e['plan'] or '-'} {e['vm'] or '-'} {e['message']}" for e in ev)


@app.get("/api/v2/stream")
async def stream(request: Request, who=Depends(user)):
    """Server-sent events: one 'change' message whenever any plan, environment or event changes."""
    async def gen():
        seen = -1
        while not await request.is_disconnected():
            if change["version"] != seen:
                seen = change["version"]
                yield f"event: change\ndata: {seen}\n\n"
            else:
                yield ": ping\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


from . import appliance as _appliance  # noqa: E402
app.include_router(_appliance.router(store, user, bump))


# ---------------------------------------------------------------- static UI

@app.exception_handler(HTTPException)
async def http_error(request, exc):
    d = exc.detail
    return JSONResponse(d if isinstance(d, dict) else {"message": d}, status_code=exc.status_code)


if os.path.isdir(os.path.join(DIST, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST, "assets")), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404, "Not found")
    f = os.path.join(DIST, path)
    if path and os.path.isfile(f) and os.path.realpath(f).startswith(os.path.realpath(DIST) + os.sep):
        return FileResponse(f)
    index = os.path.join(DIST, "index.html")
    if os.path.exists(index):
        return FileResponse(index)
    return PlainTextResponse("ev2ahv API is running. The UI is not built yet (cd web && npm run build).")


worker = None
if MODE == "live":
    worker = live.Live(store, lock, finish, bump)


HEALTH_USER = "ev2ahv-health"


def _health_session():
    """ev2ahv-upgrade must read the stored data (plans, environments) through the real API to know that a new
    version can use it. It has no password, so at start the app creates a read-only session and writes its token to
    a file only the app user and root can read (mode 0600, in the app's runtime directory)."""
    path = os.environ.get("EV2AHV_HEALTH_COOKIE") or ("/run/ev2ahv/health.cookie" if APPLIANCE else "")
    if not path:
        return
    tok = secrets.token_urlsafe(32)
    try:
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(tok)
        os.replace(path + ".tmp", path)
    except OSError as e:
        print(f"ev2ahv: health session not written: {e}", file=sys.stderr)
        return
    sessions[tok] = {"user": HEALTH_USER, "role": "viewer", "exp": time.time() + 10 * 365 * 86400,
                     "must_change": False}


@app.on_event("startup")
def _startup():
    _health_session()
    if MODE == "live":
        migrate_name_guard(store)
        live.migrate_engine_names(store)
        live.remove_secret_files()
    if MODE == "mock":
        from . import mock
        mock.seed(store)
        threading.Thread(target=mock.simulate, args=(store, lock, finish, bump), daemon=True).start()
    else:
        threading.Thread(target=worker.loop, daemon=True).start()
