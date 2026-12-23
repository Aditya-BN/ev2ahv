"""D7: upgrade bundle and ev2ahv-upgrade apply/rollback on a fake appliance tree."""
import importlib.machinery, importlib.util, json, os, shutil, sqlite3, subprocess, sys, tarfile, tempfile, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "server"), os.path.join(ROOT, "tools")]
import make_bundle  # noqa: E402
from ev2ahv_server.store import MIGRATIONS, migrate  # noqa: E402

TOOL = os.path.join(ROOT, "appliance", "rootfs", "usr", "local", "sbin", "ev2ahv-upgrade")
loader = importlib.machinery.SourceFileLoader("ev2ahv_upgrade", TOOL)
up = importlib.util.module_from_spec(importlib.util.spec_from_loader("ev2ahv_upgrade", loader))
loader.exec_module(up)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def keypair(d):
    import subprocess
    k, pub = os.path.join(d, "sign.key"), os.path.join(d, "sign.pub")
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", k], check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", k, "-pubout", "-out", pub], check=True, capture_output=True)
    return k, pub


class Base(unittest.TestCase):
    """A fake appliance with a trusted signing key installed, and a signed bundle."""
    @classmethod
    def setUpClass(cls):
        cls.keydir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.keydir.cleanup)
        cls.key, cls.pub = keypair(cls.keydir.name)

    def build(self, name, **kw):
        return make_bundle.build(os.path.join(self.tmp.name, name), "0.2.0", root=self.src, **{"sign_key": self.key, **kw})

    def install_key(self, pub):
        os.makedirs(up.P["keys"], exist_ok=True)
        with open(pub) as src, open(os.path.join(up.P["keys"], "owner.pub"), "w") as dst:
            dst.write(src.read())

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        # a fake source tree for the bundle
        self.src = os.path.join(t, "src")
        for f, txt in (("ev2ahv/__init__.py", "v = 'new'\n"), ("server/ev2ahv_server/x.py", "x = 1\n"),
                       ("prep/p.sh", "echo\n"), ("web/dist/index.html", "<html>new</html>"), ("VERSION", "0.3.0\n"),
                       ("appliance/requirements.txt", "fastapi==1\n"), ("build/wheels/fastapi-1.whl", "wheel")):
            write(os.path.join(self.src, f), txt)
        with open(TOOL) as fh:
            write(os.path.join(self.src, "appliance/rootfs/usr/local/sbin/ev2ahv-upgrade"), fh.read())
        self.bundle, self.man = self.build("dist")
        # a fake appliance
        a = os.path.join(t, "appl")
        up.P.update(app=f"{a}/opt/app", venv=f"{a}/opt/venv", data=f"{a}/var", state=f"{a}/var/state",
                    env=f"{a}/etc/ev2ahv.env", sock=f"{a}/run/app.sock", self=f"{a}/sbin/ev2ahv-upgrade",
                    link=f"{a}/usrsbin/ev2ahv-upgrade", cookie=f"{a}/run/health.cookie",
                    keys=f"{a}/etc/upgrade-keys", spool=f"{a}/var/upgrade", units=f"{a}/units",
                    root=f"{a}/var-upgrade")
        self.install_key(self.pub)
        os.makedirs(f"{a}/usrsbin", exist_ok=True)
        write(f"{a}/opt/app/VERSION", "0.2.0\n")
        write(f"{a}/opt/app/ev2ahv/__init__.py", "v = 'old'\n")
        write(f"{a}/opt/venv/bin/python", "old venv")
        write(f"{a}/etc/ev2ahv.env", "EV2AHV_APPLIANCE=1\n")
        os.makedirs(f"{a}/var/state", exist_ok=True)
        db = sqlite3.connect(f"{a}/var/state/server.db")
        db.execute("CREATE TABLE docs(id TEXT)")
        db.execute("INSERT INTO docs VALUES('old-plan')")
        db.commit()
        db.close()
        os.makedirs(f"{a}/sbin", exist_ok=True)
        self.a = a
        self.calls = []
        self.real_sh, up.sh = up.sh, self.guarded_sh

    def guarded_sh(self, *argv, **kw):
        """The tool may run openssl or restorecon here, but never the host's systemctl (it once enabled a unit on the bastion)."""
        self.assertNotEqual(os.path.basename(argv[0]), "systemctl", f"a unit test reached the real {' '.join(argv)}")
        return self.real_sh(*argv, **kw)

    def tearDown(self):
        up.sh = self.real_sh
        self.tmp.cleanup()

    def ops(self, healthy=True, busy=False):
        def health(v):
            self.calls.append(("health", v))
            if not healthy:
                raise up.UpgradeError("no answer")
        return {"systemctl": lambda a: self.calls.append(("systemctl", a)), "health": health,
                "busy": lambda: busy, "install_venv": lambda w, r: self.calls.append(("venv", os.listdir(w))),
                "enable_units": lambda: self.calls.append(("enable_units",))}

    def app_text(self):
        return open(f"{self.a}/opt/app/ev2ahv/__init__.py").read()

    def plans(self):
        db = sqlite3.connect(f"{self.a}/var/state/server.db")
        try:
            return [r[0] for r in db.execute("SELECT id FROM docs")]
        finally:
            db.close()


