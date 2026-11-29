# Snapshot-export source mode (D27, preview)

Status: **designed and implemented behind a feature flag, default off. Unit-tested with fake transports only. Never run on a real everRun system.** avcli create/delete flags and the OVF disk order are unverified until the lab test (T16 in BACKLOG).

Why: it uses only what Stratus documents for getting data out of a running VM (snapshot, then `vm-snapshot-export`), with no root SSH disk reads and no QEMU monitor commands.

## How it works

1. Seed: the engine runs `avcli vm-snapshot-create` and `avcli vm-snapshot-export --wait --format vhdx --path <dir> <snapshot>` on a node, as the SSH account of the environment (avcli gets the everRun user and password; the password is sent on stdin, but it is briefly visible in the node's process list as an avcli argument, a limit of avcli).
2. The export goes to a directory on an NFS/CIFS share that the **node** has mounted. The **appliance** reads the same share (the share can be hosted by the appliance, or be a customer NFS server; the appliance does not export NFS itself yet, set it up with `/etc/exports`, `no_root_squash` or a matching uid, because the everRun service writes as root).
3. When the OVF appears the export is complete (Stratus). The engine reads its disk list, checks the count and each virtual size against the plan, converts each VHD/VHDX to raw with `qemu-img` in the appliance workdir, and runs the normal chunked sync into the AHV staging disks. The everRun snapshot is deleted right after the export.
4. No scheduled resyncs: a resync would be another full export. (`source.export.allow_resync: true` enables it; each one costs a full read, NFS write and conversion.)
5. Cutover: shut the VM down, take a **second snapshot and export of the stopped VM**, sync from it (this is the final sync, verified as usual), create and start the AHV VM.

## Compared with the current direct mode

| | Direct mode (default) | Snapshot-export (preview) |
|---|---|---|
| How data leaves everRun | Root (or sudo allowlist) reads the live volume files on the node, O_DIRECT | everRun snapshot, then everRun's own export to a share |
| Stratus-documented path | No (gray area) | Yes (snapshot, vm-snapshot-export) |
| Seed consistency | Crash-consistent, read while the guest runs | Crash-consistent snapshot (app-consistent only with the QEMU guest agent) |
| Resyncs | Cheap: hashes, only changed chunks move; optional CBT | Not possible from a snapshot; each is a full export. Disabled by default |
| Downtime at cutover | Shutdown plus a delta final sync (seconds to minutes) | Shutdown plus a **full export of the stopped VM**, conversion, and a full diff pass: roughly the time of a full copy per disk. Plan for hours on large disks |
| Extra space | Staging disk on AHV only | Share: one export (full size, thin); appliance workdir: one raw copy per disk; plus AHV staging |
| Load on everRun | Read I/O on the node during passes | Export I/O and snapshot overhead on the pair; snapshot create converts RAW volumes to QCOW2, irreversibly |
| Root on the node | Yes, or the least-privilege account | Not for data; an everRun admin login for avcli |
| UEFI guests | Works (disks are plain files) | **Snapshots are not possible for UEFI-boot VMs** per everRun GUI docs: the mode is refused/unusable for them (to be confirmed in the lab) |
| Windows | Sysprep not needed | Stratus export notes mention Sysprep for VM export; snapshot export is not documented to need it (unverified) |

## Warnings to read before enabling

- **Creating an everRun snapshot converts any RAW volume of that VM to QCOW2, and it cannot be converted back** (Stratus, Managing Snapshots). Disk files, performance and this tool's own direct mode change for that VM afterwards (direct mode refuses non-raw disks). Do this only on VMs where that is acceptable. No such snapshot was created in the lab while building this.
- A failover of the pair during snapshot or export fails the operation (Stratus). The engine reports the failure and a rerun starts a new export.
- A leftover everRun snapshot costs space; the engine deletes its own, and logs if it could not.

## Enabling it (preview)

1. Appliance setting `feature_snapshot_export: true` (PUT /api/v2/settings; logged as a warning event) and `snapshot_export: {node_path, appliance_path, format}` (the share as the node and the appliance see it).
2. Per VM setting `source_mode: snapshot_export` through the plan API. There is no wizard control yet.
3. Plan file equivalent: `source: {type: snapshot_export, preview: true, vm, host, user, everrun_user, export: {node_path, appliance_path, format: vhdx}}`.

Selection of the REST API (port 8888): the research did not verify that it covers snapshot create or export, so the implemented path is avcli over SSH. Switch to REST if the lab shows it does (BACKLOG).
