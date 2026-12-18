#!/bin/bash
# Install or update GRIP CCTV's receiver and dead-man on a Linux server (docs/cctv.md, "The VPS").
#
#   sudo bash scripts/install-cctv-vault.sh --upload-key "ssh-ed25519 AAAA... grip-cctv-upload" --slack-user U0EXAMPLE01
#       [--discord-channel 123456789] [--credentials ~/.grip/.grip-channel.env] [--dry-run]
#
# The upload key is the public half that `grip-cctv keygen` prints on the Mac. It creates:
#   - gripcctv: the upload account. sftp only, chrooted to /srv/gripcctv, no shell, no forwarding,
#     and its key line starts with `restrict`. It can write to incoming/ and read receipts/, nothing else.
#   - grip-cctv-sshd: a separate sshd on port 2222 for that one account (config/cctv-sshd.conf), tested
#     with `sshd -t` before every start. Not a drop-in for the main sshd: Tailscale SSH answers port 22
#     on the tailnet address and never reads sshd_config, so a drop-in confines nothing there.
#   - grip-cctv-watch: the unprivileged account that runs the receiver and dead-man every 15 seconds.
#     It moves uploads into /var/lib/grip-cctv/store, which the upload account cannot reach, so a stolen
#     Mac's upload key cannot delete footage that has already arrived.
# Run it again to update the program or the key. It never deletes footage. --dry-run prints the plan.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
upload=gripcctv
watch=grip-cctv-watch
chroot=/srv/gripcctv
data=/var/lib/grip-cctv
etc=/etc/grip-cctv
keys=/etc/ssh/grip-cctv-authorized_keys
dropin=/etc/ssh/sshd_config.d/50-grip-cctv.conf
credentials=~/.grip/.grip-channel.env
upload_key="" slack_user="" discord_channel="" dry=0

while [ $# -gt 0 ]
do
  case "$1" in
    --upload-key) upload_key=$2; shift 2 ;;
    --slack-user) slack_user=$2; shift 2 ;;
    --discord-channel) discord_channel=$2; shift 2 ;;
    --credentials) credentials=$2; shift 2 ;;
    --dry-run) dry=1; shift ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

case "$upload_key" in
  ssh-ed25519\ *|"") ;;
  *) echo "--upload-key must be one ssh-ed25519 public key line (from grip-cctv keygen)" >&2; exit 2 ;;
esac
case "$slack_user" in
  U[A-Z0-9]*|"") ;;
  *) echo "--slack-user must be a Slack user ID such as U0EXAMPLE01" >&2; exit 2 ;;
esac
case "$discord_channel" in
  *[!0-9]*) echo "--discord-channel must be a number" >&2; exit 2 ;;
esac

if [ "$dry" = 1 ]
then
  echo "plan: accounts $upload (sftp only, chroot $chroot) and $watch (runs the dead-man)"
  echo "plan: folders $chroot/incoming, $chroot/receipts, $data/store, $data/state"
  echo "plan: upload sshd grip-cctv-sshd on port 2222 ($etc/sshd_config, tested with sshd -t); key file $keys"
  echo "plan: remove the main sshd drop-in $dropin if an earlier version left it"
  echo "plan: program /usr/local/sbin/grip-cctv-deadman; config $etc/deadman.json; timer grip-cctv-notifier.timer"
  exit 0
fi

if [ "$(id -u)" != 0 ]
then
  echo "Run this as root: it creates accounts, an sshd setting and a system timer." >&2
  exit 2
fi
for tool in python3 sshd systemctl curl install
do
  command -v "$tool" > /dev/null || { echo "This server has no $tool." >&2; exit 2; }
done
if [ ! -e "$keys" ] && [ -z "$upload_key" ]
then
  echo "First install needs --upload-key (run grip-cctv keygen on the Mac)." >&2
  exit 2
fi
if [ ! -e "$etc/deadman.json" ] && [ -z "$slack_user" ]
then
  echo "First install needs --slack-user, the Slack ID the dead-man messages." >&2
  exit 2
fi