class HealthTest(Base):
    """D7 notes: the health check reads the stored data, so a broken data model restores the old version."""
    def setUp(self):
        super().setUp()
        write(os.path.join(self.src, "VERSION"), "0.3.4\n")
        self.bundle, self.man = self.build("dist2")
        write(up.P["cookie"], "tok\n")
        self.fetched = []
        self.status = {}
        self.orig = up.fetch

        def fetch(path, cookie=None):
            self.fetched.append((path, cookie))
            if path == "/api/v2/appinfo":
                return 200, json.dumps({"version": "0.3.4"})
            return self.status.get(path, 200), "{}"
        up.fetch = fetch

    def tearDown(self):
        up.fetch = self.orig
        super().tearDown()

    def real_health_ops(self):
        ops = self.ops()
        del ops["health"]
        ops["health"] = up.health
        return ops

    def test_health_reads_plans_and_the_other_lists(self):
        up.apply(self.bundle, ops=self.real_health_ops())
        paths = [p for p, _ in self.fetched]
        for want in ("/api/v2/plans", "/api/v2/plans/vms", "/api/v2/providers", "/api/v2/events", "/api/v2/settings"):
            self.assertIn(want, paths)
        self.assertEqual({c for p, c in self.fetched if p == "/api/v2/plans"}, {"tok"})
        self.assertEqual(up.current_version(), "0.3.4")

    def test_plans_500_after_upgrade_restores_the_old_version(self):
        self.status["/api/v2/plans"] = 500
        with self.assertRaises(up.UpgradeError) as cm:
            up.apply(self.bundle, ops=self.real_health_ops())
        self.assertIn("/api/v2/plans", str(cm.exception))
        self.assertIn("restored", str(cm.exception))
        self.assertEqual(self.app_text(), "v = 'old'\n")
        self.assertEqual(up.current_version(), "0.2.0")
        self.assertEqual(self.plans(), ["old-plan"])
        self.assertEqual(self.calls[-1], ("systemctl", "start"))

    def test_missing_health_session_restores(self):
        os.remove(up.P["cookie"])
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.real_health_ops())
        self.assertEqual(up.current_version(), "0.2.0")

    def test_a_health_session_that_is_a_link_is_never_sent(self):
        os.remove(up.P["cookie"])
        write(f"{self.a}/etc/root-only", "root's secret")
        os.symlink(f"{self.a}/etc/root-only", up.P["cookie"])
        with self.assertRaises(up.UpgradeError):
            up.data_check("0.3.4")
        self.assertEqual(self.fetched, [])

    def test_older_bundle_only_checks_appinfo(self):
        up.data_check("0.3.2")
        self.assertEqual(self.fetched, [])

    def test_sudo_link_is_created_and_never_replaces_a_file(self):
        up.apply(self.bundle, ops=self.real_health_ops())
        self.assertEqual(os.readlink(up.P["link"]), up.P["self"])
        os.remove(up.P["link"])
        write(up.P["link"], "mine")
        up.link_self()
        self.assertEqual(open(up.P["link"]).read(), "mine")


class TarfileWarningTest(Base):
    def test_unpack_emits_no_warning(self):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            up.unpack(self.bundle, os.path.join(self.tmp.name, "x"))

    def test_unsafe_members_are_still_refused(self):
        evil = os.path.join(self.tmp.name, "evil.tar.gz")
        with tarfile.open(evil, "w:gz") as tf:
            ti = tarfile.TarInfo("../escape")
            tf.addfile(ti, __import__("io").BytesIO(b""))
        with self.assertRaises(up.UpgradeError):
            up.unpack(evil, os.path.join(self.tmp.name, "y"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "escape")))


