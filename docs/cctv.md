# GRIP CCTV -- the attic camera on the second Mac

GRIP CCTV turns the built-in camera and microphone of an always-on Mac into a
private security camera with audio. It records continuously, copies every
two-second piece of footage off the Mac in encrypted form, shows a live view
with sound on the operator's phone over Tailscale only, and sends an alert
when two or more people are in the room.

This page is the contract between the parts. The Swift capture app, the Python
service and the VPS receiver each read and write only what this page says.

## The parts

| Part | Runs as | Job |
|---|---|---|
| `GRIP CCTV.app` (`apps/cctv/`) | LaunchAgent `com.grip.cctv` in the GUI session (`gui/<uid>`), kept alive | The only client of the camera and the microphone. It writes footage, a still image, per-second events and speech chunks. |
| `grip-cctv` service (`lib/cctv/`) | LaunchAgent `com.grip.cctv-service` in the GUI session | Serves the live view on `127.0.0.1:2288`, uploads footage, sends alerts, runs local speech and vision models, and enforces the storage limits. |
| VPS receiver and dead-man (`lib/cctv/deadman.py`) | systemd timer every 15 seconds, unprivileged | Moves uploads out of reach of the upload account, writes receipts, and alerts when the Mac goes quiet. |

## The footage root

Everything the system records lives under one folder, the footage root,
`~/CCTV` by default (mode `0700`). It is outside every git repository. Nothing
under it is ever committed.

```text
~/CCTV/
  control/off                      the STOP marker (see "STOP")
  live/<session>/init.mp4          the fMP4 initialisation segment of a session
  live/<session>/<name>.m4s        one media segment, about two seconds
  live/<session>/segments.jsonl    one line per finished segment
  latest.jpg                       the newest frame, rewritten every second
  events/<YYYY-MM-DD>.jsonl        per-second events (UTC date); never words
  speech/<session>/<start>-<dur>.wav   speech chunks for transcription
  app-status.json                  the capture app's status, rewritten every second
  state/                           the service's own state (receipts, pairing, heartbeat)
  transcripts/<YYYY-MM-DD>.jsonl   transcripts (service only)
  descriptions/<YYYY-MM-DD>.jsonl  scene descriptions (service only)
```

### Sessions

A session is one continuous run of the encoder. Its id is the UTC time it
started, written `YYYYMMDDTHHMMSSZ`, for example `20261211T215700Z`. The app
starts a new session when it starts, when capture resumes after STOP or an
interruption, when the camera or microphone changes, and every 60 minutes, so
that no single encoder runs for days.

### Segments

The app encodes H.264 video (hardware, VideoToolbox, 1280x720) and AAC audio
into one muxed fragmented MP4 stream, cut into segments of about two seconds
at keyframes (the keyframe interval is at most two seconds).

- `init.mp4` is written before the first segment of its session.
- A media segment's name is `<seq>-<start_ms>-<dur_ms>.m4s`: `seq` is a
  six-digit sequence number within the session, starting at `000000`;
  `start_ms` is the wall-clock time of the segment's first sample in Unix
  milliseconds; `dur_ms` is its duration in milliseconds. Example:
  `000017-1765481234567-2002.m4s`.
- Every file is written under a temporary name starting with `.` in the same
  folder, then renamed. **A visible `.m4s` or `init.mp4` name means the file is
  complete.**
- After the rename, the app appends one line to `segments.jsonl`:

```json
{"seq": 17, "file": "000017-1765481234567-2002.m4s", "start_ms": 1765481234567, "dur_ms": 2002, "bytes": 391204}
```

Because the timing is in the file name, a folder of segments can be played
back without `segments.jsonl` and without the Mac (see "Restore").

### Events

`events/<YYYY-MM-DD>.jsonl` holds one JSON object per line. Every object has
`t`, the Unix time in milliseconds, and `kind`. Events carry counts, levels and
flags. **They never carry words.**

