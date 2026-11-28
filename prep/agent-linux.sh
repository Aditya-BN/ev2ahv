#!/bin/bash
# ev2ahv in-guest agent installer (Linux). Run as root. Idempotent.
#   agent-linux.sh install --pubkey-file F --disks /dev/a,/dev/b [--from IP] [--expire YYYYMMDD] [--src DIR]
#   agent-linux.sh remove
#   agent-linux.sh status
#   --dry-run  with install or remove: print what would change, change nothing
# Creates user ev2ahv-agent (no password, key only), /usr/local/lib/ev2ahv-agent, /etc/ev2ahv-agent/devices.allow,
# /etc/sudoers.d/ev2ahv-agent. Touches nothing else. Last output line: EV2AHV-JSON:{...}
set -u
export LC_ALL=C
USER_NAME=ev2ahv-agent
LIB=/usr/local/lib/ev2ahv-agent
ETC=/etc/ev2ahv-agent
SUDOERS=/etc/sudoers.d/ev2ahv-agent
HOME_DIR=/home/ev2ahv-agent
CMD=${1:-}; shift || true
PUB=""; DISKS=""; FROM=""; EXPIRE=""; SRC=${EV2AHV_AGENT_SRC:-/root/ev2ahv/agent}; DRY=false
while [ $# -gt 0 ]; do
  case "$1" in
    --pubkey-file) PUB=$2; shift ;; --disks) DISKS=$2; shift ;; --from) FROM=$2; shift ;;
    --expire) EXPIRE=$2; shift ;; --src) SRC=$2; shift ;; --dry-run) DRY=true ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac; shift
done
[ "$(id -u)" -eq 0 ] || { echo "Run as root."; exit 2; }
VENDOR=$(cat "${EV2AHV_DMI_VENDOR:-/sys/class/dmi/id/sys_vendor}" 2>/dev/null)
if [[ "$VENDOR" == *Nutanix* ]]; then echo "refusing: this guest is already on AHV"; exit 2; fi
do_() { if [ "$DRY" = true ]; then echo "[dry-run] $*"; else "$@"; fi; }
json() { printf 'EV2AHV-JSON:{"mode":"%s","installed":%s,"user":%s,"lib":%s,"allow":%s}\n' "$CMD" "$1" \
  "$([ -n "$(id -u $USER_NAME 2>/dev/null)" ] && echo true || echo false)" "$([ -f $LIB/ev2ahv_agent.py ] && echo true || echo false)" \
  "$([ -s $ETC/devices.allow ] && echo true || echo false)"; }
case "$CMD" in
  status) json "$([ -f $SUDOERS ] && echo true || echo false)"; exit 0 ;;
  install)
    [ -f "$PUB" ] || { echo "--pubkey-file is required"; exit 2; }
    [[ "$DISKS" =~ ^/dev/[A-Za-z0-9/_.:-]+(,/dev/[A-Za-z0-9/_.:-]+)*$ ]] || { echo "--disks must be a comma list of /dev paths"; exit 2; }
    [ -z "$EXPIRE" ] || [[ "$EXPIRE" =~ ^[0-9]{8}$ ]] || { echo "--expire must be YYYYMMDD"; exit 2; }
    [ -z "$FROM" ] || [[ "$FROM" =~ ^[0-9A-Za-z.:,/*-]+$ ]] || { echo "bad --from"; exit 2; }
    for f in ev2ahv_agent.py ev2ahv_helper.py; do [ -f "$SRC/$f" ] || { echo "missing $SRC/$f"; exit 2; }; done
    PY=/usr/bin/python3; [ -x $PY ] || { echo "no $PY"; exit 2; }
    IFS=, read -r -a DEVS <<< "$DISKS"
    for d in "${DEVS[@]}"; do [ -b "$d" ] || { echo "$d is not a block device"; exit 2; }; done
    id "$USER_NAME" >/dev/null 2>&1 || do_ useradd --system --create-home --home-dir "$HOME_DIR" --shell /bin/bash "$USER_NAME"
    do_ install -d -m 0755 -o root -g root "$LIB" "$ETC"
    do_ install -m 0755 -o root -g root "$SRC/ev2ahv_agent.py" "$LIB/ev2ahv_agent.py"
    do_ install -m 0644 -o root -g root "$SRC/ev2ahv_helper.py" "$LIB/ev2ahv_helper.py"
    if [ "$DRY" != true ]; then
      { echo "# disks the ev2ahv agent may read (written by agent-linux.sh install)"; printf '%s\n' "${DEVS[@]}"; } > "$ETC/devices.allow.tmp"
      chmod 0644 "$ETC/devices.allow.tmp"; mv -f "$ETC/devices.allow.tmp" "$ETC/devices.allow"
      printf '%s ALL=(root) NOPASSWD: %s -I -B %s *\nDefaults:%s !requiretty, !lecture, !mail_always\n' "$USER_NAME" "$PY" "$LIB/ev2ahv_agent.py" "$USER_NAME" > "$SUDOERS.tmp"
      chmod 0440 "$SUDOERS.tmp"
      if command -v visudo >/dev/null && ! visudo -cf "$SUDOERS.tmp" >/dev/null; then rm -f "$SUDOERS.tmp"; echo "sudoers check failed"; exit 1; fi
      mv -f "$SUDOERS.tmp" "$SUDOERS"
      opts="restrict"; [ -n "$FROM" ] && opts="$opts,from=\"$FROM\""; [ -n "$EXPIRE" ] && opts="$opts,expiry-time=\"$EXPIRE\""
      install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" "$HOME_DIR/.ssh"
      key=$(head -1 "$PUB")
      printf '%s,command="%s -I -B %s gate" %s\n' "$opts" "$PY" "$LIB/ev2ahv_agent.py" "$key" > "$HOME_DIR/.ssh/authorized_keys"
      chown "$USER_NAME:$USER_NAME" "$HOME_DIR/.ssh/authorized_keys"; chmod 0600 "$HOME_DIR/.ssh/authorized_keys"
      command -v restorecon >/dev/null && restorecon -R "$HOME_DIR" "$LIB" "$ETC" "$SUDOERS" 2>/dev/null
      echo "[CHG ] agent installed: user $USER_NAME, $LIB, $ETC/devices.allow ($DISKS), $SUDOERS"
    else
      echo "[dry-run] would write $ETC/devices.allow ($DISKS), $SUDOERS, authorized_keys for $USER_NAME (restrict, from=${FROM:-any}, expiry=${EXPIRE:-none})"
    fi
    json true ;;
  remove)
    # constants only: no variable ever reaches rm outside these fixed trees
    [ "$DRY" = true ] && { echo "[dry-run] would remove user $USER_NAME, $HOME_DIR, $LIB, $ETC, $SUDOERS"; json false; exit 0; }
    rm -f -- "$SUDOERS"
    rm -f -- /usr/local/lib/ev2ahv-agent/ev2ahv_agent.py /usr/local/lib/ev2ahv-agent/ev2ahv_helper.py
    rm -rf -- /usr/local/lib/ev2ahv-agent/__pycache__
    rmdir /usr/local/lib/ev2ahv-agent 2>/dev/null
    rm -f -- /etc/ev2ahv-agent/devices.allow; rmdir /etc/ev2ahv-agent 2>/dev/null
    if id "$USER_NAME" >/dev/null 2>&1; then pkill -u "$USER_NAME" 2>/dev/null; userdel -r "$USER_NAME" 2>/dev/null; fi
    echo "[CHG ] agent removed"; json false ;;
  *) echo "usage: $0 install|remove|status"; exit 2 ;;
esac
