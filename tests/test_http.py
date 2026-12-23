"""Runs http_cases.py (login, roles, upload, static files over HTTP) in a separate process with a throw-away home."""
import os, subprocess, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))


class HttpTest(unittest.TestCase):
    def test_http_cases(self):
        with tempfile.TemporaryDirectory() as t:
            env = dict(os.environ, EV2AHV_SERVER_MODE="live", EV2AHV_APPLIANCE="1", EV2AHV_DATA=t, HOME=t,
                       EV2AHV_SERVER_DB=os.path.join(t, "s.db"), EV2AHV_CONFIG_DIR=os.path.join(t, "cfg"),
                       EV2AHV_ETC=os.path.join(t, "etc"))
            r = subprocess.run([sys.executable, "-B", os.path.join(HERE, "http_cases.py")], env=env,
                               capture_output=True, text=True, timeout=180)
            self.assertEqual(r.returncode, 0, r.stderr[-4000:])


if __name__ == "__main__":
    unittest.main()