class BundleTest(Base):
    def test_manifest_covers_every_file(self):
        with tarfile.open(self.bundle) as tf:
            names = {m.name for m in tf.getmembers()} - {"manifest.json", "manifest.json.sig"}
        self.assertEqual(names, set(self.man["files"]))
        self.assertIn("app/web/dist/index.html", names)
        self.assertIn("wheels/fastapi-1.whl", names)
        self.assertEqual(self.man["version"], "0.3.0")
        self.assertTrue(os.path.exists(self.bundle + ".sha256"))


class ApplyTest(Base):
    def test_upgrade_installs_backs_up_and_checks_health(self):
        bdir = up.apply(self.bundle, ops=self.ops())
        self.assertEqual(self.app_text(), "v = 'new'\n")
        self.assertEqual(up.current_version(), "0.3.0")
        self.assertEqual([c for c in self.calls if c[0] != "venv"],
                         [("systemctl", "stop"), ("systemctl", "start"), ("health", "0.3.0")])
        self.assertIn(("venv", ["fastapi-1.whl"]), self.calls)     # 0.2.0 had no requirements.txt in the app
        self.assertTrue(os.path.exists(os.path.join(bdir, "state", "server.db")))
        self.assertEqual(json.load(open(os.path.join(bdir, "backup.json")))["from"], "0.2.0")
        self.assertTrue(os.path.exists(up.P["self"]))

    def test_engine_records_are_copied_but_never_put_back(self):
        """After an upgrade a sync may change the disks; old records would then say chunks are there that are not."""
        rec = f"{self.a}/var/ui-p-vm/state.db"
        write(rec, "before")
        write(f"{self.a}/secret/state.db", "x")
        os.symlink(f"{self.a}/secret", f"{self.a}/var/ui-link")
        bdir = up.apply(self.bundle, ops=self.ops())
        self.assertEqual(os.listdir(f"{bdir}/engine"), ["ui-p-vm"])
        write(rec, "after a sync")
        up.rollback(ops=self.ops())
        with open(rec) as now, open(f"{bdir}/engine/ui-p-vm/state.db") as copy:
            self.assertEqual((now.read(), copy.read()), ("after a sync", "before"))

    def test_failed_health_check_restores_everything(self):
        db = sqlite3.connect(f"{self.a}/var/state/server.db")

        def bad_start(action):
            self.calls.append(("systemctl", action))
            if action == "start" and up.current_version() == "0.3.0":   # the new version breaks the database
                db.execute("DELETE FROM docs")
                db.commit()
        ops = self.ops(healthy=False)
        ops["systemctl"] = bad_start
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=ops)
        db.close()
        self.assertEqual(self.app_text(), "v = 'old'\n")
        self.assertEqual(up.current_version(), "0.2.0")
        self.assertEqual(self.plans(), ["old-plan"])
        self.assertEqual(open(f"{self.a}/opt/venv/bin/python").read(), "old venv")
        self.assertEqual(self.calls[-1], ("systemctl", "start"))

    def test_tampered_bundle_is_refused_before_anything_stops(self):
        t = os.path.join(self.tmp.name, "bad.tar.gz")
        with tarfile.open(self.bundle) as src, tarfile.open(t, "w:gz") as dst:
            for m in src.getmembers():
                data = src.extractfile(m).read()
                if m.name == "app/ev2ahv/__init__.py":
                    data = b"evil = 1\n"
                    m.size = len(data)
                import io
                dst.addfile(m, io.BytesIO(data))
        with self.assertRaises(up.UpgradeError):
            up.apply(t, ops=self.ops())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.app_text(), "v = 'old'\n")

    def test_downgrade_and_busy_are_refused(self):
        write(f"{self.a}/opt/app/VERSION", "0.4.0\n")
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.ops())
        write(f"{self.a}/opt/app/VERSION", "0.2.0\n")
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.ops(busy=True))
        self.assertEqual(self.calls, [])

    def test_manual_rollback_returns_to_the_previous_version(self):
        up.apply(self.bundle, ops=self.ops())
        up.rollback(ops={"systemctl": lambda a: self.calls.append(("systemctl", a))})
        self.assertEqual(up.current_version(), "0.2.0")
        self.assertEqual(self.app_text(), "v = 'old'\n")

    def _fake_backups(self, names):
        for n in names:
            write(f"{self.a}/var-upgrade/backups/{n}/app/VERSION", "x\n")

    def test_prune_keeps_the_newest_and_only_touches_its_own(self):
        self._fake_backups([f"2026112{i}T010101Z-0.3.{i}" for i in range(1, 6)])
        write(f"{self.a}/var-upgrade/backups/notes/app/VERSION", "x")          # not a backup name
        os.makedirs(f"{self.a}/var-upgrade/backups/20261129T010101Z-0.3.9")     # no app/
        up.prune(2, dry_run=True)
        self.assertEqual(len(os.listdir(f"{self.a}/var-upgrade/backups")), 7)
        kept, gone = up.prune(2)
        self.assertEqual([os.path.basename(k) for k in kept], ["20261124T010101Z-0.3.4", "20261125T010101Z-0.3.5"])
        self.assertEqual(len(gone), 3)
        self.assertEqual(sorted(os.listdir(f"{self.a}/var-upgrade/backups")),
                         ["20261124T010101Z-0.3.4", "20261125T010101Z-0.3.5", "20261129T010101Z-0.3.9", "notes"])

    def test_prune_refuses_keep_below_one_and_symlinks(self):
        self._fake_backups(["20261121T010101Z-0.3.1"])
        for k in (0, -1):
            with self.assertRaises(up.UpgradeError):
                up.prune(k)
        victim = os.path.join(self.tmp.name, "victim")
        write(f"{victim}/app/VERSION", "keep me")
        os.symlink(victim, f"{self.a}/var-upgrade/backups/20261122T010101Z-0.3.2")
        up.prune(1)
        self.assertTrue(os.path.exists(f"{victim}/app/VERSION"))
        self.assertEqual(len(os.listdir(f"{self.a}/var-upgrade/backups")), 2)


