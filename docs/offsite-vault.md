# The off-machine backup's vault

The off-machine backup arrives on a server as encrypted files. Encryption stops an intruder from reading them. It
does nothing against deleting them. On 5 December 2026 V>> asked for three things:

1. Somebody who breaks into the server must not be able to wipe the backups.
2. A file he deletes on his Mac is kept for 30 days, and then it goes from every copy.
3. He alone can erase a sensitive file from every copy at once.

The vault does this. It is `lib/offsite_vault.py`, which root runs on the server every ten minutes. The backup
machine signs a list of every file that belongs to the backup. The vault copies those files where no other account
can change them, and it trusts nothing that the list does not name.

## What it protects against, and what it does not

| Somebody who... | What happens |
|---|---|
| breaks into an app on the server and deletes the backups | Nothing is lost. The backups arrive in an account that runs no app, and the vault holds its own copies, which only root can change. |
| gets into the delivery account and deletes or alters files | The vault keeps its copies. After three hours it reports files that were deleted or changed in size where they were delivered. A change that keeps the size is found by the backup machine's own `restic check`, not by the vault. |
| puts their own files into the delivery folder | The vault never takes a file that the signed list does not name. |
| deletes a new backup before the vault has copied it | The older copies stay. After three hours the vault reports that a file on the list never arrived. |
| plays back an old signed list | The vault never takes a list older than one it has already taken, even if its own state file is lost. |
| steals the backup machine's signing key and signs a list that leaves most files out | Files leave only 7 days after they drop off the list. If more than a fifth of the backup leaves at once, nothing goes until the owner approves it. |
| becomes root on the server | **Not covered.** Root can undo all of this. Only a copy on another machine, which the server cannot log in to, covers it (see "A second machine"). |
| has root on the backup machine and its admin access to the server | **Not covered** for the same reason. |

## How the pieces fit

```
backup machine --(restic, sftp)--> /srv/gripbackup          the delivery account; it runs no app
backup machine --(signed list)---> /srv/gripbackup/signed
root, every ten minutes:           /srv/gripbackup  ->  /var/backups/grip-vault   (immutable copies)
status, readable by the delivery account: /var/lib/grip-offsite-vault/status.json
```

The delivery account `gripbackup` owns `/srv/gripbackup` (mode 0700). The restic repository lives in
`/srv/gripbackup/repository`. The vault mirrors that folder in `/var/backups/grip-vault/backup`. Every copy there is
immutable (`chattr +i`), so even root's own `rm` fails on it.

## Keeping deleted files for 30 days

The 30 days come from two parts:

1. **23 days in the backup itself.** The backup machine keeps its snapshots for 23 days
   (`restic forget --keep-within 23d`). It prunes every day with `--max-unused 0`, so the data of a deleted file
   really leaves the repository's files and does not wait inside a half-used one.
2. **7 days in the vault.** A file that is no longer on the signed list stays in the vault for another 7 days,
   counted by the server's own clock from the moment the vault first sees it leave.

restic counts its 23 days from the newest snapshot. While no backup runs, nothing expires.

## The signed list

After every backup, and after every clean-up, the backup machine writes a list of every file in the delivery folder
except restic's `locks/`. Each path maps to the file's SHA-256 and its size:

```json
{"kind": "inventory", "version": 1, "number": 1796355000,
 "files": {"repository/config": ["<sha-256 of the file>", 155],
           "repository/keys/<id>": ["<id>", 460],
           "repository/data/ab/<id>": ["<id>", 16777216],
           "recovery-key-<first 12 of its sha-256>.age": ["<sha-256>", 587]}}
```

- `number` is the second the list was signed in. The vault takes only a list newer than the last one it took, and
  never one dated more than a day ahead of its own clock.
- A path never changes its content. restic's own names already guarantee that, because each is the file's SHA-256.
  Any other file needs its digest in its name. The vault passes over a list that gives a known path other content.
- Paths are relative, use only `A-Z a-z 0-9 . _ -` and `/`, have at most five parts, and no part begins with a dot.

Sign it and deliver it:

```bash
ssh-keygen -Y sign -f ~/.config/grip-offsite-backup/list-key -n grip-vault-inventory inventory-1796355000.json
# upload inventory-1796355000.json.sig, then inventory-1796355000.json, each under a temporary name that is renamed
# into /srv/gripbackup/signed/ when it is complete
```

## The owner's erase order

To erase a sensitive file everywhere, the backup machine first rewrites every snapshot without it
(`restic rewrite --exclude ... --forget`), prunes with `--max-unused 0`, and signs a new list. The owner then signs an
order that names the repository files that have to go at once:

```json
{"kind": "erase", "version": 1, "number": 1796356000, "after": 1796355990,
 "files": ["repository/data/ab/<id>", "repository/index/<id>", "repository/snapshots/<id>"]}
```

