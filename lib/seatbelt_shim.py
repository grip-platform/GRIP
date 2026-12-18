"""Run getseatbelt against a GRIP web app's own build, inside a sandbox, and report.

getseatbelt (npm, 0.0.1) replays YAML "flows" in Chromium and prints MERGE, MERGE WITH
CAUTION or DO NOT MERGE. It is untrusted code: one maintainer, no public source (the npm
tarball is the only source), and two high audit findings from its zod dependency. GRIP's
proving-ground run of 2026-12-15 accepted it for one use only, on seven conditions set
by a Pool B council (record 33427dea47e2d8af, IDR leaf precog-1797373855-8efd7913).
This module is the pure part of that use, and each condition maps to code here:

1. Advisory. A Report is printed for a person or /finish to read. Nothing here can hold
   or allow a merge.
2. Frozen install. The reviewed ``dist/cli.js`` hash and Chromium build are pinned; the
   locked dependency list ships in ``config/seatbelt/``.
3. One path. The shim runs ``seatbelt run`` and nothing else: no login, flow generation,
   billing, reset hook, certify or app start-up.
4. Containment. The app may be a stranger's code: its build runs in its own sandbox
   with no network and writes only to its output, and the shim serves the built files
   itself, so no app code runs while it is checked. Apple's sandbox-exec lets seatbelt
   and its browser reach only the app's port, write only inside the seatbelt home, and
   read no file contents in the user's home folder but the seatbelt home, the browser
   cache and Node. Both environments are allowlists, because a flow's
   ``fill.valueFromEnv`` can type any variable into a page.
5. Coverage. Every flow is checked before the run, and the run must report exactly the
   flows that were staged, so seatbelt's own starter flows never count.
6. Faithful report. seatbelt exits 0 for MERGE WITH CAUTION, so the verdict is read from
   its run.json. Missing, extra, blocked or unreadable results are INCONCLUSIVE.
7. Bounds. Flow files, flow counts and steps are capped; the run has a time limit.

The behaviour behind these choices was read from getseatbelt 0.0.1 ``dist/cli.js``:
uploads at lines 3422 and 3559, absolute ``goto`` at 1243-1246, ``valueFromEnv``
reading the whole environment at 1593-1601, and the caution exit code at 1677-1679.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Mapping

PINNED_VERSION = "0.0.1"
PINNED_CLI_SHA256 = "a365eda68cbef3b496a1426b92cabe943fc2742740bfa0bb7b1ff72f5bd8e86f"
# The Chromium build belongs to the Playwright version: re-locking Playwright in
# config/seatbelt/package-lock.json without updating both pins fails a test.
PINNED_PLAYWRIGHT_VERSION = "1.66.0"
PINNED_CHROMIUM_REVISION = "1259"

# Keypad S-E-A-T; registered in rules/port-registry.md. Every port that registry reserves
# for another server is refused, even while that server is stopped, so a preview never
# takes an address a GRIP service needs when it restarts. A test keeps this set in step
# with the registry's local table and bullets.
DEFAULT_PORT = 7328
REFUSED_PORTS = frozenset({
    # rules/port-registry.md, local servers (3000 is grip-web's live dev server)
    2288, 2547, 3000, 3080, 3100, 3101, 4010, 4011, 4012, 7416, 7420, 7678,
    8080, 8081, 8642, 8675, 8734, 8787, 8791, 9101, 9111, 12393,
    # rules/port-registry.md, VPS servers
    2222, 3201, 3847, 3849, 3850, 3851, 3852, 3855, 8100, 9100, 9300, 9999,
    # framework defaults the registry warns against
    5173, 8000,
})

MAX_FLOWS = 10
MAX_FLOW_BYTES = 16_384
MAX_STEPS = 50
MAX_WAIT_MS = 30_000
RUN_TIMEOUT_S = 300

MERGE = "MERGE"
CAUTION = "MERGE WITH CAUTION"
DO_NOT_MERGE = "DO NOT MERGE"
INCONCLUSIVE = "INCONCLUSIVE"

EXIT_CODES = {MERGE: 0, DO_NOT_MERGE: 1, CAUTION: 3, INCONCLUSIVE: 4}
EXIT_SETUP_ERROR = 2

_SEATBELT_VERDICTS = {"merge": MERGE, "caution": CAUTION, "do_not_merge": DO_NOT_MERGE}

# Every step kind getseatbelt 0.0.1 accepts, except `upload`, which reads a file from
# disk and sends it: a scope the proving ground did not review.
ALLOWED_STEPS = frozenset({
    "goto", "click", "fill", "press", "selectOption", "screenshot",
    "waitForUrlContains", "waitForText", "waitForTimeoutMs",
    "expectUrlContains", "expectTitleContains", "expectText",
    "expectVisible", "expectNotVisible",
})

# Only the parent's terminal settings pass through; everything else is set here.
ENV_PASSTHROUGH = ("TERM", "LANG")

HOMEPAGE_FLOW = """id: homepage-smoke
name: Homepage loads
description: Open the home page and confirm it renders.
critical: true
tags:
  - smoke