class SignatureTest(Base):
    """D7: signed bundles. Without a key nothing can be verified, so only an explicit switch on the console installs."""
    def test_signed_bundle_with_trusted_key_applies(self):
        up.apply(self.bundle, ops=self.ops())
        self.assertEqual(up.current_version(), "0.3.0")

    def refused(self, bundle, **kw):
        with self.assertRaises(up.UpgradeError) as cm:
            up.apply(bundle, ops=self.ops(), **kw)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.app_text(), "v = 'old'\n")
        return str(cm.exception)

    def test_unsigned_bundle_refused_when_keys_installed(self):
        b, _ = self.build("dist-u", sign_key=None)
        self.refused(b)
        self.refused(b, allow_unsigned=True)     # the switch is only for appliances without a key

    def test_wrong_key_refused(self):
        other = os.path.join(self.tmp.name, "other")
        os.makedirs(other)
        k2, _ = keypair(other)
        self.refused(self.build("dist-s", sign_key=k2)[0])

    def test_without_a_key_only_an_explicit_switch_installs(self):
        os.remove(os.path.join(up.P["keys"], "owner.pub"))
        unsigned, _ = self.build("dist-u", sign_key=None)
        self.assertIn("--allow-unsigned", self.refused(unsigned))
        self.refused(self.bundle)                # a signature nobody can check is no better
        up.apply(unsigned, ops=self.ops(), allow_unsigned=True)
        self.assertEqual(up.current_version(), "0.3.0")

    def test_bundle_carries_and_installs_the_upgrade_units(self):
        write(os.path.join(self.src, "appliance/rootfs/usr/lib/systemd/system/ev2ahv-upgrade.path"), "[Path]\n")
        b, man = self.build("dist-u")
        self.assertIn("systemd/ev2ahv-upgrade.path", man["files"])
        os.makedirs(up.P["units"], exist_ok=True)
        up.apply(b, ops=self.ops())
        self.assertTrue(os.path.exists(os.path.join(up.P["units"], "ev2ahv-upgrade.path")))
        self.assertIn(("enable_units",), self.calls)