```bash
ssh-keygen -Y sign -f <the owner's key> -n grip-vault-erase erase-1796356000.json
```

The vault carries the order out only when three things hold. A list at least as new as `after` (the same number is enough) must be in force,
the vault must hold everything on that list, and no file in the order may be on it. So an erasure never takes the
last copy of anything else. Each order runs once. Its receipt (when, how many files, how many bytes) appears in the
status, and every receipt is kept. The signed order itself stays in the vault's `signed/` folder. The same kind of order approves an unusually large departure.

The owner's key must ask the owner every time it is used. The backup machine's own key signs lists unattended, and
the vault refuses an erase order signed with it.

## Who may sign

`/etc/grip-offsite-vault.signers` binds each key to one purpose:

```
backup-machine namespaces="grip-vault-inventory" ssh-ed25519 AAAA... grip-offsite-list
owner namespaces="grip-vault-erase" ssh-ed25519 AAAA... grip-offsite-owner
```

Only root can change that file. The vault checks each signature with `ssh-keygen -Y verify`, running as `nobody`,
because the signature comes from the delivery folder. Before every run it checks a built-in signature, and a
wrong one, so that a checker that cannot work, or that passes everything, is an alarm and never a silent refusal.

## Installing it on a server

Run from a GRIP checkout on the server, as root:

```bash
sudo bash scripts/install-offsite-vault.sh
```

It creates the delivery account, the vault and the state folder. It installs the program as
`/usr/local/sbin/grip-offsite-vault`, and the service and timer as `grip-offsite-vault.service` and `.timer`. Run it
again to update the program. Then add the public keys to the signers file, and point the backup machine at
`sftp:gripbackup@<server>:/srv/gripbackup/repository`.

## The status, and what each alarm means

```bash
grip-offsite-vault status        # exit 1 on an alarm, or when the last finished run is over two hours old
cat /var/lib/grip-offsite-vault/status.json
```

The status holds counts, times and fixed sentences, never a file name. Root and the delivery account can read it,
so the backup machine reads it when it logs in to deliver. `complete` is true when the vault holds every
file on the list in force. The alarms:

| Alarm | What to do |
|---|---|
| The vault cannot check signatures on this server | Every run first checks a built-in signature. This one failed, so no new list and no erase order is taken. Check that `ssh-keygen` is installed and that the service still has `AmbientCapabilities=CAP_SETUID CAP_SETGID`. |
| No signed list has arrived yet | Normal until the first backup finishes. Afterwards, check the backup machine's signing step. |
| The newest signed list is N days old | No backup has finished for N days. Start one, or find out why the machine is off. |
| N backup file(s) were deleted or changed in size where they were delivered | Somebody or something changed the delivery folder. The vault still has the files. Find out who, before the next backup. |
| N file(s) on the signed list never reached the vault | A delivered file vanished before the vault could copy it, or the upload broke off. Run the backup again. |
| N delivered file(s) are not what the signed list says | A file was altered after it was delivered, or the disk is failing. Run the backup again, and look at the server. |
| N file(s) are NOT in the vault yet | The vault, the disk or the run's time is full. Nothing was removed to make room. Free space on the server. |
| N% of the backup is no longer on the signed list | More than a fifth is about to leave. If the owner deleted it on purpose, he signs an erase order for it. Otherwise the backup machine's key may be stolen. |
| An erase order of the owner is waiting | The list still names a file in the order, or the vault does not hold the whole list yet. Run the backup again. |
| N file(s) inside the vault no longer match the signed list | The weekly check found damage. Check the disk. |
| N file(s) in the vault could not be made immutable | The file system has no such mark, or the service lacks the power to set it. |

## Restoring from the vault

The delivery account may read the vault. From the backup machine, with the repository's password:

```bash
restic -r sftp:gripbackup@<server>:/var/backups/grip-vault/backup/repository --no-lock snapshots
restic -r sftp:gripbackup@<server>:/var/backups/grip-vault/backup/repository --no-lock restore latest --target <folder>
```

`--no-lock` is needed because the vault keeps no lock files, and nobody may write to it.

## Taking files out by hand

Only root can, and only by taking the mark off first:

```bash
sudo chattr -i <file> && sudo rm <file>
```

Do this only for a file the vault would remove anyway. The vault notices a missing file that is still on the list.

## A second machine

Root on the server can undo the vault. To cover that, a second machine that the server cannot log in to fetches the
vault's files and its `signed/` folder, as the delivery account, and runs this same program on them. Its delivery
folder is then that fetched copy. It honours the same lists, delays and erase orders. That is the next step. Until it
exists, a break-in that reaches root on the server is not covered.
