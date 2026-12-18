"""On-device ears and mouth for a GRIP session -- the engine behind bin/grip-voice.

One call is one turn of a spoken conversation. It speaks the session's reply
with a voice that lives on this Mac, plays a short tick, listens until the
speaker stops talking, and prints what it heard as text. The session that
called it does the thinking.

Three local programs do the work, and nothing in this module opens a network
connection:

    say          speech out       (part of macOS)
    ffmpeg       microphone in    (its avfoundation input)
    whisper-cli  speech to text   (whisper.cpp, with a model file on disk)

What is kept: timings and sizes, in logs/voice-local.jsonl. What is never
kept: the audio (a private temporary file that is deleted before the call
returns) and the words (they go to the caller and nowhere else).

The exact spoken phrase "GRIP, full stop" engages the outbound brake of
rules/full-power-stop-override.md. whisper.cpp writes the words, a plain check
of their letters decides, and that happens before the session reads them.

macOS only, by design: speech out and microphone in use programs that exist
only there.
"""
from __future__ import annotations

import argparse
import difflib
import itertools
import json
import math
import os
import random
import re
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator

_LIB = Path(__file__).resolve().parent
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))
from claude_dir import get_claude_dir  # noqa: E402
import handoff_chime  # noqa: E402

SAMPLE_RATE = 16_000  # the rate whisper.cpp reads
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 16-bit mono: 640 bytes a frame

SAY_BIN = "say"
AFPLAY_BIN = "afplay"
FFMPEG_BIN = "ffmpeg"
WHISPER_BIN = "whisper-cli"

# The four limits of one turn (speak, wait, utterance, transcribe) add up to
# 285 seconds, inside the 300-second Bash timeout that skills/talk/SKILL.md names.
SAY_TIMEOUT_S = 120
TRANSCRIBE_TIMEOUT_S = 60
DEFAULT_MAX_WAIT_S = 45.0
WARMUP_FRAMES = 10  # the first 200 ms of a capture can hold a click
EARCON_TAIL_FRAMES = 3  # the tick's echo in the room
DEAD_MIC_FRAMES = 50  # one second of digital silence means no real microphone
MIC_START_TIMEOUT_S = 8.0  # no first sound by then: macOS is waiting, or the device is stuck
MAX_SPOKEN_CHARS = 1200  # about 75 seconds of speech; longer replies belong on screen
REST_ON_SCREEN = " The rest is on the screen."
LOG_MAX_BYTES = 512 * 1024
LOG_KEEP_LINES = 2000
SAME_TALK_GAP_S = 600  # a longer gap between calls is a new conversation
BENCH_PASS = 0.8

MODEL_DIR = Path.home() / ".local" / "share" / "whisper-cpp"
MODEL_PREFERENCE = (
    "ggml-small.en.bin",
    "ggml-base.en.bin",
    "ggml-small.bin",
    "ggml-base.bin",
    "ggml-medium.en.bin",
    "ggml-medium.bin",
    "ggml-large-v3-turbo.bin",
)
MODEL_SOURCE = "https://huggingface.co/ggerganov/whisper.cpp/tree/main"

BENCH_SENTENCES = (
    "Open the report and add three lines at the start.",
    "Why does the summary go at the end of the page and not at the beginning?",
    "Yes.",
    "Read me the last two lines of the plan, then tell me which step is mine.",
)

_CHILDREN: list = []


class VoiceLocalError(Exception):
    """A failure the caller can act on. ``kind`` is a short stable word."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


# ---------- settings ----------


def settings_path() -> Path:
    return get_claude_dir() / "config" / "voice.local.json"


def local_config() -> dict:
    """This machine's own voice settings: config/voice.local.json, never tracked.

    No file means no settings. A file that cannot be read as one JSON object
    is an error, so a typing mistake is never taken for "use the defaults".
    """
    path = settings_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VoiceLocalError("bad_settings", f"{path} cannot be read as JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise VoiceLocalError("bad_settings", f"{path} must hold one JSON object")
    return data


def setting(name: str, env: str, default=None):
    """One setting. The environment wins, then this machine's file, then the default."""
    value = os.environ.get(env, "").strip()
    if value:
        return value
    return local_config().get(name, default)


def find_model() -> Path | None:
    """The whisper.cpp model file to use, or None when there is none."""
    chosen = setting("model", "GRIP_VOICE_MODEL")
    if chosen:
        path = Path(str(chosen)).expanduser()
        return path if path.is_file() else None
    found = (MODEL_DIR / name for name in MODEL_PREFERENCE)
    return next((path for path in found if path.is_file()), None)


def stop_marker() -> Path:
    """The outbound brake's marker file, shared with bin/grip-stop."""
    return get_claude_dir() / "state" / "session" / "outbound-stop.json"


def log_path() -> Path:
    return get_claude_dir() / "logs" / "voice-local.jsonl"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------- hearing: where an utterance starts and ends ----------