class ApplyRequestTest(Base):
    """D7: the UI drops bundle.tar.gz + request.json in the spool; root applies them."""
    def spool(self, bundle=None, req=None):
        os.makedirs(up.P["spool"], exist_ok=True)
        if bundle:
            import shutil
            shutil.copy(bundle, os.path.join(up.P["spool"], "bundle.tar.gz"))
        with open(os.path.join(up.P["spool"], "request.json"), "w") as fh:
            json.dump(req or {"by": "nutanix"}, fh)

    def status(self):
        with open(os.path.join(up.P["root"], "status.json")) as fh:
            return json.load(fh)

    def test_no_request_is_a_no_op(self):
        self.assertIsNone(up.apply_request(ops=self.ops()))

    def test_request_is_applied_and_consumed(self):
        self.spool(self.bundle)
        self.assertTrue(up.apply_request(ops=self.ops()))
        self.assertEqual(up.current_version(), "0.3.0")
        self.assertFalse(os.path.exists(os.path.join(up.P["spool"], "request.json")))
        self.assertFalse(os.path.exists(os.path.join(up.P["spool"], "bundle.tar.gz")))
        self.assertEqual((self.status()["state"], self.status()["by"]), ("done", "nutanix"))

    def test_a_downgrade_is_refused_even_with_force(self):
        write(f"{self.a}/opt/app/VERSION", "0.4.0\n")
        self.spool(self.bundle, {"by": "nutanix", "force": True})
        self.assertFalse(up.apply_request(ops=self.ops()))
        self.assertEqual(self.status()["state"], "failed")
        self.assertIn("older", self.status()["message"])

    def test_symlinked_bundle_is_not_followed(self):
        os.makedirs(up.P["spool"], exist_ok=True)
        os.symlink(self.bundle, os.path.join(up.P["spool"], "bundle.tar.gz"))
        self.spool()
        self.assertFalse(up.apply_request(ops=self.ops()))
        self.assertEqual(self.status()["state"], "failed")
        self.assertEqual(up.current_version(), "0.2.0")


    def test_unsigned_upload_is_refused_without_a_key(self):
        os.remove(os.path.join(up.P["keys"], "owner.pub"))
        self.spool(self.build("dist-u", sign_key=None)[0])
        self.assertFalse(up.apply_request(ops=self.ops()))
        self.assertEqual((self.status()["state"], self.calls), ("failed", []))
        self.assertEqual(up.current_version(), "0.2.0")

    def test_status_never_goes_through_a_link_the_app_planted(self):
        victim = os.path.join(self.tmp.name, "victim")
        write(victim, "root's file")
        os.makedirs(up.P["spool"], exist_ok=True)
        for n in ("status.json", "status.json.tmp"):
            os.symlink(victim, os.path.join(up.P["spool"], n))
        self.spool(self.bundle)
        up.apply_request(ops=self.ops())
        self.assertEqual(open(victim).read(), "root's file")

    def test_request_that_is_a_link_or_a_fifo(self):
        victim = os.path.join(self.tmp.name, "victim.json")
        write(victim, '{"by": "secret"}')
        os.makedirs(up.P["spool"], exist_ok=True)
        req = os.path.join(up.P["spool"], "request.json")
        for plant in (lambda: os.symlink(victim, req), lambda: os.mkfifo(req)):
            plant()
            self.assertFalse(up.apply_request(ops=self.ops()))      # no bundle, so it fails, but it does not hang
            self.assertIsNone(self.status()["by"])
            self.assertFalse(os.path.lexists(req))

    def test_nothing_verified_or_run_lies_in_the_apps_directory(self):
        seen = []
        real = up.unpack

        def unpack(bundle, into, *a):
            seen.extend([bundle, into])
            return real(bundle, into, *a)
        up.unpack = unpack
        self.addCleanup(lambda: setattr(up, "unpack", real))
        self.spool(self.bundle)
        self.assertTrue(up.apply_request(ops=self.ops()))
        for p in seen + up.backups():
            self.assertTrue(p.startswith(up.P["root"] + os.sep), p)


class BackupFailsTest(Base):
    def test_the_old_version_keeps_running_when_the_backup_fails(self):
        os.mkfifo(f"{self.a}/var/state/planted")      # copytree cannot copy a fifo
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.ops())
        self.assertEqual([c[1] for c in self.calls], ["stop", "start"])
        self.assertEqual(self.app_text(), "v = 'old'\n")
        self.assertEqual(up.backups(), [])