dependencies:
  routes:
    - /
steps:
  - goto: /
  - expectTitleContains: ""
  - screenshot: homepage
"""

_FLOW_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SAFE_PATH = re.compile(r'/[^"\\\n]*')


class ShimError(Exception):
    """A setup problem the caller must fix. The shim never runs seatbelt around one."""


@dataclass(frozen=True)
class Report:
    """What one run showed, in GRIP's terms. ``verdict`` is never read from an exit code."""

    verdict: str
    reasons: tuple[str, ...]
    passed: tuple[str, ...]
    not_passed: tuple[str, ...]
    seatbelt_verdict: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "passed": list(self.passed),
            "not_passed": list(self.not_passed),
            "seatbelt_verdict": self.seatbelt_verdict,
            "advisory": True,
        }


def base_url_for(port: int) -> str:
    """The only URL the shim tests: IPv4 loopback on a port no live server owns."""
    if not 1024 <= port <= 65535:
        raise ShimError(f"port {port} is outside 1024-65535")
    if port in REFUSED_PORTS:
        raise ShimError(
            f"port {port} is refused: rules/port-registry.md reserves it for another "
            "server, or it is a framework default"
        )
    return f"http://127.0.0.1:{port}"


def render_config(base_url: str, app_name: str, *, headed: bool) -> str:
    """seatbelt.config.yaml for one run: hosted AI off, no auto-open, no reset, no start-up."""
    return (
        "version: 1\n"
        f"app:\n  name: {json.dumps(app_name)}\n"
        f"server:\n  baseUrl: {base_url}\n  reuseExistingServer: true\n"
        "browser:\n"
        f"  headed: {'true' if headed else 'false'}\n"
        "  freshSession: true\n  video: true\n  trace: false\n"
        "ai:\n  enabled: false\n"
        "report:\n  formats:\n    - html\n  openOnFinish: false\n"
        "flows:\n  dir: qa-flows\n"
    )


def _sbpl(path: Path) -> str:
    text = str(path)
    if not _SAFE_PATH.fullmatch(text):
        raise ShimError(f"path not usable in a sandbox profile: {text!r}")
    return f'"{text}"'


def sandbox_profile(
    *, user_home: Path, seatbelt_home: Path, readable: Collection[Path], port: int,
) -> str:
    """The sandbox-exec profile every seatbelt process, browser included, runs under.

    Writes are denied everywhere except the shim's home and ``/dev`` (``/dev/null`` and
    the terminal). Reads are denied inside the user's home folder except the shim's home
    and ``readable``: the browser cache, and Node itself when it is installed there
    (nvm). Outside the home folder reads stay open, because Node and Chromium load the
    system's own libraries. The pasteboard service is closed, so nothing on the
    clipboard can reach a report. In this profile language the last matching rule wins,
    so each narrow allow follows the broad deny it carves a hole in.
    """
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network-outbound)",
        f'(allow network-outbound (remote ip "localhost:{port}"))',
        "(deny file-write*)",
        f"(allow file-write* (subpath {_sbpl(seatbelt_home)}))",
        '(allow file-write* (subpath "/dev"))',
        f"(deny file-read-data (subpath {_sbpl(user_home)}))",
        f"(allow file-read-data (subpath {_sbpl(seatbelt_home)}))",
        *(f"(allow file-read-data (subpath {_sbpl(path)}))" for path in readable),
        '(deny mach-lookup (global-name "com.apple.pasteboard.1"))',
    ]) + "\n"


