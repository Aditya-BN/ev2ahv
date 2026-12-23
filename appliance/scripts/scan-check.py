#!/usr/bin/env python3
"""Judge the results of scan.sh: exit 1 when a scan gave no result, or found a HIGH or CRITICAL vulnerability that has a
fix. The CIS result is only required to exist. Usage: scan-check.py DIR"""
import json, os, sys


def problems(d):
    def text(f):
        try:
            with open(os.path.join(d, f)) as fh:
                return fh.read()
        except OSError:
            return ""
    bad = []
    try:
        for r in json.loads(text("trivy.json"))["Results"]:
            bad += [f"{v['VulnerabilityID']} in {v['PkgName']}, fixed in {v['FixedVersion']}"
                    for v in r.get("Vulnerabilities") or [] if v.get("FixedVersion")]
    except (ValueError, KeyError, TypeError) as e:
        bad.append(f"trivy gave no usable result ({e!r})")
    if "No known vulnerabilities found" not in text("pip-audit.txt"):
        bad.append("pip-audit: " + (text("pip-audit.txt")[-600:] or "no result"))
    if "\nResult" not in text("oscap.txt"):
        bad.append("the CIS scan gave no result")
    return bad


if __name__ == "__main__":
    found = problems(sys.argv[1])
    print("\n".join("SCAN FAIL: " + b for b in found) or "SCAN OK")
    sys.exit(bool(found))
