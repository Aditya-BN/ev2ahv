# ev2ahv runbook

Times in logs are UTC. Schedule people in WIB (UTC+7).

## 1. Before the window

1. Confirm the writer is up: `ev2ahv-writer`, 10.12.136.211, with free capacity in the target container.
2. For an everRun guest, `bin/ev2ahv discover <vm> --nodes <node1>,<node2> --target-name ev2ahv-<vm> --out plans/<vm>.yaml`
   writes the plan: disks, sizes, MACs, firmware, vCPU and RAM.
3. Prepare the guest (section 1b), then `bin/ev2ahv prep-check <plan>` must show no FAIL.

## 1b. Guest prep (Move-like)

Add a `guest` block to the plan. Run everything through `bin/ev2ahv`, which uses the project venv
(pywinrm is needed for Windows):

    guest:
      os: windows                 # or linux
      prep: auto                  # auto | manual | none
      address: 10.12.136.161      # the source guest, reachable from the bastion
      user: Administrator         # root for Linux (ssh key ~/.config/ev2ahv/id_ed25519)
      password_env: EV2AHV_WIN_PASS
      password_file: ~/.config/ev2ahv/win.env   # 0600, KEY=VALUE or a single line
      virtio_iso: ~/ev2ahv-media/fedora/virtio-win.iso   # Windows auto: drivers are copied in over WinRM
      ngt: false

- `bin/ev2ahv guest-prep <plan>`: **auto** uploads and runs the prep script over WinRM or ssh.
  **manual** writes the script and `INSTRUCTIONS.md` under `~/.local/share/ev2ahv/<plan>/guest-prep/`
  and runs nothing. Passwords never go into the plan, logs or state.
- `bin/ev2ahv prep-check <plan>` grades every item PASS, WARN or FAIL. In manual mode it only reads
  `prep.json` from the guest, or from `guest.prep_json_file` if the bastion cannot reach the guest.
- **Cutover refuses to start on any FAIL**, before touching the source. `--force` overrides it.
- After cutover: `bin/ev2ahv guest-cleanup <plan>` removes ghost NICs and Stratus software (Windows),
  or Stratus packages and rebuilds the initramfs (Linux).
- Windows guests that only use virtio-blk get a FAIL for `disk_bus: scsi`. Use `pci`.

## 2. Seed and resync (VM keeps running)

    python3 -m ev2ahv seed <plan>
    python3 -m ev2ahv resync <plan>

An interrupted step continues from its last committed chunk when rerun. Resync until the amount
sent is small. Set `source.max_mbps` to protect the source node.

## 3. Cutover (downtime starts)

    python3 -m ev2ahv cutover <plan>

Seeds run one at a time (a VM that waits shows "waiting for another seed"); resyncs, cutovers and rollbacks never wait for
a seed. The Health page lists disks on the appliance that no plan knows; nothing removes those by itself.

Order: prep-check gate, stop source, verified final sync until both sides hash the same, offline staging
disks, create the AHV VM from clones, confirm the source is off, power on, verify. The source MAC is kept
by default, so the AHV VM is never powered on while the source might be running. If it fails, fix the
cause and rerun: finished steps are skipped. Without `source.power` commands, stop the VM yourself and pass
`--source-already-stopped`.

**Plan the window from disk size.** The final sync re-reads every chunk on both sides once, at about
110 MiB/s here. Measured: Rocky 30 GiB about 7.5 min downtime, Windows 70 GiB about 20 min. See
docs/results.md.

## 4. After cutover

- Check the app, disks, IP and services.
- Run `bin/ev2ahv guest-cleanup <plan>` (Windows: ghost NICs, Stratus software, optional NGT;
  Linux: Stratus packages, initramfs rebuild).
- If the guest uses `bus=pci`, plan the conversion to SCSI.

## 5. Rollback

    python3 -m ev2ahv rollback <plan>

Powers off the AHV VM, waits until Prism reports it OFF, then starts the source. Nothing is deleted.
everRun starts a stopped VM only with a valid license. Without one, rollback stops before it touches the AHV VM, and
prep-check shows "everRun license" as FAIL, which blocks cutover (WARN when a rollback leaves the source off).
**Data written on AHV after cutover is not copied back.** To try again:

    python3 -m ev2ahv discard-target <plan>
    python3 -m ev2ahv resync <plan>
    python3 -m ev2ahv cutover <plan>

## 6. Cleanup

    python3 -m ev2ahv cleanup <plan>                  # staging disks only
    python3 -m ev2ahv cleanup --delete-target <plan>  # also the migrated VM

The source is never touched. Keep staging disks until you no longer need a quick retry.

## 7. Backups and throttling (D15, T13)

Measured 2026-11-27 on `ev2ahv-src-win22` (Windows Server 2022 HA, node1, 8 vCPU / 31 GiB node, boot disk on `sdb`). The
engine's own reader (`DirectBlockReader`, hash only, no writes anywhere) read the 60 GiB boot disk from the start for 30 s
at each `source.max_mbps`, while the node and the guest were sampled once per second (iostat on `sdb`, mpstat; a
4 KiB write-through probe in the guest over WinRM; ping to the guest).

