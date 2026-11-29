# Agent mode (D25, preview)

Goal: migrate a VM without ever logging in to the everRun nodes. Stratus discourages third-party tools on its nodes and any
change to QEMU (see [research/stratus-support.md](research/stratus-support.md)); guest-side software is the clear safe zone.
In agent mode a small agent runs **inside the source guest**, reads the guest's own block devices read-only and hands
4 MiB chunks to the appliance. Source type `agent` in a plan. Linux is built (preview). Windows is designed below, not built.

Status labels used on this page: **verified** = run in the lab (numbers in [results.md](results.md)), **designed** = reasoned, not run.

## 1. How it fits

```mermaid
flowchart LR
  AP["appliance (ev2ahv)"] -- "ssh :22, per-plan key,<br/>forced command" --> G["guest sshd"]
  G --> GATE["ev2ahv_agent.py gate<br/>(user ev2ahv-agent)"]
  GATE -- "sudo, exactly this file" --> AG["ev2ahv_agent.py (root)<br/>caps size hash read quiesce"]
  AG --> DEV[("/dev/sdX, O_RDONLY + O_DIRECT")]
  AP -. "Prism v4: power only (lab) / everRun API (production)" .-> PW[power provider]
```

Nothing else changes: chunk digests, resumable passes, staging vdisks, verified final sync and rollback are the existing engine.
`AgentReader` is a `BlockEndpoint` like `DirectBlockReader`; only the transport differs.

## 2. Transport: SSH from the appliance to the guest (chosen)

| | SSH appliance to guest (chosen) | Helper protocol over TLS on a new port |
|---|---|---|
| Inbound port in the guest | none new (22 is there) | new listener, firewall rule, certificate management |
| Code | reuses `ev2ahv_helper` and its framing over `ssh`; about 200 lines of new transport + agent | new server, TLS, auth, reconnect logic |
| Auth | key, restricted by `authorized_keys` options and a forced command | token + TLS pinning we would have to build |
| Attack surface in the guest | sshd (already there) | a new always-on network daemon |
| Cost | ssh encryption CPU (about one core at line rate; Compression off) | similar with TLS |

The guest must be reachable from the appliance on 22. If a customer forbids that, the TLS variant is the fallback; it would
reuse the same agent commands (not built).

## 3. What the agent is

Two stdlib files in `/usr/local/lib/ev2ahv-agent/` (root-owned, 0755/0644): `ev2ahv_agent.py` (about 390 lines) and the
unchanged read-only part of `ev2ahv_helper.py` it wraps. The agent has no `write` command at all.

| Command | Does |
|---|---|
| `caps`, `size DEV`, `hash DEV`, `read DEV` | the helper's read path: `O_RDONLY | O_DIRECT` (falls back to buffered + `fadvise DONTNEED`), 4 MiB chunks, xxh64/blake2b/sha256 digests, `--max-mbps` throttle. Runs at `nice 10` and IO priority class idle |
| `check` | JSON for prep-check: version, `O_DIRECT` per disk, which filesystems would be frozen |
| `devices` | block devices with size/serial/mounts, to build a plan |
| `quiesce` | final-sync freeze, section 5 |
| `gate` | the SSH forced command |

### Security

- **No stored root password.** Login is by key only. The private key is generated per plan on the appliance
  (`<plan dir>/agent_ed25519`, 0600) and never leaves it; the guest holds only the public half. That key is the "token per plan".
- **authorized_keys line**: `restrict,from="<appliance>",expiry-time="YYYYMMDD",command="/usr/bin/python3 -I -B .../ev2ahv_agent.py gate" ssh-ed25519 ...`.
  `restrict` turns off pty, forwarding and agent forwarding; `from` pins the appliance; the lease (`expiry-time`, default 14 days,
  `source.agent.lease_days`) makes a forgotten agent stop working on its own.