| `kind` | Fields | When |
|---|---|---|
| `frame` | `people` (int), `conf` (list of floats), `luma` (0-255), `session` | once a second |
| `audio` | `rms_db`, `peak_db` (dBFS), `speech` (bool) | once a second |
| `speech_chunk` | `file` (path relative to the root), `start_ms`, `dur_ms` | when a speech chunk closes |
| `tamper` | `what`: `lid_closed`, `lid_open`, `dark`, `light`, `camera_lost`, `camera_back`, `mic_lost`, `mic_back` | on a change |
| `state` | `what`: `started`, `capturing`, `stopped`, `session`; `session`; `detail` | on a change |

### Speech chunks

The app runs an energy gate on the microphone signal and cuts the speech into
16 kHz mono 16-bit WAV files under `speech/<session>/`, named
`<start_ms>-<dur_ms>.wav`. A chunk starts half a second before the speech, ends
after 0.8 seconds of quiet or at 15 seconds, and a chunk that is cut at 15
seconds overlaps the next one by one second. Short speech is kept: a chunk with
150 milliseconds of voiced sound is enough.

### `app-status.json`

```json
{"t": 1765481234567, "pid": 4321, "version": "0.1.0", "capturing": true, "off": false,
 "session": "20261211T215700Z", "lid": "open",
 "camera": {"name": "FaceTime HD Camera", "id": "...", "ok": true, "auth": "authorized"},
 "mic": {"name": "MacBook Pro Microphone", "id": "...", "ok": true, "auth": "authorized"},
 "last_frame_ms": 1765481234500, "last_segment_ms": 1765481232565}
```

## Devices are chosen by name

USB devices change the device indexes, so nothing picks a device by index. The
app picks the camera and the microphone by their localised name (defaults
`FaceTime HD Camera` and `MacBook Pro Microphone`), or by unique ID when one is
configured. When the named device is missing, the app records `camera_lost` or
`mic_lost`, keeps running, and looks again every five seconds.

## STOP

STOP never depends on the network or on anything said in the room.

- `grip-cctv off` and the phone's Off button each create `control/off`.
  Creating the marker is the whole of STOP. The menu-bar item only shows the
  state; it has no actions, so a person at the Mac cannot stop recording from
  it.
- The app checks for the marker every second. When it sees it, it finishes the
  current segment and stops the camera and the microphone. **No new segment
  appears more than two seconds after the marker.**
- `grip-cctv on` removes the marker, and the app starts a new session.
- The service tells the VPS about STOP only afterwards, in its next heartbeat.
  The app never deletes the marker.

Room speech never controls anything. An intruder must not be able to silence
the camera by saying a phrase.

## Lid close is tamper

Closing the lid turns the microphone off in hardware and covers the camera.
The app reads `AppleClamshellState` every second and records `lid_closed` at
once. The service alerts on it at once, and the heartbeat carries it to the VPS.

## The app's command line

```text
GRIPCCTV [--root <dir>] [--camera-name <name>] [--camera-id <id>]
         [--mic-name <name>] [--mic-id <id>] [--video-bitrate <bps>]
         [--segment-seconds 2] [--session-minutes 60]
         [--list-devices] [--probe-permissions [--request]]
         [--synthetic] [--run-seconds <n>] [--no-menu]
```

- `--list-devices` prints the cameras and microphones as JSON and exits.
- `--probe-permissions` prints the camera and microphone permission states as
  JSON and exits; with `--request` it asks for any permission not yet decided.
- `--synthetic` uses generated pictures and a tone instead of the camera and
  the microphone, so the whole recording pipeline can be tested without any
  permission. It writes to the same layout under `--root`.
- `--run-seconds <n>` exits after `n` seconds, for tests.

## Consent and the notice (before anything records)

Recording speech in a room engages South Africa's RICA (Act 70 of 2002).
Section 4(1) lets a party to a communication record it, and section 5(1)
allows it "if one of the parties to the communication has given prior consent
in writing". So, before the camera is switched on:

1. Everyone who uses the room signs the consent below.
2. The notice below is on the door, where it is seen before entering.

This is the plan's reading of the Act, quoted once from the justice.gov.za
copy. It is not legal advice.

Consent text:

```text
I agree that the attic at [address] is recorded continuously, with video and
sound, by a security camera, and that the recordings are kept for up to 14
days, encrypted, on a private server, and that speech in them may be turned
into text on the recording computer. I can ask for the recording to be
stopped at any time.

Name: ____________________   Signature: ____________________   Date: __________
```

Notice text:

