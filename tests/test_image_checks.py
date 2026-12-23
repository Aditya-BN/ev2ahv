"""The build's smoke and scan checks must fail when something is wrong; they used to always end with exit code 0."""
import json, os, subprocess, sys, tempfile, unittest
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "appliance", "scripts")
GOOD = """noise
===SMOKE-BEGIN
-- units
active active active
-- journal ev2ahv-firstboot
Nov 26 ok
-- journal nginx
index 200
{"name":"ev2ahv","version":"1.2.3"}
appinfo 200
-- selinux
Enforcing
AVC-COUNT 0
===SMOKE-END
"""


class SmokeCheck(unittest.TestCase):
    def rc(self, log):
        with tempfile.NamedTemporaryFile("w", suffix=".log") as fh:
            fh.write(log)
            fh.flush()
            return subprocess.run(["bash", os.path.join(SCRIPTS, "smoke-check.sh"), fh.name, "1.2.3"], capture_output=True).returncode

    def test_good(self):
        self.assertEqual(self.rc(GOOD), 0)

    def test_every_problem_fails(self):
        for a, b in (("===SMOKE-END", ""), ("active active active", "active failed active"), ("active active active\n", ""),
                     ("active active active\n", "active active active\n● x.service loaded failed failed\n"),
                     ("index 200", "index 502"), ("appinfo 200", "appinfo 000"), ("1.2.3", "1.2.2"),
                     ("Enforcing", "Permissive"), ("AVC-COUNT 0", "AVC-COUNT 3")):
            self.assertEqual(self.rc(GOOD.replace(a, b)), 1, (a, b))
        self.assertEqual(self.rc(""), 1)


class ScanCheck(unittest.TestCase):
    def rc(self, trivy, pip="No known vulnerabilities found\n", cis="Rule x\nResult\tfail\n"):
        with tempfile.TemporaryDirectory() as d:
            for f, t in (("trivy.json", trivy), ("pip-audit.txt", pip), ("oscap.txt", cis)):
                with open(os.path.join(d, f), "w") as fh:
                    fh.write(t)
            return subprocess.run([sys.executable, os.path.join(SCRIPTS, "scan-check.py"), d], capture_output=True).returncode

    def test_results(self):
        vul = lambda fix: json.dumps({"Results": [{"Vulnerabilities": [
            {"VulnerabilityID": "CVE-1", "PkgName": "p", "FixedVersion": fix}]}, {}]})
        self.assertEqual([self.rc(json.dumps({"Results": []})), self.rc(vul(""))], [0, 0])
        self.assertEqual([self.rc(vul("2")), self.rc(""), self.rc(vul(""), pip=""), self.rc(vul(""), cis="")], [1] * 4)


if __name__ == "__main__":
    unittest.main()
