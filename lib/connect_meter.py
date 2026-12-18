"""lib/connect_meter.py -- the cost brake on a /connect team run's metered calls.

V>> decided on 2026-12-14 that every metered call a team run makes reserves its worst case
before it is sent, against the team-run cap (``team_run_cap_usd`` in
config/connect-roles.json: 10 USD). A HAL rung that sends no output cap, as Kimi's and
DeepSeek's did, now sends TEAM_OUTPUT_CAP, 32,768 tokens like Carbon's, so every worst case
is a number.

A call's worst case is its prompt's bytes at the input list price plus its output cap at the
output list price, which is how v1 reserves a seat (lib/connect_roles.Budget). A byte-level
tokenizer never makes a token from less than one byte, so the bytes bound the tokens. The
prices are HAL's published list (lib/hal/cost_tracker.list_price). The caps are the ones the
transports send:

- the council's per-seat cap, for the model the seat actually sends (``http_model_for``,
  which honours a ``GRIP_COUNCIL_MODEL_<SEAT>`` override);
- the chat transport's CHAT_MAX_TOKENS;
- the judge's cap;
- the advisor's speaker cap.

A call on a subscription (claude-p, codex), or on a council seat with a flat fee (the Qwen
Token Plan, ``sovereign_council.flat_fee``), spends no money per call and reserves nothing.
A metered call with no list price is refused, never priced at zero.

Once a call returns, its reservation is settled to what it really cost, from the usage its
provider reported (lib/call_usage.py): what it did not spend goes back to the budget, so a
large run does not fill the cap with worst cases nobody paid. Output tokens are read at
the largest of three readings (billed_tokens), so a count of hidden thinking can only raise
the bill. A call with no usage, or with any unknown bill behind it, keeps its worst case.
One reservation stands for one paid attempt: while the call runs, a pin HAL refuses with
provider_pin_violation, which may follow an attempt HAL paid for, is not sent again through
HAL's gateway (GRIP#10881).

A run that has been stopped or vetoed sends no further call. The meter asks the run's brakes
before every call and raises Stopped, which the meeting's and the coders' handlers let
through, so the meeting or the coder ends there (GRIP#10685). While a call runs, the meter
applies the brakes to its thread (lib/run_brakes.py), so a subscription seat it starts
(claude -p, codex exec) is ended within POLL_S seconds of a stop, or five more if it ignores
SIGTERM, and raises Stopped too (GRIP#10770). An HTTP call already sent runs to its read
timeout and is settled like any other.

A refused call fails like any failed call: a coder's or a mind's ladder falls to its next
rung, and an advisor drops out. A refused judge returns an unusable verdict instead of
raising, because the meeting's judge loop does not catch exceptions, so the meeting moves on
to its next judge.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import math
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NamedTuple, Optional

_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT), str(_ROOT / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import call_usage  # noqa: E402
from lib import roundtable  # noqa: E402
from lib import run_brakes  # noqa: E402
from lib import sovereign_council as sc  # noqa: E402
from lib import ultrathink_trio as trio  # noqa: E402
from lib.connect_roles import Budget, BudgetRefused, Stopped  # noqa: E402

#: The output cap a team run's HAL rung sends when it has none of its own (V>> 2026-12-14).
TEAM_OUTPUT_CAP = 32_768
#: Transports that run on a subscription: no money per call, so nothing to reserve.
SUBSCRIPTIONS = frozenset({"claude-p", "codex"})


#: More tokens than any single call could bill: the largest context windows hold a few
#: million. A count beyond it is unknown, so the worst case stands, and no product of a
#: count and a listed price can overflow a float (AGORA on GRIP#10825).
MAX_TOKENS = 10 ** 9


class Bill(NamedTuple):
    """What the calls behind one reservation really cost at list price, in micro-USD, and
    the [input, output] tokens of each call it was reckoned from."""

    micro: int
    tokens: list[list[int]]


@dataclass(frozen=True)
class Call:
    """What one metered call may cost: its model's list prices and the cap it sends."""

    who: str
    model: str
    max_out: int
    price_in: float
    price_out: float

    def worst_micro(self, prompt: str) -> int:
        return math.ceil(len(prompt.encode("utf-8")) * self.price_in + self.max_out * self.price_out)

    def bill(self, usages: list) -> Optional[Bill]:
        """What the calls behind one reservation really cost, or None when there were none
        or any of them has an unknown bill."""
        tokens = [billed_tokens(usage) for usage in usages]
        if not tokens or None in tokens:
            return None
        micro = math.ceil(sum(tin * self.price_in + out * self.price_out for tin, out in tokens))
        return Bill(micro, [[tin, out] for tin, out in tokens])

    def entry(self, prompt: str, cost: int) -> dict:
        """The ledger's line for this call: who, model, the prompt's size and the cap it was
        priced by, and its worst case, so a reader can recompute it. Never the prompt."""
        return {"who": self.who, "model": self.model, "prompt_bytes": len(prompt.encode("utf-8")),
                "max_out": self.max_out, "worst_micro": cost}