class StopFailsTest(Base):
    def ops(self, **kw):
        def systemctl(action):
            self.calls.append(("systemctl", action))
            if action == "stop":
                raise subprocess.CalledProcessError(1, "systemctl stop")
        return dict(super().ops(**kw), systemctl=systemctl)

    def test_a_service_that_does_not_stop_leaves_no_empty_backup(self):
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.ops())
        self.assertEqual((up.backups(), self.app_text()), ([], "v = 'old'\n"))
        self.assertEqual(self.calls[-1], ("systemctl", "start"))

    def test_status_never_stays_on_running(self):
        write(os.path.join(up.P["spool"], "request.json"), "{}")
        shutil.copy(self.bundle, os.path.join(up.P["spool"], "bundle.tar.gz"))

        def crash(*a, **k):
            raise subprocess.CalledProcessError(1, "chown")
        with self.assertRaises(subprocess.CalledProcessError):
            up.apply_request(apply_fn=crash)
        with open(os.path.join(up.P["root"], "status.json")) as fh:
            self.assertEqual(json.load(fh)["state"], "failed")


class OldBackupsTest(Base):
    """0.3.10 and older kept backups in the app user's directory. rollback must find them, and only the real ones."""
    def old(self, name, version):
        write(f"{self.a}/var/backups/{name}/app/VERSION", version + "\n")
        os.chmod(f"{self.a}/var/backups/{name}", 0o700)

    def test_rollback_after_the_first_upgrade_finds_the_old_backup(self):
        self.old("20261201T010101Z-0.3.10", "0.3.10")
        up.rollback(ops=self.ops())
        self.assertEqual(up.current_version(), "0.3.10")
        self.assertEqual(os.listdir(f"{self.a}/var/backups"), [])

    def test_a_planted_backup_is_never_restored(self):
        self.old("20261201T010101Z-0.3.10", "0.3.10")
        evil = os.path.join(self.tmp.name, "evil")
        write(f"{evil}/app/VERSION", "6.6.6\n")
        os.symlink(evil, f"{self.a}/var/backups/20261231T010101Z-0.3.10")          # newer, but a link
        self.old("20261230T010101Z-0.3.10", "6.6.6")
        os.chmod(f"{self.a}/var/backups/20261230T010101Z-0.3.10", 0o777)            # newer, but others can write it
        up.rollback(ops=self.ops())
        self.assertEqual(up.current_version(), "0.3.10")

    def test_a_backup_owned_by_the_app_user_is_not_a_backup(self):
        from unittest import mock
        self.old("20261230T010101Z-0.3.10", "6.6.6")
        up.root_dir()
        real = os.lstat
        fake = lambda p, *a, **k: (os.stat_result([*real(p)[:4], real(p).st_uid + 1, *real(p)[5:10]])
                                   if "adopt-" in str(p) else real(p, *a, **k))
        with mock.patch.object(up.os, "lstat", fake):
            self.assertEqual(up.backups(), [])

    def test_a_refused_rollback_leaves_the_app_running(self):
        self.old("20261201T010101Z-0.3.10", "0.3.10")
        ops, elsewhere = self.ops(), os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(elsewhere)
        up.P["state"] = f"{self.a}/var/share/state"

        def swap(action):               # the app swaps its directory just before it stops
            self.calls.append(action)
            if action == "stop":
                os.symlink(elsewhere, f"{self.a}/var/share")
        with self.assertRaises(up.UpgradeError):
            up.rollback(ops=dict(ops, systemctl=swap))
        self.assertEqual(self.calls, ["stop", "start"])
        self.calls.clear()
        with self.assertRaises(up.UpgradeError):        # already swapped: not even stopped
            up.rollback(ops=dict(ops, systemctl=swap))
        self.assertEqual((self.calls, self.app_text()), ([], "v = 'old'\n"))

    def test_a_linked_state_directory_is_refused(self):
        import shutil
        shutil.rmtree(f"{self.a}/var/state")
        write(f"{self.a}/etc/upgrade-keys/keep", "x")
        up.P["state"] = f"{self.a}/var/share/state"
        os.symlink(f"{self.a}/etc", f"{self.a}/var/share")
        os.makedirs(f"{self.a}/etc/state")
        write(f"{self.a}/etc/state/file", "x")
        with self.assertRaises(up.UpgradeError):
            up.apply(self.bundle, ops=self.ops())
        self.assertEqual(self.calls, [])
        self.assertEqual(open(f"{self.a}/etc/state/file").read(), "x")


class MigrateTest(unittest.TestCase):
    def test_versions_and_newer_database_refused(self):
        db = sqlite3.connect(":memory:")
        self.assertEqual(migrate(db), len(MIGRATIONS))
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
        db.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
        with self.assertRaises(RuntimeError):
            migrate(db)


if __name__ == "__main__":
    unittest.main()