| max_mbps | Read speed | sdb read await (avg / max) | sdb %util | Node CPU busy | Guest 4 KiB write (avg / p95 ms) |
| --- | --- | --- | --- | --- | --- |
| none (no reader) | 0 | 2.0 / 5.0 ms | 3.9 | 60.6 % | 480 / 1485 |
| unlimited | 132 MiB/s | 5.1 / 7.0 ms | 24.2 | 74.3 % | 417 / 966 |
| 200 | 130 MiB/s | 5.3 / 10.1 ms | 24.2 | 74.3 % | 457 / 1103 |
| 100 | 113 MiB/s | 5.6 / 11.5 ms | 22.6 | 70.3 % | 384 / 896 |
| 50 | 63 MiB/s | 5.6 / 9.1 ms | 13.3 | 66.0 % | 423 / 1337 |

How to read it: the node disk is not the limit (one reader saturates around 130 MiB/s and 24 % util, so 200 does nothing
more than unlimited). A reader costs about 1.1 cores of the node's 8 (qemu-unity for the guest already used about 60 %),
and adds about 3 ms read latency on the disk. The guest's write latency was already poor and noisy without any load (the
lab guest is slow, ping 100-200 ms average) and shows **no change attributable to the reader**; with one 30 s sample per
row, differences below roughly 2x are within the noise. Not measured: several disks or VMs at once, a production workload,
an in-guest backup agent, an everRun snapshot, a Stratus backup.

**Recommended default: `source.max_mbps: 100`** (about 90 % of unlimited speed with the lowest observed latency spike, one
core, ~23 % disk utilisation). Use 50 when the guest is latency-sensitive or the node is busy, and plan the seed from that
speed (60 GiB allocated: about 10 min at 100 MiB/s). Hash-only resyncs read the same amount, so `sync.cbt: auto`
(docs/cbt.md, experimental) cuts the load of a resync as well as its time.

The console applies this default (D28): with no Bandwidth policy a seed or resync reads at 100 MiB/s. Policies (schedule,
per environment or global, 0 = unlimited) and a plan override (`schedule.max_mbps`) replace it; the engine re-reads the
limit from `<plan dir>/<vm>.rate` about every second between batches, so a schedule change applies mid-pass (server/ev2ahv_server/bandwidth.py).

### In-guest backup during a seed or resync (D15 b/c/d, measured 2026-11-28, appliance-3 0.3.9, win22 on everRun)

Windows Server Backup (built-in, VSS, `Install-WindowsFeature Windows-Server-Backup`, 558 s to install on this slow guest) backed up
C: and F: (about 20 GB used) with `wbadmin start backup -backupTarget:V: -include:C:,F: -quiet`. The target V: was an expandable
VHDX that lives on C: (the guest has no other disk). Guest latency from `typeperf` on `\PhysicalDisk(*)`, node from
`iostat -x sdb` and `mpstat` on the active everRun node (read-only, 1 s). The appliance fixes `source.max_mbps` at 100, so only
100 was measured here; **unlimited was not measured** (it needs root on the appliance; the reader-only table above has 132 vs 113 MiB/s).
The lab guest is slow and noisy: the same idle resync took 186 s at first and 334 s later in the night, so compare only within a row group.

| Run | wbadmin | ev2ahv resync | Guest C: read / write latency (avg ms, p95) | Node sdb read | Node CPU busy |
| --- | --- | --- | --- | --- | --- |
| Idle, nothing running (120 s) | - | - | 16.7 / 70.8 (27 / 382) | 1.8 MiB/s, await 4.3 ms, util 12.9 % | 73.7 % |
| Resync only (3 s start, 261 s window) | - | **186 s**, sent 0.45 GB | 17.2 / 201 (27 / 384) | 66 MiB/s over the window, await 4.8 ms (max 14.8), util 21.6 % | 79.8 % |
| Backup only, plan paused | OK, **2085 s** (34.7 min) | - | 28.0 / 49.4 (49 / 91) | 5.9 MiB/s, await 3.3 ms, util 15.7 % | 69.9 % |
| Backup, resync started 100 s in | OK, **2181 s** | **1211 s**, sent **22.1 GB** | 35.4 / 80.9 (71 / 200) | 31.8 MiB/s, await 6.1 ms (max 196), util 23.7 % (max 80) | 79.0 % |
| Backup, resync by schedule 13 min in (first try) | OK, 1845 s | 568 s, sent 9.6 GB | 34.5 / 77.3 | 19.2 MiB/s, await 4.2 ms | 78.4 % |

What it shows:
- **Both succeeded every time**: the backup finished OK with and without ev2ahv running (the backup 4.6 % longer with it), and ev2ahv
  finished and verified at cutover. ev2ahv takes no snapshot and no VSS, so the two do not touch each other's state.
- **VSS stayed stable**: `vssadmin list writers` showed all 9 writers Stable before and after every run; during a backup 5 of 9 sat in
  "Waiting for completion" (the normal state while the snapshot exists) with "No error", and went back to Stable (0 of 9 unstable) when it ended.
