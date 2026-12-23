"""HTTP tests of the real app through FastAPI's test client. Run by test_http.py in a process of its own, because api.py
reads its mode and paths at import."""
import io, json, os, pathlib, sys, tempfile, threading, time, unittest, zipfile
from unittest import mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "server")]
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from ev2ahv import guest as live_guest, workflow  # noqa: E402
from ev2ahv.state import State  # noqa: E402
from ev2ahv_server import api, appliance, live  # noqa: E402
from ev2ahv_server.users import VIEWER_WRITES  # noqa: E402

PUBLIC = {("POST", "/api/v2/token"), ("POST", "/api/v2/logout"), ("GET", "/api/v2/appinfo")}


def client():
    """No `with`: the startup hooks (worker thread) stay off. https, because the session cookie is Secure."""
    return TestClient(api.app, base_url="https://testserver", raise_server_exceptions=False)


def api_routes():
    for r in api.app.routes:
        if isinstance(r, APIRoute) and r.path.startswith("/api/"):
            for method in sorted(r.methods):
                yield method, r.path, r.path.replace("{pid}", "x").replace("{vid}", "x").replace("{name}", "x")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        api._ensure_users()
        for name, role in (("boss", "admin"), ("eyes", "viewer")):
            if not api.users.get(name):
                api.users.create(name, "first-Pass-1", role)
                api.users.update(name, password="second-Pass-2", actor=name)

    def login(self, name, password="second-Pass-2"):
        c = client()
        r = c.post("/api/v2/token", json={"username": name, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return c


class LoginTest(Base):
    def test_wrong_password_and_unknown_user(self):
        for u in ("boss", "nobody"):
            self.assertEqual(client().post("/api/v2/token", json={"username": u, "password": "no"}).status_code, 401)

    def test_default_password_must_be_changed_before_anything_else(self):
        c = self.login("nutanix", "nutanix/4u")
        r = c.get("/api/v2/plans")
        self.assertEqual((r.status_code, r.json()["must_change"]), (403, True))
        same = c.post("/api/v2/password", json={"current": "nutanix/4u", "new": "nutanix/4u"})
        self.assertEqual(same.status_code, 400)
        ok = c.post("/api/v2/password", json={"current": "nutanix/4u", "new": "a-Better-one-9"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(c.get("/api/v2/plans").status_code, 200)

    def test_cookie_flags_and_logout(self):
        c = client()
        r = c.post("/api/v2/token", json={"username": "boss", "password": "second-Pass-2"})
        cookie = r.headers["set-cookie"].lower()
        for flag in ("httponly", "secure", "samesite=strict"):
            self.assertIn(flag, cookie)
        tok = c.cookies[api.COOKIE]
        c.post("/api/v2/logout")
        old = client()
        old.cookies.set(api.COOKIE, tok)
        self.assertEqual(old.get("/api/v2/plans").status_code, 401)


class RoleTest(Base):
    """Every route, so a new one cannot be added without a login or role check."""
    def test_every_api_route_needs_a_login(self):
        c = client()
        for method, path, url in api_routes():
            if (method, path) not in PUBLIC:
                code = c.request(method, url, json={}).status_code
                # FastAPI may refuse an empty body (422) before it looks at the login; both keep the caller out
                self.assertIn(code, (401,) if method == "GET" else (401, 422), (method, path))

    def test_viewer_cannot_write_anywhere(self):
        c = self.login("eyes")
        for method, path, url in api_routes():
            if method != "GET" and path not in VIEWER_WRITES and (method, path) not in PUBLIC:
                self.assertEqual(c.request(method, url, json={}).status_code, 403, (method, path))
        for url in ("/api/v2/supportbundle", "/api/v2/users"):
            self.assertEqual(c.get(url).status_code, 403, url)
        self.assertEqual(c.get("/api/v2/plans").status_code, 200)


class UploadTest(Base):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, sub in (("SPOOL", "upgrade"), ("UPGRADE_KEYS", "keys"), ("UPGRADE_STATUS", "root-status.json")):
            self.addCleanup(setattr, appliance, name, getattr(appliance, name))
            setattr(appliance, name, os.path.join(self.tmp.name, sub))
        os.makedirs(appliance.UPGRADE_KEYS)
        self.key = os.path.join(appliance.UPGRADE_KEYS, "owner.pub")
        open(self.key, "w").close()

    def test_no_upload_without_a_signing_key(self):
        os.makedirs(appliance.SPOOL)
        os.remove(self.key)
        c = self.login("boss")
        r = c.put("/api/v2/upgrade", content=b"x" * 4096)
        self.assertEqual(r.status_code, 409)
        self.assertIn("signing key", r.text)
        self.assertEqual(os.listdir(appliance.SPOOL), [])
        self.assertFalse(c.get("/api/v2/upgrade").json()["enabled"])

    def test_the_page_cannot_ask_for_a_downgrade(self):
        os.makedirs(appliance.SPOOL)
        self.assertEqual(self.login("boss").put("/api/v2/upgrade?force=true", content=b"x" * 4096).status_code, 200)
        with open(os.path.join(appliance.SPOOL, "request.json")) as fh:
            self.assertNotIn("force", json.load(fh))

    def test_status_written_by_root_wins_over_the_spool(self):
        os.makedirs(appliance.SPOOL)
        c = self.login("boss")
        for f, st in ((os.path.join(appliance.SPOOL, "status.json"), "failed"), (appliance.UPGRADE_STATUS, "done")):
            with open(f, "w") as fh:
                json.dump({"state": st}, fh)
            self.assertEqual(c.get("/api/v2/upgrade").json()["status"]["state"], st)

    def test_upload_reaches_the_spool_only_for_an_admin(self):
        body = b"x" * 4096
        self.assertEqual(self.login("boss").put("/api/v2/upgrade", content=body).status_code, 409)   # no spool
        os.makedirs(appliance.SPOOL)
        self.assertEqual(client().put("/api/v2/upgrade", content=body).status_code, 401)
        self.assertEqual(self.login("eyes").put("/api/v2/upgrade", content=body).status_code, 403)
        self.assertEqual(os.listdir(appliance.SPOOL), [])
        c = self.login("boss")
        self.assertEqual(c.put("/api/v2/upgrade", content=b"tiny").status_code, 400)
        self.assertEqual(c.put("/api/v2/upgrade", content=body).status_code, 200)
        self.assertEqual(sorted(os.listdir(appliance.SPOOL)), ["bundle.tar.gz", "request.json"])
        self.assertEqual(c.put("/api/v2/upgrade", content=body).status_code, 409)   # one at a time


class PlanBase(Base):
    """Two everRun VMs and an AHV environment; everRun discovery is a fake, everything else is real."""
    def setUp(self):
        self.c = self.login("boss")
        for kind in ("plan", "provider"):
            for d in api.store.all(kind):
                api.store.delete(kind, d["id"])
        wl = [{"id": n, "name": n, "os_type": "linux", "total_bytes": 1, "nics": [], "warnings": []}
              for n in ("db", "prod-db")]
        api.store.put("provider", {"id": "s", "name": "src", "type": "everrun", "role": "source", "address": "192.0.2.1", "username": "u",
                                   "node_addresses": ["192.0.2.2"], "workloads": wl})
        self.addCleanup(setattr, live.everrun, "discover", live.everrun.discover)
        live.everrun.discover = lambda name, *a, **k: {
            "name": name, "active_host": "192.0.2.2", "vcpus": 1, "memory_mib": 1024, "firmware": "bios", "nics": [],
            "disks": [{"dev": "vda", "path": "/mnt/x/a.img", "guest_bytes": 1 << 20}]}

    def create(self, name, *vms, code=200, **kw):
        r = self.c.post("/api/v2/plans", json=dict(name=name, source_id="s", vm_ids=vms or ["db"], **kw))
        self.assertEqual(r.status_code, code, r.text)
        return r.json().get("id")

    def edit(self, pid, name, *vms, **kw):
        return self.c.put(f"/api/v2/plans/{pid}", json=dict(name=name, source_id="s", vm_ids=vms or ["db"], **kw))

    def set(self, pid, vid="db", **kw):
        p = api.store.get("plan", pid)
        p["started_at"] = 1.0
        next(v for v in p["vms"] if v["id"] == vid).update(kw)
        api.store.put("plan", api.finish(p))

    def folder(self, pid, vid="db"):
        """Where the engine keeps this VM's seeded data, asked the way the worker does."""
        p = api.store.get("plan", pid)
        v = next(v for v in p["vms"] if v["id"] == vid)
        path = api.worker.ensure_plan(p, v, "resync")
        return workflow.plan_dir(live.planlib.load(path)["name"])


class PlanNameTest(PlanBase):
    def test_renaming_a_seeded_plan_keeps_its_data(self):
        pid = self.create("wave1")
        self.set(pid, status="Ready to Cutover")
        before = self.folder(pid)
        self.assertEqual(self.edit(pid, "wave-1").status_code, 200)
        self.assertEqual(self.folder(pid), before)

    def test_renaming_before_the_start_keeps_it_too(self):
        pid = self.create("wave1")
        before = self.folder(pid)            # a prep-check already ran
        self.edit(pid, "wave-1", "db", "prod-db")
        self.assertEqual(self.folder(pid), before)

    def test_names_that_read_the_same_do_not_share_data(self):
        self.assertNotEqual(self.folder(self.create("app", "prod-db"), "prod-db"), self.folder(self.create("app-prod", "db")))

    def test_a_long_name_with_spaces_works(self):
        pid = self.create("Wave 1, finance and all the other departments of the head office")
        self.assertLess(len(os.path.basename(self.folder(pid))), 70)

    def test_two_plans_cannot_get_one_name_by_editing(self):
        a, _ = self.create("a"), self.create("b")
        self.assertEqual(self.edit(a, "b").status_code, 409)
        self.assertEqual(self.edit(a, "a").status_code, 200)

    def test_plans_from_before_keep_the_name_they_seeded_under(self):
        pid, new = self.create("wave1"), self.create("wave2")
        for i in (pid, new):
            p = api.store.get("plan", i)
            del p["vms"][0]["engine"]
            api.store.put("plan", p)
        p = api.store.get("plan", pid)
        path = live.plan_path(p, p["vms"][0])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("name: ui-wave1-db\n")
        live.migrate_engine_names(api.store)
        self.assertEqual(os.path.basename(self.folder(pid)), "ui-wave1-db")
        self.assertTrue(api.store.get("plan", new)["vms"][0]["engine"].startswith("ui-wave2-db-"))
        self.edit(pid, "renamed")
        self.assertEqual(os.path.basename(self.folder(pid)), "ui-wave1-db")


class CancelledTest(PlanBase):
    def test_a_cancelled_vm_that_was_seeded_still_has_staging_disks(self):
        pid = self.create("wave1")
        self.set(pid, status="Cancelled")
        State(os.path.join(self.folder(pid), "state.db")).close()
        r = self.c.delete(f"/api/v2/plans/{pid}")
        self.assertEqual(r.status_code, 409)
        self.assertIn("staging disks", r.text)
        self.assertIsNotNone(api.store.get("plan", pid))

    def test_a_plan_whose_cleanup_failed_can_be_deleted_again(self):
        pid = self.create("wave1", "db", "prod-db")
        for vid in ("db", "prod-db"):
            self.set(pid, vid, status="Ready to Cutover", last_sync_at=time.time())
            State(os.path.join(self.folder(pid, vid), "state.db")).close()
        started = []
        with mock.patch.object(api.worker, "launch", lambda p, v, steps, done, **k: started.append((v["id"], steps[0]))):
            self.assertEqual(self.c.delete(f"/api/v2/plans/{pid}?cleanup=true").status_code, 200)
            self.set(pid, "db", cleanup_pending=None, cleaned=True)                                      # this one worked
            self.set(pid, "prod-db", status="Failed", fail_from="Ready to Cutover", error="cleanup-staging: Prism is away")
            api.worker.tick()
            p = api.store.get("plan", pid)
            self.assertEqual([v["status"] for v in p["vms"]], ["Cancelled"] * 2)        # and nothing syncs to half a set
            self.assertFalse(p.get("deleting"))
            api.worker.tick()
            started.clear()
            self.assertEqual(self.c.delete(f"/api/v2/plans/{pid}?cleanup=true").status_code, 200)
            self.assertEqual(started, [("prod-db", "cleanup-staging")])
            self.set(pid, "prod-db", cleanup_pending=None, cleaned=True)
            api.worker.tick()
        self.assertIsNone(api.store.get("plan", pid))

    def test_the_same_for_a_plan_file_that_has_its_own_name(self):
        pid = self.create("wave1")
        self.set(pid, status="Cancelled")
        p = api.store.get("plan", pid)
        path = live.plan_path(p, p["vms"][0])
        self.folder(pid)
        doc = live.planlib.load(path)
        live.planlib.dump(dict(doc, name="from-file"), path)
        State(os.path.join(workflow.plan_dir("from-file"), "state.db")).close()
        self.assertEqual(self.c.delete(f"/api/v2/plans/{pid}").status_code, 409)

    def test_a_vm_cancelled_before_its_first_step_does_not_block(self):
        pid = self.create("wave1")
        self.set(pid, status="Cancelled")
        self.assertEqual(self.c.delete(f"/api/v2/plans/{pid}").status_code, 200)


class LostUpdateTest(PlanBase):
    """Each test makes a second change arrive exactly between another one's read and write. Both must survive."""
    def meanwhile(self, target, name, fn):
        """The next call of target.name first lets fn run in another thread, for as long as fn is not made to wait."""
        real, todo = getattr(target, name), [threading.Thread(target=fn)]
        self.addCleanup(lambda t=todo[0]: t.join(10))
        self.other = todo[0]

        def hook(*a, **kw):
            if todo:
                t = todo.pop()
                t.start()
                t.join(0.5)
            return real(*a, **kw)
        p = mock.patch.object(target, name, hook)
        p.start()
        self.addCleanup(p.stop)

    def vm(self, pid, vid="db"):
        return next(v for v in api.store.get("plan", pid)["vms"] if v["id"] == vid)

    def test_a_vm_that_finishes_seeding_while_its_plan_is_edited(self):
        pid = self.create("wave1")
        self.set(pid, status="Seeding")
        self.meanwhile(api, "_build", lambda: api.worker._update(pid, "db", lambda p, v: v.update(status="Ready to Cutover")))
        self.assertEqual(self.edit(pid, "renamed").status_code, 200)
        self.other.join(10)
        self.assertEqual((api.store.get("plan", pid)["name"], self.vm(pid)["status"]), ("renamed", "Ready to Cutover"))

    def test_two_settings_at_once(self):
        put = lambda **kw: self.assertEqual(self.c.put("/api/v2/settings", json=kw).status_code, 200)
        put(resync_minutes=60, timezone="UTC")
        self.meanwhile(api.bandwidth, "validate_policies", lambda: put(timezone="Asia/Jakarta"))
        put(resync_minutes=30, bandwidth_policies=[])
        self.other.join(10)
        s = self.c.get("/api/v2/settings").json()
        self.assertEqual((s["resync_minutes"], s["timezone"]), (30, "Asia/Jakarta"))

    def test_an_environment_edited_during_its_refresh(self):
        body = dict(name="renamed", type="everrun", address="192.0.2.9", username="u", node_addresses=["192.0.2.2"])
        with mock.patch.object(live, "refresh", lambda *a: self.assertEqual(
                self.c.put("/api/v2/providers/s", json=body).status_code, 200)):
            self.assertEqual(self.c.post("/api/v2/providers/s/refresh").status_code, 409)
        self.assertEqual(api.store.get("provider", "s")["address"], "192.0.2.9")

    def test_a_stored_password_never_follows_a_new_address(self):
        key = lambda k: api.store.secret("provider:s:" + k)
        api.store.set_secret("provider:s:password", "old-pw")
        self.addCleanup(api.store.drop_secret, "provider:s:password")
        self.addCleanup(api.store.drop_secret, "provider:s:api_key")
        body = dict(name="src", type="everrun", address="192.0.2.1", username="u", node_addresses=["192.0.2.2"])
        put = lambda **kw: self.c.put("/api/v2/providers/s", json=dict(body, **kw)).status_code
        with mock.patch.object(live, "probe", lambda b: {"version": "1"}):
            self.assertEqual(put(name="renamed"), 200)
            self.assertEqual(put(address="192.0.2.66"), 400)
            self.assertEqual(put(node_addresses=["192.0.2.2", "192.0.2.66"]), 400)
            self.assertEqual((api.store.get("provider", "s")["address"], key("password")), ("192.0.2.1", "old-pw"))
            self.assertEqual(put(address="192.0.2.66", password="new-pw"), 200)
            self.assertEqual(key("password"), "new-pw")
            self.assertEqual(put(api_key="k"), 200)
            self.assertEqual((key("api_key"), key("password")), ("k", None))
            self.assertEqual(put(password="pw"), 200)           # a key left behind would still be the one in use
            self.assertEqual((key("api_key"), key("password")), (None, "pw"))

    def test_the_same_for_the_mail_and_directory_servers(self):
        put = lambda **kw: self.c.put("/api/v2/settings", json=kw).status_code
        old = dict(api.current_settings())
        self.addCleanup(api.store.put, "settings", old)
        for s in ("ldap:bind_password", api.notify.SECRET_PW):
            self.addCleanup(api.store.drop_secret, s)
        ldap = lambda host, **kw: put(ldap=dict(enabled=False, url=f"ldaps://{host}", **kw))
        smtp = lambda host, **kw: put(notifications={"smtp": dict({"host": host, "from": "a@b", "to": "c@d"}, **kw)})
        for change, secret in ((ldap, {"bind_password": "x"}), (smtp, {"password": "x"})):
            self.assertEqual([change("one", **secret), change("one"), change("two"), change("two", **secret)],
                             [200, 200, 422, 200])
        for change in (dict(port=2525), dict(tls="none")):          # same server, but in clear text or to another service
            self.assertEqual(smtp("two", **change), 422, change)
        for change in (dict(start_tls=True), dict(verify_tls=False), dict(ca_file="/tmp/x")):
            self.assertEqual(ldap("two", **change), 422, change)
        self.assertEqual(ldap("two", verify_tls=True, start_tls=False), 200)        # the defaults, only spelled out

    def test_a_guest_password_never_follows_a_new_guest_address(self):
        at = lambda ip: {"vm_settings": {"db": {"guest_address": ip}}}
        for kind in ("windows", "linux"):
            prep = lambda pw: {"prep": {"mode": "automatic", f"{kind}_password": pw}}
            pid = self.create("w-" + kind, **at("192.0.2.5"), **prep("pw-1"))
            put = lambda **kw: self.edit(pid, "w-" + kind, **kw).status_code
            self.assertEqual([put(**at("192.0.2.5")), put(**at("192.0.2.66")), put(**at("192.0.2.66"), **prep("pw-2")), put()],
                             [200, 400, 200, 200])
            self.assertEqual(put(**at("192.0.2.77")), 400)      # not in two steps either

    def after_the_list_is_read(self, fn):
        """fn runs right after the worker's tick read all plans, so the tick works with an old copy."""
        real = api.store.all

        def all_(kind):
            docs = real(kind)
            patch.stop()
            fn()
            return docs
        patch = mock.patch.object(api.store, "all", all_)
        patch.start()
        api.worker.tick()

    def test_a_scheduled_plan_edited_as_its_time_comes(self):
        pid = self.create("wave1")
        p = api.store.get("plan", pid)
        p.update(armed=True)
        p["schedule"]["seed_at"] = 1.0
        api.store.put("plan", p)
        self.after_the_list_is_read(lambda: api.store.put("plan", dict(p, name="renamed")))
        p = api.store.get("plan", pid)
        self.assertEqual((p["name"], p["vms"][0]["status"]), ("renamed", "Preparing"))

    def test_a_vm_cancelled_as_the_worker_wants_to_start_it(self):
        pid = self.create("wave1")
        self.set(pid, status="Seeding")
        with mock.patch.object(api.worker, "launch") as launch:
            self.after_the_list_is_read(lambda: self.set(pid, status="Cancelled"))
            launch.assert_not_called()
            self.set(pid, status="Seeding")
            api.worker.tick()
            launch.assert_called_once()

    def run_step(self, pid, step, during=lambda: None, on_event=None):
        """One worker step with a fake engine process. `during` runs while the process does."""
        class Proc:
            def __init__(proc, *a, **k):
                started.append(a[0][-1])
                proc.stdout = proc.lines()

            def lines(proc):
                during()
                yield 'EV2AHV {"result": {}}\n'

            wait = poll = lambda proc: 0
        started, event = [], api.store.event

        def hook(sev, msg, **kw):
            if on_event and msg.endswith("finished"):
                on_event()
            return event(sev, msg, **kw)
        with mock.patch.object(live.subprocess, "Popen", Proc), mock.patch.object(api.store, "event", hook):
            api.worker.tick()
            for t in threading.enumerate():
                if t.name == "job-db":
                    t.join(20)
        self.assertEqual(api.worker.jobs, {})
        self.assertEqual(started, [step])

    def test_a_tick_before_the_result_is_saved_does_not_start_the_step_again(self):
        pid = self.create("wave1")
        self.set(pid, status="Seeding")
        seen = []
        self.run_step(pid, "seed", on_event=lambda: seen.append((pid, "db") in api.worker.jobs))
        self.assertEqual((seen, self.vm(pid)["status"]), ([True], "Ready to Cutover"))

    def test_cancel_wins_over_a_result_that_arrives_at_the_same_time(self):
        pid = self.create("wave1")
        self.set(pid, status="Seeding")
        cancel = lambda: self.assertEqual(self.c.post(f"/api/v2/plans/{pid}/action", json={"action": "cancel"}).status_code, 200)
        self.run_step(pid, "seed", on_event=cancel)
        self.assertEqual(self.vm(pid)["status"], "Cancelled")

    def test_a_cutover_asked_for_during_a_resync_is_kept(self):
        pid = self.create("wave1")
        self.set(pid, status="Ready to Cutover", last_sync_at=0)
        cut = lambda: self.assertEqual(self.c.post(f"/api/v2/plans/{pid}/action", json={"action": "cutover", "force": True}).status_code, 200)
        self.run_step(pid, "resync", during=cut)
        self.assertEqual(self.vm(pid)["status"], "Cutover in Progress")
        self.assertGreater(self.vm(pid)["last_sync_at"], time.time() - 60)


class SecretsTest(PlanBase):
    PW = 'Pä"ss\\w0rd-1'      # quotes and backslashes are escaped in JSON

    def files_with(self, text):
        return [f for d, _, ns in os.walk(os.path.expanduser("~")) for f in (os.path.join(d, n) for n in ns)
                if text.encode() in pathlib.Path(f).read_bytes()]

    def test_the_windows_password_reaches_the_step_and_no_file(self):
        p = api.store.get("provider", "s")
        p["workloads"][0]["os_type"] = "windows"
        api.store.put("provider", p)
        pw = "0nly-here-" + self.PW
        pid = self.create("wave1", prep={"mode": "automatic", "windows_password": pw})
        plan = api.store.get("plan", pid)
        engine = live.planlib.load(api.worker.ensure_plan(plan, dict(plan["vms"][0], address="192.0.2.5"), "seed"))
        with mock.patch.dict(os.environ, api.worker._env(plan), clear=True):
            self.assertEqual(live_guest.secret(engine["guest"]), pw)
        self.assertNotIn("password_file", engine["guest"])
        self.assertEqual(self.files_with(pw), [])

    def test_password_files_of_older_versions_are_removed(self):
        os.makedirs(live.SECRETS, exist_ok=True)
        for n in (api.store.new_id() + ".env", api.store.new_id() + ".env.tmp", "mine.env"):
            open(os.path.join(live.SECRETS, n), "w").close()
        live.remove_secret_files()
        self.assertEqual(os.listdir(live.SECRETS), ["mine.env"])

    def test_the_support_bundle_holds_no_secret(self):
        pid = self.create("wave1", prep={"mode": "automatic", "windows_password": self.PW})
        self.set(pid, status="Failed", error=f"login with {self.PW} refused")
        api.store.event("error", f"could not log in with {self.PW}", plan="wave1")
        r = self.c.get("/api/v2/supportbundle")
        self.assertEqual(r.status_code, 200, r.text[-300:])
        z = zipfile.ZipFile(io.BytesIO(r.content))
        for n in z.namelist():
            text = z.read(n).decode()
            for form in (self.PW, json.dumps(self.PW)[1:-1], json.dumps(self.PW, ensure_ascii=False)[1:-1]):
                self.assertNotIn(form, text, n)
        self.assertIn("could not log in with <redacted>", json.loads(z.read("events.json"))[0]["message"])

    def test_a_field_named_like_a_secret_is_redacted(self):
        got = appliance.redact_doc({"smtp_password": "x", "a": [{"api_key": "y", "token": ""}], "auth": "api_key"})
        self.assertEqual(got, {"smtp_password": "<redacted>", "a": [{"api_key": "<redacted>", "token": ""}], "auth": "api_key"})


class StaticTest(Base):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = api.DIST
        self.addCleanup(lambda: setattr(api, "DIST", old))
        api.DIST = os.path.join(self.tmp.name, "dist")
        for f, txt in (("dist/index.html", "INDEX"), ("dist/logo.svg", "LOGO"), ("dist-old/secret.txt", "SECRET"),
                       ("secret.txt", "SECRET")):
            os.makedirs(os.path.dirname(os.path.join(self.tmp.name, f)), exist_ok=True)
            with open(os.path.join(self.tmp.name, f), "w") as fh:
                fh.write(txt)

    def test_a_directory_next_to_dist_is_not_served(self):
        # called directly: over HTTP the client and nginx tidy the path first
        self.assertEqual(os.path.basename(api.spa("../dist-old/secret.txt").path), "index.html")

    def test_files_and_the_page_fallback(self):
        c = client()
        self.assertEqual(c.get("/logo.svg").text, "LOGO")
        self.assertEqual(c.get("/plans/some-id").text, "INDEX")
        self.assertEqual(c.get("/api/v2/nope").status_code, 404)

    def test_nothing_outside_dist_is_served(self):
        c = client()
        for path in ("/..%2fsecret.txt", "/%2e%2e/secret.txt"):
            self.assertNotIn("SECRET", c.get(path).text, path)


if __name__ == "__main__":
    unittest.main()
