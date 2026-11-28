# Least-privilege everRun host account (D27)

Status: implemented and unit-tested (command construction, allowlist match, helper confinement). **Not yet run against a real everRun node.**

By default ev2ahv logs in to the everRun nodes as root. This option replaces that with a normal account, e.g. `ev2ahv`, that can do only two things through `sudo -n`:

1. read-only libvirt: `virsh -r list --all --name`, `virsh -r domstate <vm>`, `virsh -r dumpxml <vm>`;
2. the ev2ahv helper's read-only operations (`caps`, `size`, `hash`, `read`) on a file below the everRun volume path (default `/mnt/everrun`).

The engine never uses `sudo sh -c`. Every privileged command is the exact argv listed in the sudoers file, so a command the file does not list simply fails. Nothing is written on the node and no file is copied there per run (root mode copies the helper to `/tmp` and removes it afterwards).

Deviation from "helper tmp file under the user's home": sudo must never run a file the unprivileged account can edit (that would be root for that account). So the helper is installed **once, root-owned**, at `/usr/local/libexec/ev2ahv/ev2ahv_helper.py`, by an administrator. The setup step checks its sha256.

## Setup (once per node, as root)

Open the everRun environment, **Environment details**, **Least-privilege setup**, choose the account name, **Generate**. The dialog shows the exact commands and sudoers file for your storage path, and a download link for `ev2ahv_helper.py`. Copy the helper to the node, run the commands. For the default `ev2ahv` account and `/mnt/everrun` they do this:

    useradd -m -s /bin/bash ev2ahv            # if the account does not exist; add the appliance public key (Health page)
    install -d -o root -g root -m 0755 /usr/local/libexec/ev2ahv
    install -o root -g root -m 0755 ev2ahv_helper.py /usr/local/libexec/ev2ahv/ev2ahv_helper.py
    echo /mnt/everrun > /usr/local/libexec/ev2ahv/allowed-prefix
    # /etc/sudoers.d/ev2ahv, installed only if visudo accepts it:
    Cmnd_Alias EV2AHV_READ = \
        /usr/bin/virsh -r list --all --name,\
        /usr/bin/virsh -r domstate *,\
        /usr/bin/virsh -r dumpxml *,\
        /usr/bin/python3 -I /usr/local/libexec/ev2ahv/ev2ahv_helper.py caps,\
        /usr/bin/python3 -I /usr/local/libexec/ev2ahv/ev2ahv_helper.py size /mnt/everrun/*,\
        /usr/bin/python3 -I /usr/local/libexec/ev2ahv/ev2ahv_helper.py hash /mnt/everrun/*,\
        /usr/bin/python3 -I /usr/local/libexec/ev2ahv/ev2ahv_helper.py read /mnt/everrun/*
    ev2ahv ALL=(root) NOPASSWD: EV2AHV_READ

Then set **Node SSH user** to `ev2ahv` on the environment. Validation runs the read-only `virsh` and the helper's `caps` on every node and names the node that fails.

## Limits, said plainly

- sudoers `*` matches anything, including spaces and `..`. That is why the installed helper reads `allowed-prefix` (root-owned) and refuses any path whose resolved real path is outside it, and refuses `write` altogether. The sudoers file alone is not the boundary for the path.
- `virsh -r domstate *` lets the account pass extra arguments to those read-only subcommands; libvirt's read-only connection still refuses any change.
- The account can read every guest's disk file under the storage path. That is the point of the tool and it is the same data root could read.
- Needs `/usr/bin/python3` (3.6 or newer) and `/usr/bin/virsh` on the node. Everrun 8.x (Ubuntu) has both; check 7.x (CentOS 7 may lack python3).
- Changed-block tracking needs QEMU monitor commands and is **refused** in this mode (plan validation fails).
- The root-owned helper must be updated by an administrator when ev2ahv's helper changes; the setup dialog shows the current sha256.
- Stratus has not confirmed that even this is inside its support terms; see the questions in docs/research/stratus-support.md.
