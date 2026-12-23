"""HTTP tests of the real app through FastAPI's test client. Run by test_http.py in a process of its own, because api.py
reads its mode and paths at import."""
import json, os, sys, tempfile, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "server")]
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from ev2ahv_server import api, appliance  # noqa: E402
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