- **The real cost is the data the backup writes, not the reading.** A full backup wrote about 20 GB into the target, which sat on a
  guest disk ev2ahv replicates, so the resync had to send 22.1 GB (1211 s, 6.5x the idle 186 s). Put the backup target on a different
  disk that is not in the plan (or a network share), or exclude it by not migrating that disk, and the resync stays near its idle time.
- Node impact of the extra read is small and short: sdb read await 3 to 6 ms (max 196 ms in one second), CPU 70 to 79 % busy of the
  node's 8 cores, of which the reader is about 1 core (see the table above). Guest read latency on C: doubled while the backup
  read it (28 to 35 ms against 17 ms); write latency was noisy (idle runs alone ranged 71 to 201 ms), so no conclusion on writes.
- A backup that ran into `wbadmin delete backup -keepVersions:0` just before it failed on C: ("A device which does not exist was
  specified"); a fresh target volume per run fixed it. That is a Windows Server Backup behaviour, not ev2ahv.

**CBT and QEMU-level backup tools.** `wbadmin` and every in-guest agent run inside Windows and never touch QEMU, so they cannot clash with
the D5 dirty bitmaps. A QEMU-level tool (a backup that adds its own bitmaps or checkpoints through `virsh` or QMP, or a block
job / mirror on the same disk) could: the bitmaps ev2ahv adds are named `ev2ahv-cbt-N` and live only in the running QEMU, and a
foreign job that rotates, clears or merges bitmaps on the same node, or a failover, forces ev2ahv back to a full pass (see docs/cbt.md,
"Open risk on everRun" and "On everRun": no block job, mirror or bitmap existed before ev2ahv). They have not been run together here, so
keep `sync.cbt: off` on a guest that such a tool backs up.

**everRun snapshot during a resync: not possible in this lab.** `avcli vm-snapshot-create` exists (`vm-snapshot-info`,
`vm-snapshot-delete`, `vm-snapshot-export` too), but for `ev2ahv-src-win22` with all volumes everRun answered
`CANNOT_SNAPSHOT_INSUFFICIENT_FREE_SPACE` (storage group 160.6 of 298 GiB used, LVM free 137 GiB on the node). Snapshotting only the 10 GiB
data volume was not achieved (the `--volumes` option swallowed the VM argument in three syntaxes, so it was stopped). No snapshot
was created, nothing to delete, the resync running at that moment finished normally. So what ev2ahv reads while a snapshot exists (the
active layer or the frozen file) and whether the data stays correct is **still unverified**; free more storage or test on a smaller guest.

**After cutover.** With `final_verify: sample` (plan setting, default for Windows stays full) the cutover took downtime **589.7 s**
(final sync 400.8 s, PCI to SCSI conversion 68.9 s, last resync 350.7 s) against 877.2 s with `full` (T4) and 1,835.8 s for the D9 direct-SCSI attempt.
On AHV: platform Nutanix AHV, 10.12.136.161 answers, 3389 and 5985 open, F: 400 of 400 and C: 399 of 399 files match. The everRun-side backup
job of the source necessarily fails afterwards (the VM is stopped). WSB on the AHV copy (fresh target VHDX, same C: + F:): **OK in 387 s** (the everRun-side run took 2085 s; the AHV storage is much faster than the nested everRun node), all 9 VSS writers Stable afterwards, guest C: read 6.5 ms / write 22.9 ms avg. It was a full backup because the target was new; whether an existing agent job asks for a full backup after disk IDs change was not tested.

**Recommended procedure**
1. Keep `source.max_mbps: 100` (50 for a latency-sensitive guest). Prefer to schedule backups and ev2ahv seeds/resyncs apart; they work together, but not for free.
2. If they overlap: send the backup to a disk or share outside the plan; expect the guest's read latency to double and a resync to read slower.
3. Before cutover: no backup running (VSS in progress delays the source shutdown and slows the final sync). Check `vssadmin list writers` is all Stable.
4. Cutover, then run one backup on AHV; the agent will take a full backup because the disks and their IDs changed.
5. Not measured and still open: unlimited `max_mbps`, a production workload, a Stratus-side backup or snapshot, two VMs at once (T13/T9: skipped, the Rocky pair belongs to a colleague).


## Troubleshooting

| Symptom | Cause and action |
|---|---|
| `cannot identify staging device safely` | Another disk changed on the writer during hot-add. Retry with nothing else attaching |
| `VM ... already exists and holds older data` | Earlier attempt. Run `discard-target` |
| `still differing after 5 verified passes` | The source is still writing. Confirm it is really off |
| `VMM-10000` on create | The real error is in the v3 subtask. ev2ahv includes it in the message |
| Windows `INACCESSIBLE_BOOT_DEVICE` | No boot-start driver for that bus. Roll back, install VirtIO, or use `disk_bus: pci` |
| Data disks offline on Windows | SAN policy. Run `guest-prep` before cutover. The startup task also brings disks online |

**Do not reboot the writer while staging disks are attached** if they could share a filesystem
UUID with its own root disk, as a Rocky cloud image source does.
