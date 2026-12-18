"""Settings and paths for GRIP CCTV (docs/cctv.md).

Settings come from config/cctv.local.json in the GRIP folder, which git ignores
because it names the operator's logins, the VPS and the encryption recipients.
config/cctv.example.json shows every key with fake values. GRIP_CCTV_CONFIG
points at another file. A key that this module does not know is an error, so a
typo cannot silently fall back to a default.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from claude_dir import get_claude_dir

LOCAL_NAME = "cctv.local.json"
ENV_CONFIG = "GRIP_CCTV_CONFIG"
GIB = 1024 ** 3
CHECKOUT = Path(__file__).resolve().parents[2]  # the GRIP checkout this code runs from


@dataclass(frozen=True)
class ServerSettings:
    bind: str = "127.0.0.1"
    port: int = 2288
    public_host: str = ""  # the Tailscale Serve name, e.g. your-mac.your-tailnet.ts.net
    public_port: int = 2288  # the HTTPS port Tailscale Serve listens on
    allowed_logins: tuple[str, ...] = ()
    # Optional: the tailnet addresses (100.x) of the devices allowed in, e.g. the phone. The operator's
    # login is on every node he owns, servers included, so this narrows "his nodes" to "his phone".
    allowed_nodes: tuple[str, ...] = ()
    cookie_days: int = 30
    pairing_minutes: int = 10
    media_token_seconds: int = 7200  # covers a whole 60-minute session
    live_segments: int = 6


@dataclass(frozen=True)
class UploadSettings:
    enabled: bool = False
    host: str = ""
    user: str = "gripcctv"
    port: int = 2222  # the VPS's own upload sshd; port 22 there is Tailscale SSH, which ignores sshd_config
    key: str = "~/.ssh/grip-cctv-upload"
    recipients: tuple[str, ...] = ()  # age public keys; the identity stays off the Mac
    heartbeat_seconds: int = 5
    receipts_seconds: int = 10
    batch_max: int = 30


@dataclass(frozen=True)
class AlertSettings:
    whatsapp: bool = True
    min_people: int = 2
    window: int = 5
    need: int = 3
    clear_seconds: int = 30
    cooldown_seconds: int = 300


@dataclass(frozen=True)
class RetentionSettings:
    local_cap_gib: float = 20.0
    free_reserve_gib: float = 10.0
    hard_floor_gib: float = 2.0
    speech_keep_hours: float = 24.0
    transcripts_days: int = 30
    events_days: int = 30


@dataclass(frozen=True)
class Settings:
    root: Path = Path("~/CCTV").expanduser()
    camera_name: str = "FaceTime HD Camera"
    mic_name: str = "MacBook Pro Microphone"
    video_bitrate: int = 1_400_000
    app_path: Path = field(default_factory=lambda: CHECKOUT / "apps" / "cctv" / "build" / "GRIP CCTV.app")
    server: ServerSettings = ServerSettings()
    upload: UploadSettings = UploadSettings()
    alerts: AlertSettings = AlertSettings()
    retention: RetentionSettings = RetentionSettings()

    @property
    def paths(self) -> "Paths":
        return Paths(self.root)


@dataclass(frozen=True)
class Paths:
    """Every location under the footage root, as docs/cctv.md names them."""

    root: Path

    @property
    def control_off(self) -> Path:
        return self.root / "control" / "off"

    @property
    def live(self) -> Path:
        return self.root / "live"

    @property
    def latest_jpg(self) -> Path:
        return self.root / "latest.jpg"

    @property
    def events(self) -> Path:
        return self.root / "events"

    @property
    def speech(self) -> Path:
        return self.root / "speech"

    @property
    def app_status(self) -> Path:
        return self.root / "app-status.json"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def transcripts(self) -> Path:
        return self.root / "transcripts"

    @property
    def descriptions(self) -> Path:
        return self.root / "descriptions"


_SECTIONS = {
    "server": ServerSettings,
    "upload": UploadSettings,
    "alerts": AlertSettings,
    "retention": RetentionSettings,
}


def config_path() -> Path:
    override = os.environ.get(ENV_CONFIG, "").strip()
    return Path(override).expanduser() if override else get_claude_dir() / "config" / LOCAL_NAME


def _section(cls: type, raw: Any, name: str) -> Any:
    if not isinstance(raw, dict):
        raise ValueError(f"cctv config: '{name}' must be an object")
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"cctv config: unknown key(s) in '{name}': {', '.join(unknown)}")
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    return cls(**values)


def from_dict(raw: dict) -> Settings:
    """Settings from a parsed config file; anything absent keeps its default."""
    top = {f.name for f in fields(Settings)}
    unknown = sorted(set(raw) - top)
    if unknown:
        raise ValueError(f"cctv config: unknown key(s): {', '.join(unknown)}")
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _SECTIONS:
            values[key] = _section(_SECTIONS[key], value, key)
        elif key in ("root", "app_path"):
            values[key] = Path(str(value)).expanduser()
        else:
            values[key] = value
    return Settings(**values)


def load(path: Path | None = None) -> Settings:
    """The settings in force: the local file when it exists, else the defaults."""
    target = path or config_path()
    if not target.exists():
        return Settings()
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"cctv config: {target} must hold a JSON object")
    return from_dict(raw)


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) readable by the owner only."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path
