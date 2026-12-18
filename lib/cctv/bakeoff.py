"""Experiment 3: is a speech engine clearly better than Whisper on this room's speech?

The pass rule is fixed here, before any test runs, so no result can move it:

- word error rate at least 25% lower, relative, than BOTH Whisper baselines
  (``small.en`` and ``large-v3-turbo``) on the same held-out room speech;
- a real-time factor of 0.5 or less (engine seconds per second of audio,
  measured as the engine is run, model loading included);
- 4 GiB or less of peak memory for the engine process.

If no candidate passes, the requirement is reported as unmet. An engine is any
command that takes a WAV file and prints the words; ``{wav}`` in its argument
list is replaced with the file. The report records the manifest's SHA-256, so a
result is tied to one fixed set of recordings and their reference words.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

MIN_REDUCTION = 0.25
MAX_RTF = 0.5
MAX_PEAK_BYTES = 4 * 1024 ** 3
BASELINES = ("whisper-small.en", "whisper-large-v3-turbo")
ANNOTATION_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
Runner = Callable[..., subprocess.CompletedProcess]


def normalise(text: str) -> list[str]:
    """Lower case, no annotations like [BLANK_AUDIO], no punctuation but in-word apostrophes."""
    text = ANNOTATION_RE.sub(" ", text.lower()).replace("-", " ")
    text = re.sub(r"[^\w\s']", " ", text)
    return [w.strip("'") for w in text.split() if w.strip("'")]


def _next_row(previous: list[int], word: str, hyp: list[str]) -> list[int]:
    """One row of the Levenshtein table: the cost of turning the reference so far into each prefix of hyp."""
    row = [previous[0] + 1]
    for j, guess in enumerate(hyp, 1):
        row.append(min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (word != guess)))
    return row


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    """Word-level Levenshtein distance: substitutions, insertions and deletions.

    Time is len(ref) x len(hyp), which is the nature of the measure; an
    utterance is a sentence or two.
    """
    row = list(range(len(hyp) + 1))
    for word in ref:
        row = _next_row(row, word, hyp)
    return row[-1]


def audio_seconds(wav: Path) -> float:
    with wave.open(str(wav), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate())


def peak_bytes(stderr: str) -> int | None:
    """Peak memory from /usr/bin/time: macOS prints bytes, GNU time prints kilobytes."""
    mac = re.search(r"(\d+)\s+maximum resident set size", stderr)
    if mac:
        return int(mac.group(1))
    gnu = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", stderr)
    return int(gnu.group(1)) * 1024 if gnu else None


@dataclass
class Engine:
    name: str
    argv: list[str]
    baseline: bool = False

    def command(self, wav: Path) -> list[str]:
        return [str(Path(a).expanduser()) if a.startswith("~") else a.replace("{wav}", str(wav)) for a in self.argv]


@dataclass
class Score:
    engine: str
    errors: int = 0
    words: int = 0
    engine_seconds: float = 0.0
    audio_seconds: float = 0.0
    peak: int = 0
    failures: int = 0
    samples: list[dict] = field(default_factory=list)

    @property
    def wer(self) -> float:
        return self.errors / self.words if self.words else 0.0

    @property
    def rtf(self) -> float:
        return self.engine_seconds / self.audio_seconds if self.audio_seconds else float("inf")


def load_manifest(path: Path) -> list[dict]:
    """``{"wav": ..., "text": ...}`` per line; a relative wav path is relative to the manifest."""
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            wav = Path(item["wav"])
            items.append({"wav": wav if wav.is_absolute() else path.parent / wav, "text": item["text"]})
    return items


def run_engine(engine: Engine, items: list[dict], run: Runner = subprocess.run,
               clock: Callable[[], float] = time.monotonic) -> Score:
    score = Score(engine.name)
    for item in items:
        started = clock()
        done = run(["/usr/bin/time", "-l", *engine.command(item["wav"])], capture_output=True, text=True, timeout=600)
        score.engine_seconds += clock() - started
        score.audio_seconds += audio_seconds(item["wav"])
        score.peak = max(score.peak, peak_bytes(done.stderr) or 0)
        score.failures += done.returncode != 0
        ref, hyp = normalise(item["text"]), normalise(done.stdout)
        score.errors += edit_distance(ref, hyp)
        score.words += len(ref)
        score.samples.append({"wav": str(item["wav"]), "ref": " ".join(ref), "hyp": " ".join(hyp)})
    return score


def _baseline_reasons(score: Score, scores: dict[str, Score]) -> list[str]:
    reasons = []
    for base in BASELINES:
        base_wer = scores[base].wer
        cut = (base_wer - score.wer) / base_wer if base_wer else 0.0
        if cut < MIN_REDUCTION:
            reasons.append(f"WER {score.wer:.3f} is only {cut:.0%} below {base} ({base_wer:.3f}); needs 25%")
    return reasons


def _reasons(score: Score, scores: dict[str, Score]) -> list[str]:
    reasons = _baseline_reasons(score, scores)
    if score.rtf > MAX_RTF:
        reasons.append(f"real-time factor {score.rtf:.2f} is over {MAX_RTF}")
    if score.peak > MAX_PEAK_BYTES:
        reasons.append(f"peak memory {score.peak / 1024 ** 3:.1f} GiB is over 4 GiB")
    if score.failures:
        reasons.append(f"{score.failures} run(s) failed")
    return reasons


def verdict(scores: dict[str, Score]) -> dict:
    """Pass or fail for every candidate, with every reason, by the rule fixed above."""
    missing = [b for b in BASELINES if b not in scores]
    if missing:
        return {"met": False, "reason": f"baseline(s) not run: {', '.join(missing)}", "candidates": {}}
    out = {}
    for name, score in scores.items():
        if name not in BASELINES:
            reasons = _reasons(score, scores)
            out[name] = {"pass": not reasons, "reasons": reasons}
    met = any(v["pass"] for v in out.values())
    return {"met": met, "reason": "a candidate passed" if met else "no candidate passed: the requirement is unmet",
            "candidates": out}


def bakeoff(manifest: Path, engines: list[Engine], run: Runner = subprocess.run) -> dict:
    items = load_manifest(manifest)
    scores = {e.name: run_engine(e, items, run) for e in engines}
    return {
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "recordings": len(items),
        "rule": {"min_reduction": MIN_REDUCTION, "max_rtf": MAX_RTF, "max_peak_bytes": MAX_PEAK_BYTES,
                 "baselines": list(BASELINES)},
        "scores": {n: {"wer": s.wer, "rtf": s.rtf, "peak_bytes": s.peak, "failures": s.failures, "words": s.words}
                   for n, s in scores.items()},
        "verdict": verdict(scores),
        "samples": {n: s.samples for n, s in scores.items()},
    }


def load_engines(path: Path) -> list[Engine]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [Engine(name=e["name"], argv=list(e["argv"]), baseline=bool(e.get("baseline"))) for e in raw["engines"]]