getent group "$upload" > /dev/null || groupadd --system "$upload"
if ! id "$upload" > /dev/null 2>&1
then
  useradd --system --gid "$upload" --home-dir / --no-create-home --shell /usr/sbin/nologin \
    --comment "GRIP CCTV upload (sftp only)" "$upload"
  passwd --lock "$upload" > /dev/null
fi
if ! id "$watch" > /dev/null 2>&1
then
  useradd --system --user-group --groups "$upload" --home-dir "$data" --no-create-home \
    --shell /usr/sbin/nologin --comment "GRIP CCTV receiver and dead-man" "$watch"
fi
usermod --append --groups "$upload" "$watch"

install -d -m 0755 -o root -g root "$chroot"
install -d -m 2770 -o "$upload" -g "$upload" "$chroot/incoming"
install -d -m 2750 -o "$watch" -g "$upload" "$chroot/receipts"
install -d -m 0700 -o "$watch" -g "$watch" "$data" "$data/store" "$data/state"
install -d -m 0755 -o root -g root "$etc"

if [ -n "$upload_key" ]
then
  printf 'restrict %s\n' "$upload_key" > "$keys.tmp"
  chmod 0644 "$keys.tmp"
  mv "$keys.tmp" "$keys"
fi

# An earlier version added a drop-in to the main sshd. It confined nothing (see above), so it goes,
# and the main sshd is checked before it reloads; if the check fails the drop-in is put back.
if [ -e "$dropin" ]
then
  mv "$dropin" "$dropin.removed"
  if sshd -t
  then
    rm -f "$dropin.removed"
    systemctl reload ssh 2> /dev/null || systemctl reload sshd
  else
    mv "$dropin.removed" "$dropin"
    echo "the main sshd failed its check without the old drop-in, so it was left in place" >&2
  fi
fi

install -m 0644 -o root -g root "$here/config/cctv-sshd.conf" "$etc/sshd_config.new"
if ! sshd -t -f "$etc/sshd_config.new"
then
  rm -f "$etc/sshd_config.new"
  echo "the upload sshd's configuration failed sshd -t; nothing was changed" >&2
  exit 1
fi
mv "$etc/sshd_config.new" "$etc/sshd_config"
install -m 0644 -o root -g root "$here/config/cctv-sshd.service" /etc/systemd/system/grip-cctv-sshd.service

install -m 0755 -o root -g root "$here/lib/cctv/deadman.py" /usr/local/sbin/grip-cctv-deadman
if [ ! -e "$etc/deadman.json" ] || [ -n "$slack_user$discord_channel" ]
then
  python3 -I - "$etc/deadman.json" "$chroot" "$data" "$slack_user" "$discord_channel" <<'PY'
import json, sys
from pathlib import Path
path, chroot, data, slack, discord = sys.argv[1:6]
old = json.loads(Path(path).read_text()) if Path(path).exists() else {}
new = {"incoming": f"{chroot}/incoming", "receipts": f"{chroot}/receipts", "store": f"{data}/store",
       "state": f"{data}/state", "stale_seconds": 90, "keep_days": 14, "keep_gb": 250}
new.update({k: v for k, v in old.items() if k not in new})
if slack:
    new["slack_user"] = slack
if discord:
    new["discord_channel"] = discord
Path(path).write_text(json.dumps(new, indent=1) + "\n")
PY
  chmod 0644 "$etc/deadman.json"
fi

sed "s|__CREDENTIALS__|$credentials|" "$here/config/cctv-notifier.service" > /etc/systemd/system/grip-cctv-notifier.service
install -m 0644 -o root -g root "$here/config/cctv-notifier.timer" /etc/systemd/system/grip-cctv-notifier.timer
chmod 0644 /etc/systemd/system/grip-cctv-notifier.service
systemctl daemon-reload
systemctl enable grip-cctv-sshd.service > /dev/null
systemctl reload-or-restart grip-cctv-sshd.service
systemctl enable --now grip-cctv-notifier.timer > /dev/null
systemctl start grip-cctv-notifier.service
/usr/local/sbin/grip-cctv-deadman status --config "$etc/deadman.json" || true
echo "installed: uploads go to port 2222 (systemctl status grip-cctv-sshd); the receiver and dead-man run every 15 seconds (systemctl list-timers grip-cctv-notifier.timer)"
