# Off-machine backup: setting it up, and getting your files back

If you have lost your computer, or it will not start, and you are reading this on another one, go to
[Getting your files back on another computer](#getting-your-files-back-on-another-computer). Nothing there needs the
lost computer.

## What it is

`bin/grip-offsite-backup` keeps encrypted copies of named sets of folders on another machine, the server. It is
`lib/offsite_backup.py`, and it leaves the hard parts to [restic](https://restic.net), a tested backup program:

- Everything is encrypted on your computer before it leaves. The server holds no key that opens it.
- Only what is new is sent. A copy that is cut off (the lid closes, the line drops, the power goes) goes on from where
  it was at the next run. Measured on 5 December 2026: a 20 GB first copy was killed half way with `kill -9`, and the
  run that followed sent again only the 140 MB that had arrived after restic's last saved index.
- Every copy is a snapshot of its own. A new one never overwrites an older one.

A copy counts only once it is **proved**: the tool lists the snapshot from the repository, counts each folder in it,
restores random files into a private scratch folder and compares them byte for byte with the originals. After a
change, and at least daily, it also runs `restic check`, which reads back and decrypts one part of the stored data, a
different part each time.

Deleted files are kept for 30 days: 23 in the repository, then 7 more in the server's vault (`docs/offsite-vault.md`).
After that they are gone from every copy. V>> alone can erase a file from every copy at once (`erase`).

## The pieces

| Piece | Where | What it is for |
|---|---|---|
| Settings | `config/offsite-backup.local.json` | the server, the keys and the sets; never committed |
| Repository key | `~/.config/grip-offsite-backup/restic-password` | opens the copies; on this computer only, mode 0600 |
| Recovery key | `recovery-key-<digest>.age` beside the repository | the repository key, encrypted to your SSH keys |
| List key | `~/.config/grip-offsite-backup/list-key` | signs the list of files the vault keeps; no passphrase |
| Owner key | `~/.config/grip-offsite-backup/owner-key` | signs erase orders; its passphrase is in your keychain |
| State | `state/offsite-backup/` | what each set last proved; never committed |
| Jobs | `~/Library/LaunchAgents/com.grip.offsite-backup.<set>.plist` | one for each set (macOS) |

## Every setting

`config/offsite-backup.local.json` holds these keys. `config/offsite-backup.example.json` shows all of them with fake
values.

| Key | Needed | Default | What it does |
|---|---|---|---|
| `repository` | always | none | `sftp:USER@SERVER:/path/to/repository`, or the full path of a folder (another disk) |
| `identity_file` | always | none | a private SSH key without a passphrase; it opens the recovery key, daily and on a new computer |
| `password_file` | no | `~/.config/grip-offsite-backup/restic-password` | where the repository's key is kept on this computer |
| `recipients` | to copy | none | the public SSH keys that may open the copies; with none, nothing is sent |
| `machine` | to copy | none | a fixed name for this computer in every snapshot |
| `sets` | to copy | none | each set's `paths`, `optional_paths`, `every` (`hour` or `day`), `watch` and `upload_limit_kib` |
| `keep_days` | no | 23 | whole days, at least 1: how long snapshots are kept, counted from each set's newest snapshot, so nothing expires while no backup runs. The vault keeps a file 7 days more, so 23 gives 30 days in all |
| `read_back_parts` | no | 30 | a whole number, at least 1: each check reads back one of this many parts of the stored data |
| `list_key` | no | `~/.config/grip-offsite-backup/list-key` | the machine's own key, which signs the vault's list unattended |
| `owner_key` | no | `~/.config/grip-offsite-backup/owner-key` | V>>'s key, which signs erase orders; its passphrase is in the keychain |
| `vault_status` | no | none | the vault's status file on the server; when set, every run reads it and raises its alarms |
| `vault_signers` | no | none | the vault's signers file on the server; when set, `erase` refuses an owner key the vault does not trust |

Getting files back needs only `repository` and `identity_file`.

## Setting it up

You need `restic` (0.18 or newer) and `age` on your computer (`brew install restic age`), and an account on a server
that you reach with `ssh` and that offers `sftp`. Then:

1. Copy `config/offsite-backup.example.json` to `config/offsite-backup.local.json` and put in your values:
   - `repository`: `sftp:USER@SERVER:/path/to/repository`, or the full path of a folder (another disk).
   - `identity_file`: a private SSH key **without a passphrase** on this computer. The tool opens the recovery key with
     it every day, to prove it still works. `age` reads SSH `ed25519` keys directly. That is a trade: anyone who has
     this file and can read the server can open every copy, so keep it only on computers you trust.
   - `recipients`: the public halves of every key that may open the copies: one for each of your computers, at least.
     Only list keys that should be able to read everything.
   - `machine`: a short name for this computer. restic would otherwise use its host name, which macOS changes with
     the network.
   - `sets`: the folders. A path without `/` or `~` at the start is inside the GRIP folder. `every` is `hour` or `day`.
     `watch: true` also copies a set soon after it changes. `optional_paths` may be missing.
     `upload_limit_kib` caps the upload, in KiB a second, so your line stays usable.
2. Make the list key: `ssh-keygen -t ed25519 -N '' -C grip-offsite-list -f ~/.config/grip-offsite-backup/list-key`.
3. Run `bin/grip-offsite-backup push`. The first run makes the repository key, puts the recovery key beside the
   repository, proves that your SSH key opens it, and prints **the exact steps to get your files back on another
   computer**, with your real values in them. Keep that text somewhere that is not this computer: print it, or mail it
   to yourself. The same text is in `state/offsite-backup/HOW-TO-RECOVER.txt`.
4. Run `bin/grip-offsite-backup install`. From then on each set runs on its own.
5. V>> only, once, in his own terminal: `bin/grip-offsite-backup owner-key`. It prints the public key for the server's
   signers file.

## Each day, without you

- An hourly set runs every hour and soon after it changes. A daily set is looked at every quarter of an hour and
  copied once a day; one that was missed or cut off runs at the next quarter.
- The jobs use launchd's calendar (`StartCalendarInterval`), which runs a time missed in sleep once on waking. They
  never use `StartInterval`, which skips it.
- After a good run, when the repository is free: `restic check` with one part read back, a check that every snapshot
  this computer made is still on the server, the clean-up once a day, and a new signed list for the vault.

## Status, and what each alarm means

`bin/grip-offsite-backup status` prints one line for each set. Its exit code, and every run's, is the alarm that GRIP's
tick reports:

| Exit | Alarm | What to do |
|---|---|---|
| 0 | none | A short time offline is not an alarm. |
| 1 | `BACKUP FAILING`: the last proved copy is too old (26 hours for an hourly set, 50 for a daily one) and the computer was awake for 3 hours since without making a new one | Look at the last problem in `status`: the line, the server, the disk there. Time asleep or switched off is never counted as failing. |
| 1 | `BACKUP ALARM`: the vault reports an alarm, has not run for two hours, or has not taken the newest list for six; or this computer could not sign a new list | See `docs/offsite-vault.md`. A list that could not be signed names its reason; the vault keeps to the last list it took. |
| 3 | `BACKUP SMALLER`: a folder has more than a tenth fewer files or bytes than at the last good run, or a folder is gone | The smaller copy is already taken, and nothing older was touched. If you meant it: `bin/grip-offsite-backup accept SET`. |
| 3 | `CLEAN-UP WAITS`: more than 1% of a set's files, or 500 MB, went since the last clean-up, or its newest snapshot is much smaller than the one before | Nothing expires while it waits. If you meant it: `accept SET`. |
| 4 | `BACKUP DAMAGED`: the repository is gone or replaced, a snapshot made here is gone, `restic check` found errors, the recovery key does not open, or a restored file differs from the original | Do not run `accept`. Look at the server before anything else. |
| 2 | the settings or a program are missing | The message says which. |

## Getting your files back on another computer

You need a computer that reaches the server, and ONE of the private SSH keys whose public half is in `recipients`.
The first run of `push` printed these steps with your real values; this is the same with placeholders.

1. Install the programs: `brew install restic age` (on Linux, your package manager).
2. Fetch the recovery key and open it with your SSH key:

   ```bash
   umask 077
   ssh USER@SERVER 'cat /path/to/recovery-key-XXXXXXXXXXXX.age' | age -d -i ~/.ssh/YOUR-KEY > ~/restic-key
   ```

   The recovery key is in the folder that holds the repository. `ssh USER@SERVER 'ls /path/to'` shows its name.
3. Tell restic where the copies are:

   ```bash
   export RESTIC_REPOSITORY='sftp:USER@SERVER:/path/to/repository'
   export RESTIC_PASSWORD_FILE=~/restic-key
   ```

4. `restic snapshots` lists every copy, with its time, its set (the tag) and its size.
5. Put the newest copy of a set into a new folder:

   ```bash
   restic restore latest --tag SET --target ~/recovered
   ```

   The files go under `~/recovered`, laid out as in your home folder. If it stops half way, type the same line again:
   it goes on. For an older copy, put its ID from step 4 in place of `latest`. For one file, find it with
   `restic find --tag SET '*part of its name*'`, then add `--include '/the/path/it/printed'` to the restore.
6. `rm ~/restic-key` when you have your files.

With GRIP on the new computer, `bin/grip-offsite-backup restore SET --to ~/recovered` does steps 2 to 5. It needs only
`repository` and `identity_file` in the settings, fetches the repository key from the recovery key itself, refuses a
folder that already holds anything, refuses the newest copy when it is much smaller than a recent one (choose with
`--snapshot ID` from `list`), and checks every restored file against the copy. It waits while a clean-up or an erase
on this computer uses the copies, and it takes restic's own lock, so no clean-up anywhere removes data from under it.

## Erasing a file from every copy

`bin/grip-offsite-backup erase PATH ...`, by V>> in his own terminal:

1. It finds every file in the sets' folders with the same content, and in every snapshot the same paths with every
   version they ever had, and every other path that holds the whole content of a version: a copy that was renamed or
   is gone from this computer. A file that shares only a part of the content stays, and is shown as staying.
2. It shows them, and does nothing until you type `ERASE`. Before it asks anything, it refuses a file whose name holds a
   line break, a tab or another character restic cannot print: restic stores such a name escaped, so it cannot be
   matched safely.
3. It asks the keychain to sign, with the owner key, what will go: the files' SHA-256 and every path. **Nothing is
   removed, here or in the repository, until you click Allow.** A denial, no answer or no owner key leaves every file
   and every snapshot as it was.
4. It prunes what has nothing to do with this (that keeps the vault's 7 days), rewrites each snapshot without its own
   paths, prunes, and removes the files here last. Then it checks, signs a new list, and asks the keychain once more,
   for the vault's erase order. That order names only the repository files this erasure removed.
5. It proves that no snapshot holds the paths or a copy, and that no piece of the content is left that only they
   needed. Then it names every place it could not reach: the vault until its next run, other computers, restored
   folders, mail and cloud copies.

If the second keychain question gets no Allow, or the erase stops after the repository has changed, the vault's order
waits on this computer: `bin/grip-offsite-backup erase --finish` signs a new list when one is needed, then the order.
A snapshot is named as leaving before it is rewritten or forgotten, so a run that stops half way is never reported as
damage. With `vault_signers` in the settings, `erase` also checks that the owner key is the one the vault trusts.

`bin/grip-offsite-backup approve` signs an order for the files the vault holds back after an unusually large departure.

`erase` ends with exit 0 when no copy is left anywhere it can reach, 1 when it stopped or a copy is left (run it again:
what is done stays done), and 2 when nothing was erased: the owner key did not sign, or a name holds a character restic
stores escaped (step 2).

## Taking it off

`bin/grip-offsite-backup uninstall` stops and removes the jobs. The copies, the keys and the records stay as they are.
