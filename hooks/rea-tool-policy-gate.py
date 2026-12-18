#!/usr/bin/env python3
"""
REA Tool Policy Gate -- PreToolUse Hook
=======================================
Capability lock for the REA reverse-engineering MCP server, attached opt-in per
launch (``mcp-servers/rea/mcp.json`` -> ``mcp-servers/rea/start.sh``).

Why a gate exists at all: REA's tools analyse UNTRUSTED content, and a few of
them run that content -- a captured process scenario executes the target, a
browser or Electron scenario opens it, a native-UI observation screenshots a
live window, an extraction writes an untrusted archive's contents to disk.
Strings inside a hostile binary can steer the agent toward exactly those calls.
``rules/untrusted-content-capability-lock.md`` requires an allowlist whose
unknown names degrade to fewer capabilities.

Why the gate is narrow: ``rules/full-power-stop-override.md``. Inspection tools
read bytes the agent could read with ``cat``; they pass untouched. Runtime tools
ask for explicit approval in a normal interactive session. The operator can
pre-authorise a trusted full-tool launch with ``GRIP_REA_ALLOW_RUNTIME=1``.
``bypassPermissions`` has no approval prompt, so runtime calls remain denied
there. An unrecognised permission mode also denies because it has no confirmed
prompt.

Gate logic (single responsibility):
  1. Fire only on tool names starting with ``mcp__rea__``
  2. Classify via lib/rea_tool_policy.py (read / runtime / unknown)
  3. read     -> allow silently
  4. runtime  -> allow with the trusted-launch switch; otherwise ASK in a known
     interactive permission mode, or DENY when no prompt is confirmed
  5. unknown  -> DENY (an unclassified tool is a newer REA than the policy
     knows; classify it, never widen by default)
  6. Unreadable payload -> DENY. The matcher routes only ``mcp__rea__*`` calls
     here, so a payload this hook cannot parse means the harness changed its
     event shape under a capability lock. The registry declares
     ``failure_mode: closed`` and the binding carries ``onFailure: block`` for
     the same reason.
  7. Audit every runtime decision and every unknown/malformed denial to
     logs/rea-tool-policy-gate.jsonl. An ``ask`` row records only the hook's
     question, never an operator's answer. The log write is fail-open.

Escape hatch (rules/gate-resolution-escape-hatch.md, Invariant 1): the denied
set is ``mcp__rea__*`` only. Every resolution -- answer the prompt, re-launch
with the switch, classify the tool with Edit, or use a non-REA tool -- lies
outside it. Not yolo-relaxable: bypass mode is exactly where hostile content
must not obtain a silent runtime approval.
"""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.hook_response import emit, pretool_decision  # noqa: E402
from lib.rea_tool_policy import (  # noqa: E402
    PREFIX,
    allow_runtime_from_env,
    approval_reason,
    bare_name,
    deny_reason,
    tool_class,
)

AUDIT_LOG_ENV = "GRIP_REA_GATE_AUDIT_LOG"
_DEFAULT_AUDIT_LOG = Path(__file__).resolve().parent.parent / "logs" / "rea-tool-policy-gate.jsonl"
_PROMPT_MODES = frozenset({"default", "acceptEdits", "plan"})


def _permission_mode(value) -> str:
    """A missing mode is the harness's normal interactive default."""
    if value is None or value == "":
        return "default"
    return value if isinstance(value, str) else "invalid"


def _audit(environ, *, tool, tool_class_name, decision, permission_mode, basis, reason, tool_input=None):
    """Append one decision row without recording arguments or claiming an answer."""
    try:
        override = (environ.get(AUDIT_LOG_ENV) or "").strip()
        log = Path(override) if override else _DEFAULT_AUDIT_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        keys = sorted(tool_input.keys()) if isinstance(tool_input, dict) else []
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "tool": tool,
                "class": tool_class_name,
                "decision": decision,
                "permission_mode": permission_mode,
                "basis": basis,
                "argument_keys": keys,
                "reason": reason[:400],
            }, ensure_ascii=False, sort_keys=True) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def evaluate(tool_name, tool_input, environ, permission_mode="default"):
    """Return ``(decision, reason)`` for a gated REA call, else ``None``."""
    if not isinstance(tool_name, str) or not tool_name.startswith(PREFIX):
        return None
    kind = tool_class(tool_name)
    mode = _permission_mode(permission_mode)
    if kind == "read":
        return None
    if kind == "runtime" and allow_runtime_from_env(environ):
        _audit(environ, tool=bare_name(tool_name), tool_class_name=kind,
               decision="allow", permission_mode=mode, basis="trusted_launch",
               reason="trusted launch carried GRIP_REA_ALLOW_RUNTIME=1", tool_input=tool_input)
        return None
    if kind == "runtime" and mode in _PROMPT_MODES:
        decision, basis, reason = "ask", "operator_approval_required", approval_reason(tool_name)
    else:
        decision = "deny"
        basis = "unknown_capability" if kind == "unknown" else "no_confirmed_prompt"
        reason = deny_reason(tool_name)
    _audit(environ, tool=bare_name(tool_name), tool_class_name=kind,
           decision=decision, permission_mode=mode, basis=basis,
           reason=reason, tool_input=tool_input)
    return decision, reason


UNREADABLE_REASON = (
    "[GRIP] REA tool policy gate could not read the PreToolUse payload, so the "
    "call is refused (a capability lock fails closed). Fix the payload shape "
    "or the hook (hooks/rea-tool-policy-gate.py); Edit is not gated here."
)


def _read_event():
    """A complete PreToolUse event, or None when stdin does not carry one."""
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, ValueError):
        return None
    if not isinstance(event, dict):
        return None
    if not isinstance(event.get("tool_name"), str) or not event["tool_name"].strip():
        return None
    if not isinstance(event.get("tool_input"), dict):
        return None
    return event


def main():
    # _read_event rejects a non-dict tool_input. The unreadable branch audits
    # directly and never calls evaluate; a valid event with tool_input={} does.
    event = _read_event()
    if event is None:
        _audit(os.environ, tool=None, tool_class_name="unreadable", decision="deny",
               permission_mode="unknown", basis="unreadable_payload", reason=UNREADABLE_REASON)
        emit(pretool_decision("deny", UNREADABLE_REASON))
        sys.exit(0)
    verdict = evaluate(event.get("tool_name"), event.get("tool_input"), os.environ,
                       event.get("permission_mode"))
    if verdict:
        decision, reason = verdict
        emit(pretool_decision(decision, reason))
        sys.exit(0)


if __name__ == "__main__":
    main()