```text
THIS ROOM IS RECORDED
Video and sound, all day and all night, for security.
Recordings are encrypted and kept for up to 14 days.
```

## The live view

The phone needs Tailscale, signed in as a login on `server.allowed_logins`.

1. On the Mac, run `grip-cctv pair`. It prints a ten-letter code.
2. On the phone, open `https://<the Mac's Tailscale name>:2288/pair` and type
   the code. A code works once, for ten minutes.
3. The phone now holds a cookie that works only for the CCTV, only for that
   login, for 30 days. `grip-cctv revoke` signs every phone out.

The login check alone is not a device check. Measured on this tailnet on
2026-12-11: Tailscale Serve passes the original `Host`, and replaces a forged
`Tailscale-User-Login` and a forged `X-Forwarded-For` with the caller's real
login and tailnet address. But the operator's login is on every node he owns,
the VPS included, so a request from the VPS carries his login too. The pairing
cookie is what identifies the phone. To narrow further, put the phone's
tailnet address in `server.allowed_nodes`; then no other device gets past the
gate, even with a pairing code.

The page plays the newest session with sound (tap "Play with sound"; phones
start videos muted), shows whether recording is on, how old the newest
footage is, how many people are in view and whether the upload is working.
"Stop recording" and "Start recording" do what `grip-cctv off` and `on` do.

## Alerts

From the Mac, on WhatsApp, to the operator's own number:

- two or more people in 3 of the last 5 seconds, with the frame as a photo;
  once per occupation, at most once every five minutes;
- the lid closing, at once, including a lid already closed when the app
  starts; the camera or microphone going missing.

From the VPS, on Slack (and Discord), because they must work after a theft:

- the dead-man: no heartbeat, no new footage, or no footage arriving for 90
  seconds while recording is armed; one message, then one recovery line. A
  message that no channel accepted is sent again on every run (every 15 s)
  for an hour, so a network hiccup at that moment cannot swallow it;
- the lid closing; and every STOP and restart, so an unexpected STOP is seen.

While `grip-stop` is on, the Mac's alerts are held in
`~/CCTV/state/held-alerts.jsonl` instead of sent.

## Storage on the Mac

Local footage is kept under 20 GiB, with 10 GiB of the disk left free. With
upload on, only footage the VPS has receipted is deleted to stay under those
limits, oldest first. With upload off there is no other copy, and the cap
still applies: the oldest footage goes, or the disk would fill. At about
1.5 Mbit/s that keeps roughly 28 hours. `grip-cctv status` says so on its
upload line. Below 2 GiB free, even unreceipted footage goes, oldest first,
and an emergency alert is sent, so the camera never stops for lack of space.

## Security notes

- The camera permission belongs to the app's signature (identifier plus the
  "GRIP CCTV Signing" certificate). That key sits in a keychain without a
  password, so builds can sign with no one at the screen; any program running
  as this user could sign itself with it and use the camera without a prompt.
  Such a program can already read `~/CCTV`, so this widens little, but it is
  real. To close it, delete the key after a build with
  `bash apps/cctv/signing-identity.sh --remove`; the next rebuild then needs a
  new identity and fresh approval of the two prompts on the Mac's screen.
- The Tailscale login proves the user, not the device (see "The live view").

## The VPS

`scripts/install-cctv-vault.sh` sets up the server once (run as root; it
explains itself with `--help` and shows its plan with `--dry-run`):

| What | Where | Who can touch it |
|---|---|---|
| Upload account `gripcctv` | sftp only, chrooted to `/srv/gripcctv`, key line starts with `restrict` | writes `incoming/`, reads `receipts/` |
| Upload sshd `grip-cctv-sshd` | port 2222, `/etc/grip-cctv/sshd_config`, tailnet sources only | admits `gripcctv` alone |
| Receiver and dead-man | `/usr/local/sbin/grip-cctv-deadman`, timer every 15 s | runs as `grip-cctv-watch`, no capabilities |
| Store | `/var/lib/grip-cctv/store/<session>/<name>.age` | `grip-cctv-watch` only |
| Receipts | `/srv/gripcctv/receipts/<session>.jsonl` | written by the watcher, read by the Mac |
| Settings | `/etc/grip-cctv/deadman.json` | root |