_UNKNOWN = object()


def _tokens(value, absent=_UNKNOWN):
    """A token count: a non-negative whole number up to :data:`MAX_TOKENS`. Missing gives
    ``absent``. Anything else (text, a negative, a fraction, a bool, NaN or infinity, which
    json.loads accepts, or a count no call could bill) is unknown, and an unknown count must
    never be read as zero, which would refund real spend (GRIP#10722 review)."""
    if value is None:
        return absent
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _UNKNOWN
    if isinstance(value, float) and not math.isfinite(value):  # an int is finite, and isfinite
        return _UNKNOWN  # would overflow on one too large for a float (GRIP#10724)
    if value < 0 or value != int(value) or value > MAX_TOKENS:
        return _UNKNOWN
    return int(value)


def _first(usage: dict, *keys):
    """The first of ``keys`` the block holds, or None."""
    return next((usage[key] for key in keys if key in usage), None)


def billed_tokens(usage) -> Optional[tuple]:
    """(input, output) tokens a provider bills for one call, from its usage block, or None
    when the bill is unknown: no block, no input or output count, or any count that is not
    a whole number. Output is the largest of three readings, so a count of hidden thinking
    can only raise it: the completion's count; the total less the input, which still
    counts thinking a provider leaves out of the completion; and the completion plus any
    reasoning count reported beside it, which counts it twice where the completion already
    holds it. Twice is the safe direction for a brake."""
    if not isinstance(usage, dict):
        return None
    details = _first(usage, "completion_tokens_details", "output_tokens_details")
    beside = details.get("reasoning_tokens") if isinstance(details, dict) else None
    counts = [_tokens(_first(usage, "input_tokens", "prompt_tokens")),
              _tokens(_first(usage, "output_tokens", "completion_tokens")),
              _tokens(usage.get("total_tokens"), 0)]
    counts += [_tokens(value, 0) for value in (beside, usage.get("reasoning_tokens"), usage.get("thinking"),
                                               usage.get("thinking_tokens"))]
    if any(count is _UNKNOWN for count in counts):
        return None
    tin, out, total, *reasoning = counts
    return tin, max(out, total - tin, out + sum(reasoning))


def priced(who: str, model: str, max_out: int) -> Call:
    """The call's price, or BudgetRefused when its worst case cannot be a number."""
    from lib.hal.cost_tracker import list_price

    price = list_price(model)
    if not price:
        raise BudgetRefused(f"{who}: {model} has no list price, so its worst case is unknown")
    if max_out <= 0:
        raise BudgetRefused(f"{who}: {model} sends no output cap, so its worst case is unbounded")
    return Call(who, model, max_out, float(price[0]), float(price[1]))


def capped(rung):
    """A HAL rung with no output cap gets TEAM_OUTPUT_CAP. Any other rung is unchanged."""
    if rung.transport == "hal" and not rung.max_out:
        return dataclasses.replace(rung, max_out=TEAM_OUTPUT_CAP)
    return rung


def rung_call(rung) -> Optional[Call]:
    """What a call on ``rung`` may cost, or None for a rung on a subscription. A transport
    this does not know is priced by the rung's own cap, which refuses it when it has none."""
    if rung.transport in SUBSCRIPTIONS:
        return None
    if rung.transport == "council":
        return seat_call(rung.label, rung.target, trio.council_max_tokens(rung.target))
    if rung.transport == "chat":
        return priced(rung.label, rung.model, roundtable.CHAT_MAX_TOKENS)
    return priced(rung.label, rung.model, rung.max_out)


def seat_call(who: str, seat: str, max_out: int) -> Optional[Call]:
    """What a call on council ``seat`` may cost, priced at the model it actually sends, or
    None when the seat has a flat fee (GRIP#10716, Codex)."""
    if sc.flat_fee(seat):
        return None
    return priced(who, sc.http_model_for(seat), max_out)