def build_profile(*, user_home: Path, app: Path, build_home: Path, readable: Collection[Path]) -> str:
    """The sandbox-exec profile for the app's own build, which may be a stranger's code.

    No network at all. Writes only to the build's output (``dist``), Vite's caches,
    the build's own home and ``/dev``. No file's contents in the user's home folder
    but the app, the build home and ``readable`` (Node's install).
    """
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network-outbound)",
        "(deny file-write*)",
        f"(allow file-write* (subpath {_sbpl(app / 'dist')}))",
        f"(allow file-write* (subpath {_sbpl(app / 'node_modules' / '.vite')}))",
        f"(allow file-write* (subpath {_sbpl(app / 'node_modules' / '.vite-temp')}))",
        f"(allow file-write* (subpath {_sbpl(build_home)}))",
        '(allow file-write* (subpath "/dev"))',
        f"(deny file-read-data (subpath {_sbpl(user_home)}))",
        f"(allow file-read-data (subpath {_sbpl(app)}))",
        f"(allow file-read-data (subpath {_sbpl(build_home)}))",
        *(f"(allow file-read-data (subpath {_sbpl(path)}))" for path in readable),
        '(deny mach-lookup (global-name "com.apple.pasteboard.1"))',
    ]) + "\n"


def build_env(parent: Mapping[str, str], *, build_home: Path, node_dir: str) -> dict[str, str]:
    """An allowlisted environment for the build: no token, key or other secret."""
    env = {key: parent[key] for key in ENV_PASSTHROUGH if parent.get(key)}
    env.update({
        "PATH": f"{node_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(build_home),
        "TMPDIR": f"{build_home / 'tmp'}/",
        "CI": "1",
        "npm_config_update_notifier": "false",
    })
    return env


def check_readable(path: Path, user_home: Path) -> Path:
    """Refuse a folder a sandbox must read (Node's install, the browser cache) when
    allowing it would open the whole home folder to reads."""
    if user_home == path or user_home.is_relative_to(path):
        raise ShimError(f"reading {path} would expose the whole home folder")
    return path


def check_app(app: Path) -> None:
    """Refuse a folder that is not a web app with a package.json."""
    if not (app / "package.json").is_file():
        raise ShimError(f"{app} has no package.json")


def auth_state_present(seatbelt_home: Path) -> bool:
    """True when a Seatbelt login token sits in the shim's home. The shim runs with none."""
    return (seatbelt_home / ".home" / ".config" / "seatbelt" / "auth.json").exists()


def child_env(
    parent: Mapping[str, str], *, seatbelt_home: Path, node_dir: str, browsers: Path,
) -> dict[str, str]:
    """An allowlisted environment: no token, key or other secret from the parent.

    Chromium on macOS takes its temporary folder from MAC_CHROMIUM_TMPDIR, not TMPDIR,
    and a visible browser puts its single-instance socket there, so both point inside
    the shim's home, the only place the sandbox lets anything write.
    """
    env = {key: parent[key] for key in ENV_PASSTHROUGH if parent.get(key)}
    tmp = f"{seatbelt_home / '.tmp'}/"
    env.update({
        "PATH": f"{node_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(seatbelt_home / ".home"),
        "TMPDIR": tmp,
        "MAC_CHROMIUM_TMPDIR": tmp,
        "PLAYWRIGHT_BROWSERS_PATH": str(browsers),
        "SEATBELT_NO_AUTO_LOGIN": "1",
        "SEATBELT_DISABLE_HOSTED_AI": "1",
    })
    return env


def _check_goto(target: Any) -> None:
    if (not isinstance(target, str) or not target.startswith("/") or target.startswith("//")
            or "\\" in target):
        raise ShimError(f"goto must be a path on the app, such as /settings, not {target!r}")


def _check_fill(spec: Any) -> None:
    if isinstance(spec, Mapping) and "valueFromEnv" in spec:
        raise ShimError("fill.valueFromEnv is not allowed: no environment value is approved")


def _check_wait(ms: Any) -> None:
    if not isinstance(ms, int) or not 0 <= ms <= MAX_WAIT_MS:
        raise ShimError(f"waitForTimeoutMs must be 0-{MAX_WAIT_MS}, not {ms!r}")