@dataclass(frozen=True)
class EndpointConfig:
    """When speech starts and when it has ended. Every time is in milliseconds."""

    calibrate_ms: int = 300  # heard first, to learn the room's own noise
    start_ms: int = 120  # net speech needed before it counts as a start
    end_silence_ms: int = 800  # quiet after speech that ends the utterance
    preroll_ms: int = 300  # kept from before the start, so no first sound is cut
    tail_ms: int = 200  # quiet kept after the last sound
    max_wait_ms: int = 45_000  # how long to wait for someone to start
    max_utterance_ms: int = 60_000
    abs_threshold: float = 250.0  # loudness below which nothing is speech (16-bit RMS)
    ratio: float = 3.0  # speech must be this many times the room's noise
    floor_cap: float = 500.0  # the learned noise level is never trusted above this


def frame_rms(frame: bytes) -> float:
    """Loudness of one frame of 16-bit little-endian mono audio, from 0 to 32768."""
    count = len(frame) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", frame[: count * 2])
    return math.sqrt(sum(s * s for s in samples) / count)


class Endpointer:
    """Decides, one 20 ms frame at a time, where one utterance starts and ends.

    ``feed`` returns None while it is still deciding, "utterance" when the
    speaker has stopped, and "silence" when nobody started in time.
    """

    def __init__(self, cfg: EndpointConfig | None = None, floor: float | None = None):
        self.cfg = cfg or EndpointConfig()
        self.floor = floor
        self.peak = 0.0
        self.truncated = False
        self._calibration: list[float] = []
        self._preroll: deque = deque(maxlen=max(1, self.cfg.preroll_ms // FRAME_MS))
        self._frames: list[bytes] = []
        self._voiced = 0  # leaky count of loud frames while waiting
        self._quiet = 0  # quiet frames in a row while speaking
        self._waited = 0
        self._spoken = 0
        self._speaking = False

    @property
    def threshold(self) -> float:
        return max(self.cfg.abs_threshold, (self.floor or 0.0) * self.cfg.ratio)

    def feed(self, frame: bytes) -> str | None:
        rms = frame_rms(frame)
        self.peak = max(self.peak, rms)
        if self.floor is None:
            return self._calibrate(frame, rms)
        if self._speaking:
            return self._while_speaking(frame, rms)
        return self._while_waiting(frame, rms)

    def finish(self) -> str:
        """The verdict when the audio ends before the endpointer has decided."""
        return "utterance" if self._speaking else "silence"

    def pcm(self) -> bytes:
        """The utterance, with its long quiet tail cut back to ``tail_ms``."""
        drop = max(0, self._quiet - self.cfg.tail_ms // FRAME_MS)
        kept = self._frames[: len(self._frames) - drop] if drop else self._frames
        return b"".join(kept)

    def marks(self) -> dict:
        """How long each part took, in milliseconds of audio."""
        return {
            "wait": self._waited * FRAME_MS,
            "speech": max(0, self._spoken - self._quiet) * FRAME_MS,
            "endpoint": self._quiet * FRAME_MS,
        }

    def _calibrate(self, frame: bytes, rms: float) -> None:
        self._preroll.append(frame)
        self._calibration.append(rms)
        if len(self._calibration) * FRAME_MS >= self.cfg.calibrate_ms:
            # A low value, not the average: someone may already be speaking.
            low = sorted(self._calibration)[len(self._calibration) // 5]
            self.floor = min(low, self.cfg.floor_cap)
        return None

    def _while_waiting(self, frame: bytes, rms: float) -> str | None:
        self._preroll.append(frame)
        self._waited += 1
        if rms >= self.threshold:
            self._voiced += 1
        else:
            self._voiced = max(0, self._voiced - 1)
            # Follow slow changes in the room, such as a fan that starts.
            self.floor = min(self.cfg.floor_cap, 0.95 * (self.floor or 0.0) + 0.05 * rms)
        if self._voiced * FRAME_MS >= self.cfg.start_ms:
            self._speaking = True
            self._frames = list(self._preroll)
            return None
        if self._waited * FRAME_MS >= self.cfg.max_wait_ms:
            return "silence"
        return None

    def _while_speaking(self, frame: bytes, rms: float) -> str | None:
        self._frames.append(frame)
        self._spoken += 1
        self._quiet = 0 if rms >= self.threshold else self._quiet + 1
        if self._quiet * FRAME_MS >= self.cfg.end_silence_ms:
            return "utterance"
        if self._spoken * FRAME_MS >= self.cfg.max_utterance_ms:
            self.truncated = True
            return "utterance"
        return None


# ---------- hearing: audio to words ----------

_ANNOTATION = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*")
_NOT_A_WORD = re.compile(r"[^a-z0-9]+")
_STOP_PHRASE = re.compile(r"\bgrip full stop\b")


def clean_transcript(raw: str) -> str:
    """The spoken words only.

    whisper.cpp writes sounds that are not speech as "[BLANK_AUDIO]",
    "(coughing)" or "*music*". Those marks are removed.
    """
    return " ".join(_ANNOTATION.sub(" ", raw).split())


def heard_safeword(text: str) -> bool:
    """True only for the exact phrase "GRIP, full stop", however it is punctuated.

    This is a check of letters, not a judgement, and it runs before the
    session reads the words. The word "stop" alone, or "GRIP stop", never
    matches.
    """
    return bool(_STOP_PHRASE.search(_NOT_A_WORD.sub(" ", text.lower())))


def engage_stop(reason: str) -> None:
    """Write the outbound brake's marker, in the shape bin/grip-stop writes."""
    marker = stop_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"engaged_at": _now_iso(), "by": "grip-voice", "reason": reason}, indent=2),
        encoding="utf-8",
    )


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


def transcribe(pcm: bytes, model: Path, language: str = "en", run: Callable = subprocess.run) -> str:
    """The words in ``pcm``, read by whisper.cpp on this machine.

    The audio sits in a private temporary folder only while whisper.cpp reads
    it. The folder is deleted before this function returns, on every path.
    """
    argv = [WHISPER_BIN, "-m", str(model), "-l", language, "-nt", "-np", "-sns", "-f"]
    with tempfile.TemporaryDirectory(prefix="grip-voice-") as folder:
        wav = Path(folder) / "utterance.wav"
        write_wav(wav, pcm)
        try:
            done = run(argv + [str(wav)], capture_output=True, text=True, timeout=TRANSCRIBE_TIMEOUT_S)
        except FileNotFoundError as exc:
            raise VoiceLocalError("whisper_missing", f"{WHISPER_BIN} is not installed (brew install whisper-cpp)") from exc
        except subprocess.TimeoutExpired as exc:
            raise VoiceLocalError("whisper_timeout", f"{WHISPER_BIN} gave no answer in {TRANSCRIBE_TIMEOUT_S} s") from exc
    if done.returncode != 0:
        raise VoiceLocalError("whisper_failed", (done.stderr or "").strip()[-300:] or f"{WHISPER_BIN} failed")
    return clean_transcript(done.stdout or "")


def _run_segment(source: Iterator[bytes], endpointer: Endpointer) -> str:
    for frame in source:
        verdict = endpointer.feed(frame)
        if verdict is not None:
            return verdict
    return endpointer.finish()


def _result(status: str, heard: str, ms: dict, endpointer: Endpointer) -> dict:
    return {
        "status": status,
        "heard": heard,
        "ms": ms,
        "levels": {
            "floor": round(endpointer.floor or 0),
            "threshold": round(endpointer.threshold),
            "peak": round(endpointer.peak),
        },
        "truncated": endpointer.truncated,
    }


def listen_frames(frames: Iterable[bytes], cfg: EndpointConfig, hear: Callable[[bytes], str]) -> dict:
    """Listen to ``frames`` until words are heard or the wait runs out.

    A noise that holds no words (a door, a cough) does not end the call: the
    endpointer starts again with the time that is left.
    """
    source = iter(frames)
    endpointer = Endpointer(cfg)
    ms = {"wait": 0, "speech": 0, "endpoint": 0, "transcribe": 0}
    budget = cfg.max_wait_ms
    while True:
        verdict = _run_segment(source, endpointer)
        marks = endpointer.marks()
        ms["wait"] += marks["wait"]
        if verdict == "silence":
            return _result("silence", "", ms, endpointer)
        started = time.monotonic()
        words = hear(endpointer.pcm())
        ms["transcribe"] += int((time.monotonic() - started) * 1000)
        if words:
            ms["speech"], ms["endpoint"] = marks["speech"], marks["endpoint"]
            return _result("heard", words, ms, endpointer)
        ms["wait"] += marks["speech"] + marks["endpoint"]
        budget -= sum(marks.values())
        if budget <= 0:
            return _result("silence", "", ms, endpointer)
        endpointer = Endpointer(replace(cfg, max_wait_ms=budget), floor=endpointer.floor)


# ---------- hearing: where the frames come from ----------


def file_frames(path: Path) -> Iterator[bytes]:
    """A 16 kHz mono 16-bit WAV file as 20 ms frames (tests, the bench, --source)."""
    try:
        with wave.open(str(path), "rb") as wav:
            shape = (wav.getframerate(), wav.getnchannels(), wav.getsampwidth() * 8)
            data = wav.readframes(wav.getnframes())
    except (OSError, wave.Error, EOFError) as exc:
        raise VoiceLocalError("bad_source", f"cannot read {path}: {exc}") from exc
    if shape != (SAMPLE_RATE, 1, 16):
        raise VoiceLocalError(
            "bad_source",
            f"{Path(path).name} is {shape[0]} Hz, {shape[1]} channel(s), {shape[2]}-bit; "
            f"it must be {SAMPLE_RATE} Hz, 1 channel, 16-bit",
        )
    for start in range(0, len(data), FRAME_BYTES):
        yield data[start : start + FRAME_BYTES].ljust(FRAME_BYTES, b"\0")


class MicCapture:
    """The microphone as 20 ms frames, through ffmpeg.

    The microphone is open only inside the ``with`` block. ffmpeg also stops
    by itself after ``cap_s`` seconds, and when this process dies, because
    its output pipe closes.
    """

    def __init__(
        self,
        device: str = "default",
        cap_s: int = 120,
        spawn: Callable = subprocess.Popen,
        start_timeout_s: float = MIC_START_TIMEOUT_S,
    ):
        self.device = device
        self.cap_s = cap_s
        self.spawn = spawn
        self.start_timeout_s = start_timeout_s
        self.proc = None
        self.timed_out = False
        self._watchdog = None
        self._errors = None

    def __enter__(self) -> "MicCapture":
        argv = [
            FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
            "-f", "avfoundation", "-i", f":{self.device}",
            "-t", str(self.cap_s), "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-f", "s16le", "pipe:1",
        ]
        # ffmpeg's messages go to a file. On a pipe that nobody reads during the
        # capture, 64 KB of device errors would block ffmpeg and hang the turn.
        self._errors = tempfile.TemporaryFile()
        try:
            self.proc = self.spawn(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self._errors)
        except FileNotFoundError as exc:
            self._errors.close()
            raise VoiceLocalError("ffmpeg_missing", f"{FFMPEG_BIN} is not installed (brew install ffmpeg)") from exc
        _CHILDREN.append(self.proc)
        # ffmpeg can wait for ever when macOS shows a permission prompt that
        # nobody answers. Its own -t limit counts audio, not time on the clock.
        self._watchdog = threading.Timer(self.start_timeout_s, self._give_up)
        self._watchdog.daemon = True
        self._watchdog.start()
        return self

    def _give_up(self) -> None:
        self.timed_out = True
        _stop_child(self.proc)

    def frames(self) -> Iterator[bytes]:
        while True:
            chunk = self.proc.stdout.read(FRAME_BYTES)
            self._watchdog.cancel()
            if len(chunk) < FRAME_BYTES:
                return
            yield chunk

    def error_text(self) -> str:
        """Why no audio came: the wait ran out, or what ffmpeg said when it stopped."""
        _stop_child(self.proc)
        if self.timed_out:
            return (
                f"no sound arrived from the microphone in {self.start_timeout_s:g} seconds: macOS may be showing "
                "a prompt that asks to allow this terminal app to use the microphone"
            )
        try:
            self._errors.seek(0)
            return self._errors.read().decode("utf-8", "replace").strip()[-300:]
        except (OSError, ValueError):
            return ""

    def __exit__(self, *_exc) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
        _stop_child(self.proc)
        if self._errors is not None:
            self._errors.close()


def _stop_child(proc) -> None:
    """Stop a child program. Safe to call twice, and on a child that has ended."""
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def refuse_dead_microphone(frames: Iterable[bytes]) -> Iterator[bytes]:
    """Pass frames on, but stop when the first second is digital silence.

    A real microphone always carries some noise. Pure zeros mean that macOS
    has not allowed this terminal to use the microphone, or that the input
    volume is at zero.
    """
    alive = False
    seen = 0
    for frame in frames:
        if not alive:
            alive = any(frame)
            seen += 1
            if not alive and seen >= DEAD_MIC_FRAMES:
                raise VoiceLocalError(
                    "mic_silent",
                    "the microphone gives pure silence: allow this terminal app under System Settings, "
                    "Privacy & Security, Microphone, or raise the input volume",
                )
        yield frame


def play_earcon(run: Callable = subprocess.run) -> None:
    """A short tick that means "your turn". No tick is no reason to stop listening."""
    path = get_claude_dir() / "state" / "voice" / "earcon.wav"
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            spec = handoff_chime.ChimeSpec(fundamental_hz=1320.0, harmonic_hz=1980.0, duration_s=0.12)
            handoff_chime.write_wav(path, spec)
        run([AFPLAY_BIN, str(path)], check=False, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return


def _warm_up(frames: Iterator[bytes], earcon: bool, run: Callable) -> bool:
    """Drop the capture's first frames and the tick's own sound. False: no audio came."""
    dropped = sum(1 for _ in itertools.islice(frames, WARMUP_FRAMES))
    if dropped < WARMUP_FRAMES:
        return False
    if earcon:
        started = time.monotonic()
        play_earcon(run)
        heard_tick = math.ceil((time.monotonic() - started) * 1000 / FRAME_MS) + EARCON_TAIL_FRAMES
        sum(1 for _ in itertools.islice(frames, heard_tick))
    return True


def listen_live(
    cfg: EndpointConfig,
    hear: Callable[[bytes], str],
    *,
    device: str = "default",
    earcon: bool = True,
    spawn: Callable = subprocess.Popen,
    run: Callable = subprocess.run,
) -> dict:
    """Open the microphone, wait for one utterance, close the microphone."""
    cap_s = (cfg.calibrate_ms + cfg.max_wait_ms + cfg.max_utterance_ms) // 1000 + 15
    with MicCapture(device, cap_s, spawn) as mic:
        frames = refuse_dead_microphone(mic.frames())
        if not _warm_up(frames, earcon, run):
            raise VoiceLocalError("no_audio", mic.error_text() or f"{FFMPEG_BIN} gave no audio from the microphone")
        result = listen_frames(frames, cfg, hear)
        if result["status"] == "silence" and result["ms"]["wait"] < cfg.max_wait_ms:
            # The stream stopped before the wait was over: a lost device is not "nobody spoke".
            said = mic.error_text() or "the microphone stream ended before the wait was over"
            raise VoiceLocalError("capture_ended", said)
        return result


# ---------- speaking ----------


def speakable(text: str) -> str:
    """Reply text made fit to be read aloud.

    Code blocks are left out, a link keeps only its words, marks such as
    backticks and asterisks go, and a long reply is cut with a pointer to the
    screen.
    """
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[`*_#>|]+", " ", text)
    text = re.sub(r"\[{2,}", "[", text)  # say reads [[...]] as a command;
    text = re.sub(r"\]{2,}", "]", text)  # a run of any length becomes one bracket
    text = " ".join(text.split())
    if len(text) > MAX_SPOKEN_CHARS:
        text = text[:MAX_SPOKEN_CHARS].rsplit(" ", 1)[0].rstrip(",;:.") + "." + REST_ON_SCREEN
    return text


_VOICE_LINE = re.compile(r"^(?P<name>.+?)\s+(?P<locale>[a-z]{2,3}_[A-Z0-9]{2,4})\s+#")


def parse_voices(listing: str) -> dict:
    """Voice name to locale, from what ``say -v ?`` prints."""
    found = (_VOICE_LINE.match(line) for line in listing.splitlines())
    return {m.group("name").strip(): m.group("locale") for m in found if m}


def installed_voices(run: Callable = subprocess.run) -> dict:
    try:
        done = run([SAY_BIN, "-v", "?"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_voices(done.stdout or "")


def _start_say(argv: list, text: str, spawn: Callable):
    try:
        proc = spawn(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise VoiceLocalError("say_missing", f"{SAY_BIN} is not on this machine; it is part of macOS") from exc
    _CHILDREN.append(proc)
    try:
        proc.stdin.write(text.encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass  # say ended early; _finish_say reports what it said
    return proc


def _finish_say(proc) -> None:
    try:
        code = proc.wait(timeout=SAY_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        _stop_child(proc)
        raise VoiceLocalError("say_timeout", f"{SAY_BIN} was still speaking after {SAY_TIMEOUT_S} s") from exc
    if code != 0:
        said = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()[-300:]
        raise VoiceLocalError("say_failed", said or f"{SAY_BIN} ended with code {code}")


def speak(
    text: str,
    *,
    voice: str | None = None,
    rate_wpm: int | None = None,
    play: bool = True,
    copy_to: Path | None = None,
    spawn: Callable = subprocess.Popen,
) -> dict:
    """Say ``text`` aloud with a voice on this Mac, and save the audio when asked.

    Nothing is spoken and nothing is saved while the outbound brake is on.
    """
    spoken = speakable(text)
    result = {"chars": len(spoken), "ms": 0, "voice": voice or "system default", "copy": None, "muted": False}
    if not spoken:
        return result
    if stop_marker().exists():
        result["muted"] = True
        return result
    base = [SAY_BIN] + (["-v", voice] if voice else []) + (["-r", str(rate_wpm)] if rate_wpm else [])
    copier = None
    if copy_to is not None:
        copier = _start_say(base + ["-o", str(copy_to), "--file-format=m4af", "--data-format=aac"], spoken, spawn)
    started = time.monotonic()
    if play:
        _finish_say(_start_say(base, spoken, spawn))
    result["ms"] = int((time.monotonic() - started) * 1000)
    if copier is not None:
        _finish_say(copier)
        result["copy"] = str(copy_to)
    return result


# ---------- one turn, and its record ----------


def apply_safeword(result: dict) -> dict:
    """Engage the brake when the words are the safeword. Letters decide, not a model."""
    if heard_safeword(result.get("heard", "")):
        engage_stop("spoken safeword: GRIP full stop")
        result["status"] = "stop"
    return result


def _cap_log(path: Path) -> None:
    if path.stat().st_size <= LOG_MAX_BYTES:
        return
    lines = path.read_text(encoding="utf-8").splitlines()[-LOG_KEEP_LINES:]
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # two processes never share it
    fresh.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(fresh, path)


def log_turn(result: dict, called_at: float, source: str = "mic") -> None:
    """Append one line of timings and sizes. Never the words, never the audio."""
    spoke = result.get("spoke") or {}
    record = {
        "ts": _now_iso(),
        "source": source,
        "called_at": round(called_at, 3),
        "returned_at": round(time.time(), 3),
        "status": result.get("status"),
        "heard_chars": len(result.get("heard", "")),
        "spoke_chars": spoke.get("chars", 0),
        "spoke_ms": spoke.get("ms", 0),
        "ms": result.get("ms", {}),
        "levels": result.get("levels", {}),
    }
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        _cap_log(path)
    except OSError:
        return  # a full disk must not break a conversation


def read_log(path: Path | None = None) -> list:
    path = path or log_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def _median(values: list) -> int | None:
    return round(statistics.median(values)) if values else None


def _thinking_gaps(records: list) -> list:
    """Milliseconds between hearing the speaker and starting to answer, per pair of calls."""
    ordered = sorted(records, key=lambda r: r.get("called_at", 0))
    pairs = zip(ordered, ordered[1:])
    gaps = (
        (later.get("called_at", 0) - earlier.get("returned_at", 0), earlier.get("status"))
        for earlier, later in pairs
    )
    return [round(gap * 1000) for gap, status in gaps if status == "heard" and 0 < gap < SAME_TALK_GAP_S]


def summarise(records: list) -> dict:
    """Medians in milliseconds of each part of a turn, from the log's records.

    ``thinking`` is the session's own time: from the call that heard the
    speaker returning, to the next call starting to speak.
    """
    records = [r for r in records if r.get("source", "mic") == "mic"]  # a file is a test, not a talk
    heard = [r for r in records if r.get("status") == "heard"]
    phase = {
        name: _median([r.get("ms", {}).get(name) for r in heard if r.get("ms", {}).get(name) is not None])
        for name in ("wait", "speech", "endpoint", "transcribe")
    }
    spoke = _median([r["spoke_ms"] for r in records if r.get("spoke_ms")])
    return {"turns": len(records), "heard": len(heard), **phase, "spoke": spoke, "thinking": _median(_thinking_gaps(records))}


# ---------- doctor ----------

_PROGRAM_FIX = {
    SAY_BIN: "part of macOS",
    AFPLAY_BIN: "part of macOS",
    FFMPEG_BIN: "brew install ffmpeg",
    WHISPER_BIN: "brew install whisper-cpp",
}


def _check_program(name: str) -> tuple:
    found = shutil.which(name)
    return ("OK", name, found) if found else ("MISSING", name, _PROGRAM_FIX[name])


def _check_model() -> tuple:
    model = find_model()
    if model:
        return ("OK", "speech model", str(model))
    return ("MISSING", "speech model", f"put a GGML model file in {MODEL_DIR} or set GRIP_VOICE_MODEL; files: {MODEL_SOURCE}")


def _check_voice(run: Callable) -> tuple:
    wanted = setting("voice", "GRIP_VOICE_NAME")
    if not wanted:
        return ("OK", "voice", "the system's default voice")
    if wanted in installed_voices(run):
        return ("OK", "voice", str(wanted))
    return ("MISSING", "voice", f"{wanted} is not in the list that `say -v '?'` prints; choose one from that list")


def _check_brake() -> tuple:
    if stop_marker().exists():
        return ("NOTE", "outbound brake", "ON: replies are not spoken until `grip-stop off`")
    return ("OK", "outbound brake", "off")


_INPUT_LINE = re.compile(r"\[(\d+)\]\s+(.+?)\s*$")


def parse_inputs(listing: str) -> list:
    """Microphone names, in ffmpeg's order, from its avfoundation device list."""
    _, _, audio = listing.partition("AVFoundation audio devices:")
    found = (_INPUT_LINE.search(line) for line in audio.splitlines())
    return [m.group(2) for m in found if m]


def _check_inputs(run: Callable) -> tuple:
    argv = [FFMPEG_BIN, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""]
    try:
        done = run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ("NOTE", "inputs", "could not list the microphones")
    names = parse_inputs(getattr(done, "stderr", "") or "")
    chosen = str(setting("input_device", "GRIP_VOICE_INPUT", "default"))
    listed = "; ".join(f"[{number}] {name}" for number, name in enumerate(names)) or "none found"
    known = chosen == "default" or chosen in names or chosen in {str(n) for n in range(len(names))}
    if not known:
        return ("MISSING", "inputs", f"{chosen} is not a microphone ffmpeg lists. Available: {listed}")
    return ("OK", "inputs", f"using {chosen}. Available: {listed}")


def _check_microphone(device: str, spawn: Callable) -> tuple:
    try:
        with MicCapture(device, 5, spawn) as mic:
            frames = list(itertools.islice(refuse_dead_microphone(mic.frames()), 75))
            said = "" if frames else mic.error_text()
    except VoiceLocalError as exc:
        return ("FAILED", "microphone", str(exc))
    if not frames:
        return ("FAILED", "microphone", said or f"{FFMPEG_BIN} gave no audio")
    levels = sorted(frame_rms(frame) for frame in frames)
    return ("OK", "microphone", f"{device}: noise about {round(levels[len(levels) // 5])}, loudest {round(levels[-1])}")


def _check_settings() -> tuple:
    keys = sorted(local_config())
    return ("OK", "settings", f"{settings_path()}: {', '.join(keys)}" if keys else "none; the defaults apply")


def _row(name: str, check: Callable[[], tuple]) -> tuple:
    """One row of the doctor. A check that cannot run is a FAILED row, never a crash."""
    try:
        return check()
    except VoiceLocalError as exc:
        return ("FAILED", name, str(exc))


def doctor(check_mic: bool = False, run: Callable = subprocess.run, spawn: Callable = subprocess.Popen) -> list:
    """Every part the voice loop needs, with its state and the fix when it is missing."""
    rows = [("OK", "system", "macOS") if sys.platform == "darwin" else ("MISSING", "system", "macOS only")]
    rows += [_check_program(name) for name in _PROGRAM_FIX]
    rows += [
        _row("settings", _check_settings),
        _row("speech model", _check_model),
        _row("voice", lambda: _check_voice(run)),
        _row("inputs", lambda: _check_inputs(run)),
        _check_brake(),
    ]
    if check_mic:
        device = lambda: str(setting("input_device", "GRIP_VOICE_INPUT", "default"))  # noqa: E731
        rows.append(_row("microphone", lambda: _check_microphone(device(), spawn)))
    else:
        rows.append(("SKIPPED", "microphone", "not opened; `grip-voice doctor --mic` opens it for about 2 seconds"))
    return rows


# ---------- bench: the whole chain with no microphone ----------


def _room_noise(ms: int, seed: int) -> bytes:
    """Quiet, repeatable noise, as a still room sounds to a microphone."""
    rng = random.Random(seed)
    count = SAMPLE_RATE * ms // 1000
    return struct.pack(f"<{count}h", *(rng.randint(-60, 60) for _ in range(count)))


def _words(text: str) -> list:
    return _NOT_A_WORD.sub(" ", text.lower()).split()


def similarity(said: str, heard: str) -> float:
    """How alike two sentences are, word by word, from 0 to 1."""
    return difflib.SequenceMatcher(None, _words(said), _words(heard)).ratio()


def _synthesise(text: str, voice: str | None, folder: Path, spawn: Callable) -> bytes:
    wav = folder / "said.wav"
    argv = [SAY_BIN] + (["-v", voice] if voice else []) + ["-o", str(wav), f"--data-format=LEI16@{SAMPLE_RATE}"]
    _finish_say(_start_say(argv, text, spawn))
    return b"".join(file_frames(wav))


def bench_one(text: str, voice: str | None, hear: Callable[[bytes], str], spawn: Callable = subprocess.Popen) -> dict:
    """Speak one sentence into a file, set it in room noise, and listen to it."""
    with tempfile.TemporaryDirectory(prefix="grip-voice-bench-") as folder:
        speech = _synthesise(text, voice, Path(folder), spawn)
    pcm = _room_noise(600, 1) + speech + _room_noise(1500, 2)
    frames = (pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES))
    result = listen_frames(frames, EndpointConfig(), hear)
    result["said"] = text
    result["match"] = round(similarity(text, result["heard"]), 2)
    return result


# ---------- command line ----------


def _reply_text(args) -> str:
    if getattr(args, "say", None):
        return args.say
    if getattr(args, "text", None):
        return " ".join(args.text)
    return "" if sys.stdin.isatty() else sys.stdin.read()


def _hearer(args) -> Callable[[bytes], str]:
    model = Path(args.model).expanduser() if args.model else find_model()
    if model is None or not model.is_file():
        raise VoiceLocalError("model_missing", f"no speech model: put a GGML file in {MODEL_DIR} or set GRIP_VOICE_MODEL")
    language = args.language or str(setting("language", "GRIP_VOICE_LANG", "en"))
    return lambda pcm: transcribe(pcm, model, language)


def _listen(args) -> dict:
    cfg = EndpointConfig(max_wait_ms=int(args.max_wait * 1000))
    hear = _hearer(args)
    if args.source:
        return listen_frames(file_frames(Path(args.source)), cfg, hear)
    device = args.device or str(setting("input_device", "GRIP_VOICE_INPUT", "default"))
    return listen_live(cfg, hear, device=device, earcon=not args.no_earcon)


def _rate_setting(args) -> int | None:
    rate = args.rate or setting("rate_wpm", "GRIP_VOICE_RATE")
    if not rate:
        return None
    try:
        return int(rate)
    except (TypeError, ValueError) as exc:
        raise VoiceLocalError("bad_settings", f"rate_wpm must be a whole number of words a minute, not {rate!r}") from exc


def _voice_setting(args) -> str | None:
    voice = args.voice or setting("voice", "GRIP_VOICE_NAME")
    return str(voice) if voice else None


def _speak(args) -> dict:
    return speak(
        _reply_text(args),
        voice=_voice_setting(args),
        rate_wpm=_rate_setting(args),
        play=not args.no_play,
        copy_to=Path(args.copy_to).expanduser() if args.copy_to else None,
    )


def cmd_listen(args) -> int:
    called_at = time.time()
    result = apply_safeword(_listen(args))
    log_turn(result, called_at, "file" if args.source else "mic")
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_say(args) -> int:
    print(json.dumps({"status": "spoke", "spoke": _speak(args)}, ensure_ascii=False))
    return 0


def cmd_turn(args) -> int:
    called_at = time.time()
    source = "file" if args.source else "mic"
    if stop_marker().exists():
        # A turn that cannot speak is not a conversation, so the microphone stays shut.
        result = {"status": "braked", "heard": "", "spoke": None}
        log_turn(result, called_at, source)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    spoke = _speak(args)
    result = apply_safeword(_listen(args))
    result["spoke"] = spoke
    log_turn(result, called_at, source)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_doctor(args) -> int:
    rows = doctor(check_mic=args.mic)
    for state, name, detail in rows:
        print(f"{state:8} {name:15} {detail}")
    return 1 if any(state in ("MISSING", "FAILED") for state, _, _ in rows) else 0


def cmd_bench(args) -> int:
    hear = _hearer(args)
    voice = _voice_setting(args)
    results = [bench_one(text, voice, hear) for text in BENCH_SENTENCES]
    for r in results:
        print(f"match {r['match']:.2f} | endpoint {r['ms']['endpoint']} ms | transcribe {r['ms']['transcribe']} ms | heard: {r['heard']!r}")
    print(f"median transcribe: {_median([r['ms']['transcribe'] for r in results])} ms over {len(results)} sentences")
    return 0 if all(r["match"] >= BENCH_PASS for r in results) else 1


def cmd_stats(_args) -> int:
    summary = summarise(read_log())
    if not summary["turns"]:
        print("no turns are logged yet")
        return 0
    print(f"{summary['turns']} turns logged, {summary['heard']} with words heard. Medians in milliseconds:")
    for name in ("wait", "speech", "endpoint", "transcribe", "spoke", "thinking"):
        print(f"  {name:10} {summary[name] if summary[name] is not None else 'no data'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grip-voice", description="Talk with a GRIP session; the audio stays on this Mac.")
    sub = parser.add_subparsers(dest="command", required=True)

    def hearing(p):
        p.add_argument("--max-wait", type=float, default=DEFAULT_MAX_WAIT_S, help="seconds to wait for someone to start speaking")
        p.add_argument("--source", help="a 16 kHz mono 16-bit WAV file to hear in place of the microphone")
        p.add_argument("--device", help="microphone name or number (default: the system's input)")
        p.add_argument("--model", help="path of a whisper.cpp model file")
        p.add_argument("--language", help="spoken language code (default: en)")
        p.add_argument("--no-earcon", action="store_true", help="do not play the tick before listening")

    def speaking(p):
        p.add_argument("--voice", help="a voice name from `say -v '?'`")
        p.add_argument("--rate", type=int, help="words a minute")
        p.add_argument("--no-play", action="store_true", help="do not play through the speakers")
        p.add_argument("--copy-to", help="also save the spoken audio to this .m4a file")

    listen = sub.add_parser("listen", help="hear one utterance and print it")
    hearing(listen)
    listen.set_defaults(run=cmd_listen)

    say = sub.add_parser("say", help="speak text given as arguments or on standard input")
    say.add_argument("text", nargs="*")
    speaking(say)
    say.set_defaults(run=cmd_say)

    turn = sub.add_parser("turn", help="speak a reply, then hear the answer")
    turn.add_argument("--say", help="the reply to speak (default: standard input)")
    hearing(turn)
    speaking(turn)
    turn.set_defaults(run=cmd_turn)

    doc = sub.add_parser("doctor", help="check every part the voice loop needs")
    doc.add_argument("--mic", action="store_true", help="also open the microphone for about 2 seconds")
    doc.set_defaults(run=cmd_doctor)

    bench = sub.add_parser("bench", help="measure the whole chain with synthetic speech and no microphone")
    bench.add_argument("--voice")
    bench.add_argument("--model")
    bench.add_argument("--language")
    bench.set_defaults(run=cmd_bench)

    stats = sub.add_parser("stats", help="medians of each part of a turn, from the log")
    stats.set_defaults(run=cmd_stats)
    return parser


def call_deadline_s(args) -> int:
    """The longest this call may take: the limit of each part it has, added up.

    0 means no deadline (doctor, bench and stats). With the default wait, one
    turn gets 285 seconds, inside the 300 that skills/talk/SKILL.md names. A
    caller that passes a longer --max-wait must give the command as much time.
    """
    speaking = SAY_TIMEOUT_S if hasattr(args, "no_play") else 0
    hearing = 0.0
    if hasattr(args, "max_wait"):
        hearing = args.max_wait + EndpointConfig().max_utterance_ms / 1000 + TRANSCRIBE_TIMEOUT_S
    return int(speaking + hearing)


def _past_deadline(_signum, _frame) -> None:
    raise VoiceLocalError("call_timeout", "the call passed its time limit and was stopped; the microphone is closed")


def _arm_deadline(seconds: int):
    """Start the clock. Returns what to restore, or None when no clock runs.

    The parts have their own limits, but several can add up: a noise that held
    no words is transcribed too, and a saved copy is a second run of say.
    """
    usable = hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()
    if not seconds or not usable:
        return None
    handler = signal.signal(signal.SIGALRM, _past_deadline)
    left = signal.alarm(seconds)  # seconds left on an alarm somebody else had set
    return handler, left, time.monotonic()


def _disarm_deadline(previous) -> None:
    """Stop the clock and give back the handler, and any alarm, that was there before."""
    if previous is None:
        return
    handler, left, started = previous
    signal.alarm(0)
    signal.signal(signal.SIGALRM, handler)
    if left:
        signal.alarm(max(1, left - int(time.monotonic() - started)))


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    previous = _arm_deadline(call_deadline_s(args))
    try:
        return args.run(args)
    except VoiceLocalError as exc:
        print(json.dumps({"status": "error", "error_kind": exc.kind, "error": str(exc)}, ensure_ascii=False))
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "error", "error_kind": "interrupted", "error": "stopped from the keyboard"}))
        return 130
    finally:
        _disarm_deadline(previous)
        while _CHILDREN:
            _stop_child(_CHILDREN.pop())


def _exit_on_signal(signum, _frame) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _exit_on_signal)
    signal.signal(signal.SIGHUP, _exit_on_signal)
    sys.exit(main())