class Meter:
    """Reserves every metered call of one team-run step against the run's budget, and keeps
    a ledger of what it reserved: who, model, cap and worst case, never a prompt.

    ``stop_reason`` is the run's brakes, and it has no default (GRIP#10770). A meter built
    without them would never stop its calls, so a construction site that forgets them, or
    passes something that cannot be called, is a TypeError at once rather than a run that
    ignores its stop marker and its veto."""

    def __init__(self, budget: Budget, *, stop_reason: Callable[[], str]) -> None:
        if not callable(stop_reason):  # None would fail only at the first call (AGORA, GRIP#10814)
            raise TypeError("Meter needs the run's brakes: stop_reason is a "  # its type, never its value
                            f"{type(stop_reason).__name__}, which cannot be called")
        self.budget = budget
        self._stop_reason = stop_reason  # the run's brakes: why it must stop, or ""
        self._ledger: list = []
        self._lock = threading.Lock()

    def reserve(self, call: Call, prompt: str) -> dict:
        """Reserve the call's worst case, or raise BudgetRefused; returns its ledger line."""
        entry = call.entry(prompt, self.budget.reserve_micro(call.who, call.worst_micro(prompt)))
        with self._lock:
            self._ledger.append(entry)
        return entry

    def settle(self, call: Call, entry: dict, usages: list) -> None:
        """Settle a reservation to what its calls really cost, when every one reported it.
        Otherwise the worst case stands."""
        bill = call.bill(usages)
        if bill is None:
            return
        with self._lock:  # the budget and the ledger move together, from what is held now
            self.budget.adjust_micro(bill.micro - entry.get("settled_micro", entry["worst_micro"]))
            entry["settled_micro"] = bill.micro
            entry["billed_tokens"] = bill.tokens  # so a reader can recompute the settled figure

    def _metered(self, call: Optional[Call], prompt: str, invoke: Callable):
        """Refuse once the run has a reason to stop. Otherwise reserve, make the call with the
        run's brakes applied to this thread and the thread marked as metering, and settle it
        to the usage noted on this thread. The mark keeps a refusal HAL may have paid an
        attempt for from being sent again through HAL's gateway, so one reservation stands for
        one paid attempt (GRIP#10881)."""
        why = self._stop_reason()
        if why:
            raise Stopped(why)
        entry = self.reserve(call, prompt) if call is not None else None
        call_usage.take()  # only this call's responses count
        try:
            # A seat it starts ends on a stop, and a refusal HAL may have paid for is not re-sent.
            with run_brakes.applied(self._stop_reason), call_usage.metering():
                result = invoke()
        except BaseException:
            call_usage.take()  # a failed call's notes never outlive it; its worst case stands
            raise
        if entry is not None:
            self._settle_keeping_the_answer(call, entry, call_usage.take())
        return result

    def _settle_keeping_the_answer(self, call: Call, entry: dict, usages: list) -> None:
        """Settle a call that has answered. An error while reckoning its bill must never cost
        that answer (AGORA on GRIP#10827): the worst case stands, and the ledger line names the
        error's type, so the failure shows in the run's record instead of passing silently."""
        try:
            self.settle(call, entry, usages)
        except Exception as exc:  # noqa: BLE001 -- the answer is paid for; keep it
            with self._lock:
                entry["settle_error"] = type(exc).__name__

    def ledger(self) -> list:
        """A copy of the ledger, nested token lists included, so a reader cannot change it."""
        with self._lock:
            return copy.deepcopy(self._ledger)

    def total(self) -> int:
        """What this step holds against the budget: each call's settled cost, or its worst
        case when it was not settled. Summed under the lock, with no copy of the ledger."""
        with self._lock:
            return sum(entry.get("settled_micro", entry["worst_micro"]) for entry in self._ledger)

    def transports(self, base=None) -> dict:
        """The trio's transports, or ``base``, each reserving before it calls."""
        return {kind: functools.partial(self._rung, fn) for kind, fn in trio.resolve_transports(base).items()}

    def _rung(self, fn: Callable, rung, prompt: str):
        rung = capped(rung)
        return self._metered(rung_call(rung), prompt, lambda: fn(rung, prompt))

    def consult(self, base: Optional[Callable] = None) -> Callable:
        """The meeting's advisor call, reserving first. A refusal raises, and the meeting
        goes on without the advisor."""
        live = base or sc.consult_advisor

        def advisor(prompt: str, name: str, t0: float) -> dict:
            call = seat_call(f"advisor {name}", name, sc.speaker_max_tokens(name))
            return self._metered(call, sc.advisor_prompt(prompt), lambda: live(prompt, name, t0))

        return advisor

    def judge(self, base: Optional[Callable] = None) -> Callable:
        """The meeting's judge call, reserving first. A refusal returns an unusable verdict,
        so the meeting moves on to its next judge."""
        live = base or sc.judge

        def judge(prompt: str, results: list, name: str) -> dict:
            try:
                call = seat_call(f"judge {name}", name, sc.judge_max_tokens(name))
                return self._metered(call, sc.judge_prompt(prompt, results),
                                     lambda: live(prompt, results, name))
            except BudgetRefused as exc:
                return {"best": "", "synthesis": "", "judge_model": sc.model_of(name), "judge_ok": False,
                        "judge_finish_reason": "refused", "judge_truncated": False,
                        "judge_error": str(exc)[:300]}

        return judge
