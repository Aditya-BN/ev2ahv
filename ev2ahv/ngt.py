"""Nutanix Guest Tools install on a migrated VM (D26).

Prism mounts the NGT ISO into an empty CD-ROM, the installer on that ISO runs inside the guest over ssh (Linux) or
WinRM (Windows), then Prism is polled until it reports NGT installed and communicating, and the ISO is ejected.
install() never raises: a failed install is a warning, not a failed cutover."""
import logging, subprocess, time

log = logging.getLogger("ev2ahv.ngt")

LINUX = r"""set -u
dev=$(blkid -L NUTANIX_TOOLS 2>/dev/null | head -1)
[ -n "$dev" ] || { echo "NGT ISO (label NUTANIX_TOOLS) not found in the guest"; exit 3; }
mnt=/mnt/ngt
mkdir -p "$mnt"
mountpoint -q "$mnt" || mount -o ro "$dev" "$mnt" || exit 4
installer="$mnt/installer/linux/install_ngt.sh"
[ -f "$installer" ] || { echo "no Linux installer on the ISO"; umount "$mnt"; exit 5; }
sh "$installer" -o install
rc=$?
umount "$mnt" 2>/dev/null || true
exit $rc
"""

WINDOWS = r"""$ErrorActionPreference = 'Stop'
$cd = Get-Volume | Where-Object { $_.DriveType -eq 'CD-ROM' -and $_.DriveLetter -and $_.FileSystemLabel -eq 'NUTANIX_TOOLS' } | Select-Object -First 1
if (-not $cd) { Write-Output 'NGT ISO (label NUTANIX_TOOLS) not found in the guest'; exit 3 }
$setup = "$($cd.DriveLetter):\setup.exe"
if (-not (Test-Path -LiteralPath $setup)) { Write-Output 'no setup.exe on the NGT ISO'; exit 5 }
$p = Start-Process -FilePath $setup -ArgumentList '/quiet', 'ACCEPTEULA=yes', '/norestart' -PassThru
# not -Wait: that also waits for the services setup leaves running (msiexec), and never returns
if (-not $p.WaitForExit(1200000)) { Write-Output 'setup.exe did not finish in 20 minutes'; exit 6 }
Write-Output "setup.exe exit $($p.ExitCode)"
if ($p.ExitCode -in 0, 3010) { exit 0 } else { exit $p.ExitCode }
"""


def _run(os_name, access):
    """Runs the installer in the guest. Returns (ok, detail)."""
    if os_name == "windows":
        rc, out, err = access.ps(WINDOWS)
        text = (out + err).strip()
        ok = rc == 0
    else:
        p = subprocess.run(access.t.argv("bash -s"), input=LINUX.encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=3600)
        rc, text = p.returncode, p.stdout.decode(errors="replace").strip()
        ok = rc == 0
    return ok, text[-400:]


def install(prism, vm_id, os_name, access, wait=900, poll=10, sleep=time.sleep, clock=time.time):
    """Mount, install, wait for Prism, unmount. Returns a plain dict; status is "installed", "failed" or "already"."""
    t0 = clock()
    res = {"status": "failed", "os": os_name}
    mounted = None
    try:
        st = prism.ngt_status(vm_id)
        if st.get("isInstalled") and st.get("isReachable"):
            res.update(status="already", version=st.get("version"))
            return res
        mounted = prism.ngt_mount(vm_id)
        ok, detail = _run(os_name, access)
        res["installer"] = detail
        if not ok:
            raise RuntimeError(f"the NGT installer failed in the guest: {detail}")
        deadline = clock() + wait
        while True:
            st = prism.ngt_status(vm_id)
            if st.get("isInstalled") and st.get("isReachable"):
                res.update(status="installed", version=st.get("version"))
                break
            if clock() > deadline:
                raise RuntimeError(f"Prism did not report NGT installed and communicating within {wait} s "
                                   f"(installed={st.get('isInstalled')}, reachable={st.get('isReachable')})")
            sleep(poll)
    except Exception as e:   # warning only: the cutover itself already succeeded
        res["error"] = str(e)[:600]
        log.warning("NGT install did not finish: %s", e)
    finally:
        if mounted is not None:
            try:
                prism.ngt_unmount(vm_id, mounted.get("added"))
            except Exception as e:
                res["unmount_error"] = str(e)[:300]
                log.warning("NGT ISO could not be unmounted: %s", e)
        res["seconds"] = round(clock() - t0, 1)
    return res