The store keeps 14 days or 250 GB, oldest session first. At about 1.5 Mbit/s
the camera makes about 16.9 GB a day, so 14 days is about 237 GB.

Uploads use their own sshd on port 2222, not the server's main one. On this
VPS, Tailscale SSH answers port 22 on the tailnet address and never reads
`sshd_config`: measured on 2026-12-12, it gave the upload account a session
with no chroot and no forced command, and the main sshd logged nothing. The
dedicated sshd reads only its own file, so nothing else on the server can widen
it. The Mac pins its host key on first contact in `~/CCTV/state/known_hosts`.

What survives a theft, said plainly: the store is out of the upload account's
reach, but this Mac's own tailnet identity can log in to the VPS as root
through Tailscale SSH (measured the same day). A thief who keeps the Mac
running on the tailnet could therefore delete stored footage. When the
dead-man alert comes, remove the Mac from the tailnet in the Tailscale admin
console; that cuts it off from the VPS. The immutable vault in the plan's
later phases closes this for good.

## Setting it up

The steps marked (operator) need a person.

1. (operator) Consent signed, notice on the door.
2. `brew install age`. (operator) Make the age identity on another machine
   with `age-keygen -o cctv.key`, keep `cctv.key` off the Mac and off the
   VPS, and give the Mac only its public line (`age1...`).
3. `bash apps/cctv/signing-identity.sh` once, then `bash apps/cctv/build.sh
   --require-identity`, so the camera permission survives rebuilds.
4. `grip-cctv keygen`; on the VPS, `sudo bash scripts/install-cctv-vault.sh
   --upload-key "<the printed line>" --slack-user <Slack ID>`.
5. Copy `config/cctv.example.json` to `config/cctv.local.json` and fill in
   the Tailscale name, the allowed logins, the VPS address and the age
   recipient.
6. Install from a dedicated checkout of main, never from the shared
   `~/.claude` tree: launchd runs whatever branch that tree has checked out,
   and other sessions change it (`rules/shared-tree-is-not-canonical.md`).
   `bash lib/grip-worktree.sh add ~/.grip-worktrees/cctv-run cctv-run --base
   origin/main`, then build the app there and run that checkout's
   `bin/grip-cctv install`. The service runs that checkout's code with GRIP's
   own folder for its venv, settings and logs. (operator) Approve the camera
   and the microphone prompts on the Mac's screen.
7. `grip-cctv doctor` until every line is PASS, then `grip-cctv pair`.

After a reboot, the camera starts only once someone logs in to the Mac's
screen, because macOS grants the camera to the GUI session. The dead-man
reports that gap.

## Drills

Each drill passes on a measurement, never on anyone's word.

| Drill | Do | Pass |
|---|---|---|
| Two people | Two people walk in, by day, at dusk and at night | Alert within 10 s, both people visible in the photo |
| Theft | Close the lid, then pull the power and the network | Lid alert at once; dead-man alert within 120 s; another machine plays footage up to 5 s before the cut |
| STOP | `grip-cctv off` with the network down | No new segment after 2 s; once the network is back the VPS announces STOP and raises no alarm |
| Restore | Copy the VPS store to another machine | `grip-cctv restore <copy> --identity cctv.key --out <dir>` plays to within 5 s of the cut |
| Pixels | Frames by day and night with 0, 1 and 2 people | V>> looks at each one |

## Restore

On any machine with `age` (and `ffmpeg` for a single file):

```text
rsync -a <vps>:/var/lib/grip-cctv/store/ ./cctv-store/      (as a user who may read it)
grip-cctv restore ./cctv-store --identity cctv.key --out ./restored
open ./restored/playlist.m3u8        (or ./restored/footage.mp4)
```

Without GRIP: `age -d -i cctv.key -o init.mp4 init.mp4.age` for every file,
then a playlist that lists `init.mp4` as `EXT-X-MAP` and the segments in name
order; their names carry their start times and durations.

## Not built yet

- Transcripts and scene descriptions. The plan picks a speech engine only if
  it beats Whisper `small.en` and `large-v3-turbo` by 25% or more on held-out
  room speech, measured on this Mac; until then no transcripts are made.
- The immutable vault, sealed footage, search and a second stream.
