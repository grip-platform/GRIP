#!/bin/bash
# Install or update the off-machine backup's vault on a Linux server (docs/offsite-vault.md).
#
#   sudo bash scripts/install-offsite-vault.sh            from a GRIP checkout on the server, or a copy of these files
#
# It creates the delivery account (gripbackup, which runs nothing else), the vault and its state folder, installs the
# program as a root-owned file, and starts the timer. Run it again to update the program. It never changes what the
# vault or the delivery folder holds, and never removes anything. The signers file starts empty: until a public key is
# added there (docs/offsite-vault.md, "Who may sign"), every run reports that the vault protects nothing.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
account=gripbackup
delivery=/srv/gripbackup
vault=/var/backups/grip-vault
state=/var/lib/grip-offsite-vault
config=/etc/grip-offsite-vault.json
signers=/etc/grip-offsite-vault.signers

if [ "$(id -u)" != 0 ]
then
  echo "Run this as root: it installs a root-owned program and a system service." >&2
  exit 2
fi
for tool in python3 ssh-keygen chattr systemctl
do
  command -v "$tool" > /dev/null || { echo "This server has no $tool, which the vault needs." >&2; exit 2; }
done

if ! id "$account" > /dev/null 2>&1
then
  useradd --create-home --home-dir "$delivery" --shell /bin/bash --comment "GRIP backup delivery" "$account"
  passwd --lock "$account" > /dev/null
  echo "created the delivery account $account, with no password and nothing else to run"
fi
install -d -m 0700 -o "$account" -g "$account" "$delivery" "$delivery/signed"
install -d -m 0750 -o root -g "$account" "$vault" "$state"
install -m 0755 -o root -g root "$here/lib/offsite_vault.py" /usr/local/sbin/grip-offsite-vault
install -m 0644 -o root -g root "$here/config/offsite-vault.service" /etc/systemd/system/grip-offsite-vault.service
install -m 0644 -o root -g root "$here/config/offsite-vault.timer" /etc/systemd/system/grip-offsite-vault.timer
install -m 0644 -o root -g root "$here/docs/offsite-vault.md" /usr/local/share/doc/grip-offsite-vault.md 2> /dev/null \
  || { install -d /usr/local/share/doc && install -m 0644 "$here/docs/offsite-vault.md" /usr/local/share/doc/grip-offsite-vault.md; }
if [ ! -e "$config" ]
then
  printf '{\n "delivery": "%s",\n "vault": "%s",\n "state": "%s",\n "signers": "%s"\n}\n' \
    "$delivery" "$vault" "$state" "$signers" > "$config"
  chmod 0644 "$config"
fi
[ -e "$signers" ] || install -m 0644 -o root -g root /dev/null "$signers"

systemctl daemon-reload
systemctl enable --now grip-offsite-vault.timer > /dev/null
# The first run reports that no signed list has arrived yet, and exits 1 for it, so its failure is expected here.
systemctl start grip-offsite-vault.service || true
/usr/local/sbin/grip-offsite-vault status || true
echo "installed: the timer runs every ten minutes; see 'systemctl list-timers grip-offsite-vault.timer'"