- **`gate`** (unprivileged user `ev2ahv-agent`) accepts only `ev2ahv-agent <command> <args>` where command is one of the list above,
  every option has a typed value, device arguments must match `/dev/...` and resolve to a block device **listed in
  `/etc/ev2ahv-agent/devices.allow`** (written at install from the plan's disks). Everything else is refused. It then `exec`s
  `sudo -n /usr/bin/python3 -I -B ev2ahv_agent.py ...`; the validation runs again as root.
- **sudoers** (`/etc/sudoers.d/ev2ahv-agent`, 0440, checked with `visudo -cf`): that one command line for that one user, nothing else.
- Root is needed only for raw device reads and `FIFREEZE`. The alternative (`disk` group) would give write access to every disk, so it was rejected.
- The guest is never written by reads. `-B` stops Python from writing `.pyc` files (important while frozen).
- Unit tests: `tests/test_agent.py` (refusals, allowlist, gate, freeze order); installer paths in `tests/test_script_safety.py` style are listed in [script-safety.md](script-safety.md).

### Deployment and removal

`ev2ahv agent-install <plan>` (UI/runner action `agent-install`) uses the existing guest-prep access (`guest.user`, `guest.ssh_key`;
root or a sudo user) to copy `prep/agent-linux.sh`, the two files and the public key to `/root/ev2ahv/agent/` and runs
`agent-linux.sh install`. It creates the user, the files, the allowlist, the sudoers drop-in and `authorized_keys`, and nothing else.
`--dry-run` prints the changes. `ev2ahv agent-remove <plan>` removes exactly those objects (fixed paths, no variables reach `rm`).
Manual mode: copy the three files and run the script yourself. The bootstrap access is needed only for install and remove; the migration itself never uses it.

## 4. Impact on the guest

Seed and resync read the live disk, exactly like today (O_DIRECT, so the guest's page cache is not polluted).
Cost: one Python process per disk, reading sequentially, hashing and zero-checking 4 MiB chunks; roughly one core while it runs
at full speed, plus ssh encryption. Levers: `source.max_mbps` (per disk, applied in the agent), nice 10 and idle IO class
(always on). Measured numbers: [results.md](results.md) (D25 section). Unmeasured: a production database under load.

## 5. Consistency of the final sync

Seed and resyncs are crash-inconsistent by nature (blocks read at different moments), as today; only the **final** pass must be exact.
The guest's disks have to be quiet during it. Options, with the honest trade-offs:

| Mode | How | Result | Cost / risk |
|---|---|---|---|
| `final: freeze` (default, **verified on Linux**) | `quiesce`: `sync`, then `FIFREEZE` every filesystem on the plan's disks (deepest mount first), run the verified final sync on the frozen disks, check the guest stayed frozen, power the guest off while frozen | Filesystem-consistent and crash-consistent copy of one instant, journal clean (ext4 and XFS write a clean log on freeze). Applications see it as a power loss at that instant | Everything that writes blocks (the guest's own logging included) stalls during the final sync: the downtime equals the final sync, as with shutdown. Database in-memory state is not flushed: databases recover from their own log as after a crash. A frozen guest cannot shut down cleanly, so power is cut (the data is already on the staging disks) |
| `final: shutdown` (**designed**, code present, not run) | stop the guest cleanly via the power provider, then read the final pass from the everRun volumes (`source.agent.fallback`, a `direct` source, `disks[].fallback_path`) | Cleanest: applications shut down properly | Needs access to the nodes again, which is exactly what agent mode avoids. Meant as the opt-in fallback for sources where freezing is not acceptable and node access is |
| Read-only maintenance state (**not built**) | `mount -o remount,ro` | exact if it works | fails with open files, needs the guest to stop services; the freeze does the same job without that |
| Windows `VSS` (**designed**) | section 7 | application-consistent | not built |

How `freeze` stays safe:

1. All ssh channels share one connection opened **before** the freeze (`ControlMaster`), so no login (which writes `lastlog`/journal) is attempted on a frozen root filesystem.
2. A watchdog child (own session) thaws when the agent process dies by any means including SIGKILL (pipe EOF), when the connection drops (stdin EOF), or at `source.agent.freeze_timeout` (default 900 s). A crashed appliance cannot leave the guest frozen.
3. After the verified final passes the engine sends `status`; if the guest thawed meanwhile (timeout) the cutover fails and starts over: the copy is only accepted if frozen for the whole final sync. Passes are repeated until one sends nothing, which also proves no block changed while frozen.
4. State machine: `frozen_final` is recorded just before power-off. After a crash: guest off means the recorded final sync stands; guest running means the sync is void and the step restarts. Nothing is marked `synced` otherwise.

`freeze` needs a power provider (section 6) and, for command providers, an optional `stop_hard` command used while frozen.

## 6. Power provider

Sources are not necessarily on everRun. `source.power` accepts the existing command trio (`status`, `stop`, `start`, `stop_hard`) or
`provider: prism` with `vm: <name>`, which uses Prism (status, graceful `guest-shutdown` or `power-off` while frozen, `power-on` on rollback).
The VM name is added to the owned set only for that plan; `everrun-*` stays refused by Prism's guard. For an everRun source use the
existing everRun API commands (guest-side agent mode for an everRun VM talks to the DOH API for power, not to the nodes).

## 7. Windows (designed, not built)

Same shape; only the pieces below differ.

- **Agent**: a single PowerShell/.NET-free script or a tiny signed service is not needed: reading `\\.\PhysicalDriveN` needs a native read loop. Smallest option: the same Python agent (embeddable Python zip, about 10 MB, deployed to `C:\Program Files\ev2ahv-agent`) using `os.open` on `\\.\PhysicalDriveN` (`FILE_FLAG_NO_BUFFERING`).
- **Transport**: OpenSSH Server (a Windows feature) with the same restricted key and `ForceCommand`; or WinRM as the guest-prep scripts already use.
- **Consistency**: `VSS` snapshot (`Win32_ShadowCopy.Create`), expose the shadow device (`\\?\GLOBALROOT\Device\HarddiskVolumeShadowCopyN`), read volumes from the snapshot. This is application-consistent for VSS-aware writers (SQL, AD) and avoids a freeze. Complication: the engine reads **disks**, not volumes; reading a shadow volume gives a volume image, not a partitioned disk with boot structures. Two ways: (a) VSS only for the final pass, with the disk read under `Dismount`-free quiet (stop services), or (b) rebuild the disk layout from volume images. Needs a design decision and a lab; not attempted.
- **Least privilege**: a local `ev2ahv-agent` account in `Backup Operators` (read raw disks, create shadow copies) instead of Administrator.
- **Unknown**: whether raw `PhysicalDrive` reads of in-use system disks behave under NO_BUFFERING; boot-disk handling under VSS.

## 8. Plan example

```yaml
source:
  type: agent
  host: 10.12.136.188          # the guest
  max_mbps: 100
  agent: {final: freeze, freeze_timeout: 900, lease_days: 14}
  power: {provider: prism, vm: ev2ahv-agentsrc-1}
disks:
  - {name: boot, path: /dev/sda, size_bytes: 21474836480}
  - {name: data, path: /dev/sdb, size_bytes: 5368709120}
guest: {os: linux, address: 10.12.136.188, user: rocky, prep: none}   # used by agent-install only
```

Steps: `agent-install`, `prep-check`, `seed`, `resync` (repeat), `cutover`, optional `agent-remove` on the source (rollback keeps working until then).

## 9. Limits of the preview

Linux only. Not in the web wizard yet (plan YAML, CLI and runner actions work). Devices are named as the guest sees them; a rename
(`/dev/sdb` becoming `/dev/sdc`) after a reboot breaks the allowlist match, so reinstall or use `/dev/disk/by-id` paths (the allowlist compares real paths).
LVM spanning disks outside the plan is frozen as a whole. A guest swap partition on a plan disk is copied as is.