_STEP_CHECKS = {"goto": _check_goto, "fill": _check_fill, "waitForTimeoutMs": _check_wait}


def check_step(step: Any) -> None:
    """Refuse any step outside the reviewed set, or one that could leave the app."""
    if not isinstance(step, Mapping) or len(step) != 1:
        raise ShimError(f"each step must be one key and its value, not {step!r}")
    (kind, value), = step.items()
    if kind not in ALLOWED_STEPS:
        raise ShimError(f"step {kind!r} is not in the reviewed set")
    _STEP_CHECKS.get(kind, lambda _value: None)(value)


def _flow_id(doc: Mapping[str, Any]) -> str:
    flow_id = doc.get("id")
    if not isinstance(flow_id, str) or not _FLOW_ID.fullmatch(flow_id):
        raise ShimError(f"flow id must be lowercase letters, digits and dashes, not {flow_id!r}")
    return flow_id


def _flow_steps(doc: Mapping[str, Any]) -> list[Any]:
    steps = doc.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ShimError(f"a flow needs 1-{MAX_STEPS} steps")
    return steps


def _check_requires(doc: Mapping[str, Any]) -> None:
    requires = doc.get("requires") or {}
    if not isinstance(requires, Mapping) or requires.get("env"):
        raise ShimError("requires.env is not allowed: no environment value is approved")


def _load_flow(text: str) -> Mapping[str, Any]:
    if len(text.encode("utf-8")) > MAX_FLOW_BYTES:
        raise ShimError(f"a flow file must be at most {MAX_FLOW_BYTES} bytes")
    import yaml  # deferred: only flow checking needs it

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ShimError(f"a flow file is not valid YAML: {str(exc).splitlines()[0]}") from exc
    if not isinstance(doc, Mapping):
        raise ShimError("a flow file must be one YAML mapping")
    _check_requires(doc)
    for step in _flow_steps(doc):
        check_step(step)
    _flow_id(doc)
    return doc


def check_flow_text(text: str) -> str:
    """Check one flow file before seatbelt sees it, and return its id."""
    return _flow_id(_load_flow(text))


def _needs(doc: Mapping[str, Any]) -> list[str]:
    needs = doc.get("needs") or []
    if not isinstance(needs, list) or not all(isinstance(name, str) for name in needs):
        raise ShimError("needs must be a list of flow ids")
    return needs


def check_flows(texts: Collection[str]) -> frozenset[str]:
    """Check a whole flow set and return its ids: 1-MAX_FLOWS flows, no repeated id.

    A ``needs`` entry must name a staged flow: getseatbelt 0.0.1 treats a prerequisite
    it cannot find as met (observed 2026-12-15), which would pass a flow untested.
    """
    if not 1 <= len(texts) <= MAX_FLOWS:
        raise ShimError(f"stage 1-{MAX_FLOWS} flows, not {len(texts)}")
    docs = [_load_flow(text) for text in texts]
    ids = [_flow_id(doc) for doc in docs]
    if len(set(ids)) != len(ids):
        raise ShimError("two flows share an id")
    unknown = sorted({name for doc in docs for name in _needs(doc)} - set(ids))
    if unknown:
        raise ShimError(f"needs names flows nobody staged: {', '.join(unknown)}")
    return frozenset(ids)


def _coverage_problems(ran: list[str], expected: Collection[str]) -> list[str]:
    problems = []
    extra = sorted(set(ran) - set(expected))
    missing = sorted(set(expected) - set(ran))
    if extra:
        problems.append(f"seatbelt ran flows nobody staged: {', '.join(extra)}")
    if missing:
        problems.append(f"staged flows did not run: {', '.join(missing)}")
    return problems


