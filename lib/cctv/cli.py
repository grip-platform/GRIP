"""grip-cctv: switch the attic camera on and off, check it, install it, pair a phone.

    grip-cctv off | on             STOP at once (local, no network), or release it
    grip-cctv status               what is recording, how fresh, whether it reaches the VPS
    grip-cctv doctor               every check, PASS / WARN / FAIL, with the fix
    grip-cctv install [--no-serve] load both LaunchAgents into the GUI session; add the Serve port
    grip-cctv uninstall            unload and remove them; remove the Serve port
    grip-cctv pair                 a one-time code for a phone (ten minutes)
    grip-cctv revoke               sign every paired phone out
    grip-cctv keygen               make the dedicated upload key and print its public half
    grip-cctv restore SRC --identity KEY --out DIR   play VPS footage back anywhere
    grip-cctv bakeoff --manifest M --engines E [--out R]   experiment 3: speech engines vs Whisper
    grip-cctv service              run the service (what the LaunchAgent runs)

Exit codes: 0 done or healthy, 1 a check failed, 2 usage or install error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

from claude_dir import get_claude_dir

from lib.cctv import auth, bakeoff, control, restore, segments as seg
from lib.cctv.config import Settings, config_path, load
from lib.cctv.upload import app_status

LABELS = ("com.grip.cctv", "com.grip.cctv-service")
CHECKOUT = Path(__file__).resolve().parents[2]  # the GRIP checkout this code runs from
UPLOAD_KEY_COMMENT = "grip-cctv-upload"
PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z_]*__")
Runner = Callable[..., subprocess.CompletedProcess]


def say(text: str = "") -> None:
    print(text, flush=True)


def _age_s(ms: int | None, now_ms: int) -> str:
    return "none yet" if ms is None else f"{(now_ms - ms) / 1000:.0f} s old"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _agent_loaded(label: str, run: Runner) -> bool:
    return run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True).returncode == 0


# --- on / off ---------------------------------------------------------------
def cmd_off(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    record = control.set_off(settings.paths, by="cli")
    say(f"STOP engaged at {record['since']}. The camera and microphone stop within two seconds.")
    say("The VPS hears about it with the next heartbeat. Release with: grip-cctv on")
    return 0


def cmd_on(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    was = control.set_on(settings.paths)
    say("STOP released: recording resumes within two seconds." if was else "Recording was already on.")
    return 0


# --- status -----------------------------------------------------------------
def status_lines(settings: Settings, run: Runner, now_ms: int) -> list[str]:
    paths = settings.paths
    off = control.off_record(paths)
    app = app_status(paths.app_status, now_ms)
    newest = seg.newest_segment(paths.live)
    beat = _read_json(paths.state / "heartbeat-last.json")
    held = paths.state / "held-alerts.jsonl"
    lines = [f"Recording: {'OFF (STOP since ' + str(off.get('since')) + ', by ' + str(off.get('by')) + ')' if off else 'ON'}"]
    if app.get("app"):
        lines.append(f"Capture app: {app['app']}")
    else:
        cam, mic = app.get("camera", {}), app.get("mic", {})
        lines.append(f"Capture app: {'capturing' if app.get('capturing') else 'not capturing'}, lid {app.get('lid')}, "
                     f"camera {cam.get('auth', '?')}/{'ok' if cam.get('ok') else 'missing'}, "
                     f"microphone {mic.get('auth', '?')}/{'ok' if mic.get('ok') else 'missing'}")
    lines.append(f"Newest footage: {_age_s(newest.end_ms if newest else None, now_ms)}"
                 + (f" (session {newest.session})" if newest else ""))
    if not settings.upload.enabled:
        lines.append("Upload: OFF - footage exists only on this Mac, and the oldest goes at the storage cap")
    elif beat:
        state = "reaching the VPS" if beat.get("delivered") else f"FAILING ({beat.get('error')})"
        lines.append(f"Upload: {state}; backlog {beat.get('backlog')} file(s); heartbeat {_age_s(beat.get('sent_ms'), now_ms)}")
    else:
        lines.append("Upload: no heartbeat sent yet")
    if held.exists():
        lines.append(f"Held alerts (outbound brake on): {len(held.read_text().splitlines())}")
    lines.append("Agents: " + ", ".join(f"{label} {'loaded' if _agent_loaded(label, run) else 'NOT loaded'}"
                                        for label in LABELS))
    return lines


def cmd_status(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    for line in status_lines(settings, run, int(time.time() * 1000)):
        say(line)
    return 0


# --- doctor -----------------------------------------------------------------
def _check_config(settings: Settings) -> list[tuple[str, str, str]]:
    out = []
    srv, up = settings.server, settings.upload
    out.append(("PASS" if config_path().exists() else "FAIL", "settings file",
                str(config_path()) if config_path().exists() else f"copy config/cctv.example.json to {config_path()}"))
    out.append(("PASS" if srv.public_host else "FAIL", "Serve address", srv.public_host or "set server.public_host"))
    out.append(("PASS" if srv.allowed_logins else "FAIL", "allowed logins",
                ", ".join(srv.allowed_logins) or "set server.allowed_logins"))
    if not up.enabled:
        out.append(("WARN", "upload", "off: a theft takes the only copy (set upload.enabled)"))
        return out
    key = Path(up.key).expanduser()
    out.append(("PASS" if up.recipients else "FAIL", "age recipients", f"{len(up.recipients)} configured"))
    out.append(("PASS" if key.exists() else "FAIL", "upload key", str(key) if key.exists() else "run grip-cctv keygen"))
    return out


def _check_recipient() -> list[tuple[str, str, str]]:
    from wa_identities import operator_jid  # lib/ is on sys.path (lib/cctv/__init__.py)
    found = operator_jid("GRIP_CCTV_ALERT_RECIPIENT")
    return [("PASS" if found else "FAIL", "WhatsApp alert recipient",
             "configured" if found else "set the operator in config/wa-identities.local.json")]


def _check_tools() -> list[tuple[str, str, str]]:
    needed = {"age": "brew install age", "sftp": "part of macOS", "tailscale": "install Tailscale"}
    return [("PASS" if shutil.which(t) else "FAIL", f"tool {t}", shutil.which(t) or fix) for t, fix in needed.items()]


def _check_app(settings: Settings, run: Runner) -> list[tuple[str, str, str]]:
    app = settings.app_path
    if not app.exists():
        return [("FAIL", "capture app", f"not built: bash {CHECKOUT}/apps/cctv/build.sh")]
    req = run(["codesign", "--display", "--requirements", "-", str(app)], capture_output=True, text=True)
    stable = "certificate leaf" in (req.stdout + req.stderr)
    return [("PASS", "capture app", str(app)),
            ("PASS" if stable else "WARN", "signing identity",
             "stable: permissions survive a rebuild" if stable else
             "ad hoc: macOS asks for camera and microphone again after every rebuild")]


def _check_running(settings: Settings, run: Runner, now_ms: int) -> list[tuple[str, str, str]]:
    out = [("PASS" if _agent_loaded(label, run) else "FAIL", f"agent {label}", "grip-cctv install")
           for label in LABELS]
    app = app_status(settings.paths.app_status, now_ms)
    out.append(("FAIL" if app.get("app") else "PASS", "capture app running", app.get("app") or "status is fresh"))
    for device in ("camera", "mic"):
        auth_state = (app.get(device) or {}).get("auth", "unknown")
        out.append(("PASS" if auth_state == "authorized" else "FAIL", f"{device} permission",
                    auth_state if auth_state == "authorized" else
                    f"{auth_state}: approve the prompt on the Mac's screen (System Settings > Privacy)"))
    newest = seg.newest_segment(settings.paths.live)
    fresh = newest is not None and now_ms - newest.end_ms < 10_000
    off = control.is_off(settings.paths)
    out.append(("PASS" if fresh or off else "FAIL", "fresh footage",
                "STOP is on" if off else _age_s(newest.end_ms if newest else None, now_ms)))
    return out


def _check_serving(settings: Settings, run: Runner) -> list[tuple[str, str, str]]:
    srv = settings.server
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/healthz", timeout=3) as resp:
            ok = resp.read() == b"ok\n"
    except OSError:
        ok = False
    out = [("PASS" if ok else "FAIL", "live-view server", f"127.0.0.1:{srv.port}")]
    serve = run(["tailscale", "serve", "status", "--json"], capture_output=True, text=True)
    mapped = f"127.0.0.1:{srv.port}" in serve.stdout and f":{srv.public_port}" in serve.stdout
    out.append(("PASS" if mapped else "FAIL", "Tailscale Serve",
                f"https://{srv.public_host}:{srv.public_port}/" if mapped else "grip-cctv install"))
    return out


def cmd_doctor(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    now_ms = int(time.time() * 1000)
    checks = (_check_config(settings) + _check_recipient() + _check_tools() + _check_app(settings, run)
              + _check_running(settings, run, now_ms) + _check_serving(settings, run))
    for level, name, detail in checks:
        say(f"{level:4}  {name}: {detail}")
    return 1 if any(level == "FAIL" for level, _, _ in checks) else 0


# --- install ----------------------------------------------------------------
def render(template: str, values: dict[str, str]) -> str:
    """Fill a LaunchAgent template; every value is XML-escaped, and none may be left unfilled."""
    for key, value in values.items():
        template = template.replace(f"__{key}__", escape(value))
    leftover = PLACEHOLDER_RE.search(template)
    if leftover:
        raise ValueError(f"unfilled placeholder in template: {leftover.group(0)}")
    return template


def agent_values(settings: Settings) -> dict[str, str]:
    return {"APP": str(settings.app_path), "ROOT": str(settings.root), "CAMERA": settings.camera_name,
            "MIC": settings.mic_name, "BITRATE": str(settings.video_bitrate), "GRIP_DIR": str(CHECKOUT),
            "CLAUDE_DIR": str(get_claude_dir()), "LOG_DIR": str(get_claude_dir() / "logs"),
            "HOME": str(Path.home())}


def _launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def cmd_install(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    if not settings.app_path.exists():
        say(f"The capture app is not built. Run: bash {CHECKOUT}/apps/cctv/build.sh")
        return 2
    (get_claude_dir() / "logs").mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    values = agent_values(settings)
    for label in LABELS:
        template = (CHECKOUT / "launchd" / f"{label}.plist.template").read_text(encoding="utf-8")
        target = _launch_agents_dir() / f"{label}.plist"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render(template, values), encoding="utf-8")
        run(["launchctl", "bootout", domain, str(target)], capture_output=True, text=True)
        done = run(["launchctl", "bootstrap", domain, str(target)], capture_output=True, text=True)
        say(f"{label}: {'loaded' if done.returncode == 0 else 'FAILED ' + done.stderr.strip()}")
        if done.returncode != 0:
            return 2
    if not args.no_serve:
        srv = settings.server
        done = run(["tailscale", "serve", "--bg", f"--https={srv.public_port}", f"http://127.0.0.1:{srv.port}"],
                   capture_output=True, text=True)
        say(f"Tailscale Serve: {'https://' + srv.public_host + ':' + str(srv.public_port) + '/' if done.returncode == 0 else 'FAILED ' + done.stderr.strip()}")
    say("The first start shows a camera and a microphone prompt on the Mac's screen. Approve both there.")
    return 0


def cmd_uninstall(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    domain = f"gui/{os.getuid()}"
    for label in LABELS:
        target = _launch_agents_dir() / f"{label}.plist"
        run(["launchctl", "bootout", domain, str(target)], capture_output=True, text=True)
        target.unlink(missing_ok=True)
        say(f"{label}: removed")
    run(["tailscale", "serve", f"--https={settings.server.public_port}", "off"], capture_output=True, text=True)
    say("Footage in the footage root is kept; delete it by hand if you mean to.")
    return 0


# --- pairing ----------------------------------------------------------------
def _access(settings: Settings) -> auth.Access:
    return auth.build(settings.server, settings.paths.state / "access")


def cmd_pair(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    srv = settings.server
    if not srv.public_host or not srv.allowed_logins:
        say("Set server.public_host and server.allowed_logins first (grip-cctv doctor).")
        return 2
    code = _access(settings).pairing.new_code()
    say(f"Open https://{srv.public_host}:{srv.public_port}/pair on the phone (Tailscale on, signed in as one of: "
        f"{', '.join(srv.allowed_logins)}).")
    say(f"Code: {code}   (works once, for {srv.pairing_minutes} minutes)")
    return 0


def cmd_revoke(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    count = _access(settings).sessions.revoke_all()
    say(f"Signed out {count} paired phone(s). Pair again with: grip-cctv pair")
    return 0


# --- keys and restore -------------------------------------------------------
def cmd_keygen(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    key = Path(settings.upload.key).expanduser()
    if not key.exists():
        key.parent.mkdir(mode=0o700, exist_ok=True)
        done = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", UPLOAD_KEY_COMMENT, "-f", str(key)],
                   capture_output=True, text=True)
        if done.returncode != 0:
            say(f"ssh-keygen failed: {done.stderr.strip()}")
            return 2
    say("The upload key's public half, for scripts/install-cctv-vault.sh on the VPS:")
    say(Path(str(key) + ".pub").read_text().strip())
    return 0


def cmd_restore(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    result = restore.restore(Path(args.src), Path(args.identity), Path(args.out), run=run, mp4=not args.no_mp4)
    say(f"Decrypted {result['files']} file(s). Playlist: {result['playlist']}")
    if result["mp4"]:
        say(f"Joined: {result['mp4']}")
    if result["newest_ms"]:
        say(f"Newest footage ends at {seg.iso_ms(result['newest_ms'])}")
    return 0 if result["files"] else 1


def cmd_bakeoff(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    report = bakeoff.bakeoff(Path(args.manifest), bakeoff.load_engines(Path(args.engines)), run=run)
    for name, score in report["scores"].items():
        say(f"{name:28} WER {score['wer']:.3f}  real-time factor {score['rtf']:.2f}  "
            f"peak {score['peak_bytes'] / 2**30:.2f} GiB  failures {score['failures']}")
    verdict = report["verdict"]
    for name, result in verdict["candidates"].items():
        say(f"{name}: {'PASS' if result['pass'] else 'FAIL - ' + '; '.join(result['reasons'])}")
    say(f"Requirement {'MET' if verdict['met'] else 'UNMET'}: {verdict['reason']} "
        f"({report['recordings']} recordings, manifest {report['manifest_sha256'][:12]})")
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0 if verdict["met"] else 1


def cmd_service(args: argparse.Namespace, settings: Settings, run: Runner) -> int:
    from lib.cctv import service
    return service.run(settings)


COMMANDS = {"on": cmd_on, "off": cmd_off, "status": cmd_status, "doctor": cmd_doctor, "install": cmd_install,
            "uninstall": cmd_uninstall, "pair": cmd_pair, "revoke": cmd_revoke, "keygen": cmd_keygen,
            "restore": cmd_restore, "bakeoff": cmd_bakeoff, "service": cmd_service}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="grip-cctv", description="GRIP CCTV: the attic camera.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("on", "off", "status", "doctor", "uninstall", "pair", "revoke", "keygen", "service"):
        sub.add_parser(name)
    install = sub.add_parser("install")
    install.add_argument("--no-serve", action="store_true", help="do not add the Tailscale Serve port")
    rest = sub.add_parser("restore")
    rest.add_argument("src")
    rest.add_argument("--identity", required=True)
    rest.add_argument("--out", required=True)
    rest.add_argument("--no-mp4", action="store_true")
    bake = sub.add_parser("bakeoff")
    bake.add_argument("--manifest", required=True, help="JSONL of {wav, text}: held-out room speech")
    bake.add_argument("--engines", required=True, help="JSON list of engines (config/cctv-bakeoff.example.json)")
    bake.add_argument("--out", help="write the full report here")
    return ap


def main(argv: list[str] | None = None, run: Runner = subprocess.run) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load()
    except ValueError as exc:
        say(str(exc))
        return 2
    return COMMANDS[args.cmd](args, settings, run)


if __name__ == "__main__":
    sys.exit(main())