def _verdict_for(raw: str, flows: list[Mapping[str, Any]], passed: tuple[str, ...]) -> tuple[str, list[str]]:
    statuses = {flow.get("status") for flow in flows}
    if raw == DO_NOT_MERGE and "red" in statuses:
        return DO_NOT_MERGE, []
    if "blocked" in statuses:
        return INCONCLUSIVE, ["a flow was blocked, so it never judged the app"]
    if not raw:
        return INCONCLUSIVE, ["seatbelt's verdict was missing or unknown"]
    if raw in (MERGE, CAUTION) and not passed:
        return INCONCLUSIVE, ["no flow passed, so a MERGE here would rest on nothing"]
    if raw == MERGE and len(passed) != len(flows):
        # seatbelt 0.0.1 never says merge beside a flow that did not pass; a run.json
        # that does is inconsistent, and the shim does not vouch for it.
        return INCONCLUSIVE, ["seatbelt said MERGE while a flow did not pass"]
    return raw, []


def _well_formed_flows(run: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """The run's flows when every one has a text id and a text status; None otherwise."""
    flows = run.get("flows", [])
    if not isinstance(flows, list):
        return None
    for flow in flows:
        if not (isinstance(flow, Mapping) and isinstance(flow.get("id"), str)
                and isinstance(flow.get("status"), str)):
            return None
    return flows


def parse_run(run: Mapping[str, Any], expected_ids: Collection[str]) -> Report:
    """Turn seatbelt's run.json into a Report, refusing to pass anything it cannot vouch for.

    The run.json is seatbelt's own account: a compromised seatbelt could report every
    staged flow as passed. These checks bound what it can claim, not whether the claim
    is true, which is why the verdict is advice and never a merge gate.
    """
    flows = _well_formed_flows(run)
    reasons = run.get("verdictReasons", [])
    if flows is None or not isinstance(reasons, list):
        return inconclusive("run.json is malformed: its flows or reasons are not the expected shape")
    passed = tuple(f["id"] for f in flows if f["status"] == "green")
    not_passed = tuple(f["id"] for f in flows if f["status"] != "green")
    raw = _SEATBELT_VERDICTS.get(str(run.get("verdict")), "")
    problems = _coverage_problems([f["id"] for f in flows], expected_ids)
    verdict, notes = (INCONCLUSIVE, problems) if problems else _verdict_for(raw, flows, passed)
    return Report(verdict, tuple(notes + [str(r) for r in reasons]), passed, not_passed, raw)


def inconclusive(reason: str) -> Report:
    """A Report for a run that produced nothing readable: a crash, a timeout, no run.json."""
    return Report(INCONCLUSIVE, (reason,), (), (), "")


def summary_line(report: Report) -> str:
    """One escaped line for a terminal or a PR body. Never raw text from report.html."""
    reasons = "; ".join(report.reasons) or "no reasons given"
    passed = ", ".join(report.passed) or "none"
    line = (
        f"seatbelt (advisory): {report.verdict} -- passed: {passed}; "
        f"not passed: {len(report.not_passed)}; {reasons}"
    )
    # seatbelt writes the reasons: no control character of its may reach a terminal or a PR.
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", line)


def cli_path(seatbelt_home: Path) -> Path:
    return seatbelt_home / "node_modules" / "getseatbelt" / "dist" / "cli.js"


def verify_install(seatbelt_home: Path, pinned: str = PINNED_CLI_SHA256) -> Path:
    """Return the seatbelt command, or refuse if dist/cli.js is not the reviewed one."""
    cli = cli_path(seatbelt_home)
    if not cli.is_file():
        raise ShimError(f"getseatbelt is not installed in {seatbelt_home}: run grip-seatbelt install")
    digest = hashlib.sha256(cli.read_bytes()).hexdigest()
    if digest != pinned:
        raise ShimError(
            f"{cli} hashes to {digest[:16]}, not the reviewed {pinned[:16]}: "
            "refusing to run unreviewed code"
        )
    return seatbelt_home / "node_modules" / ".bin" / "seatbelt"


def browser_ready(browsers: Path, *, headed: bool) -> bool:
    """True when Playwright finished installing the pinned Chromium build for this mode."""
    name = "chromium" if headed else "chromium_headless_shell"
    return (browsers / f"{name}-{PINNED_CHROMIUM_REVISION}" / "INSTALLATION_COMPLETE").is_file()


def newest_run_json(run_dir: Path) -> Path | None:
    """seatbelt names each artifact folder by its start time, so the last one sorts last."""
    found = sorted((run_dir / ".seatbelt" / "artifacts").glob("*/run.json"))
    return found[-1] if found else None
