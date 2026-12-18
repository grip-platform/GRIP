"""lib/call_usage.py -- the token usage of the model calls made on this thread, until taken.

The /connect team run's cost brake (lib/connect_meter.py) reserves a call's worst case
before it is sent and settles it to the call's real cost afterwards. A transport's return
value carries no usage, and changing that would ripple through every caller and test, so
the two layers that see a provider's raw response note it here instead:

- sovereign_council.provider_call, for the council's HTTP seats;
- hal_llm_adapter._grip_infer_call and _gateway_call, for HAL.

A response with a usage block notes the block. A call whose billing is unknown, because
it timed out, lost its connection or returned no usage, notes None, and a settler must
then keep the worst case. One request can make several calls (HAL retries with a bigger
budget, or falls to the gateway), so every call is kept until taken.

Per thread, so parallel coders never read each other's calls. Bounded: past MAX_CALLS
untaken notes, the thread's record collapses to one unknown entry, so a long-lived
thread that never takes cannot grow it, and nothing settles on a partial record.
Nothing here is persisted.

The meter also marks its thread while a call it makes runs (:func:`metering`). Inside
that mark, hal_llm_adapter does not send a pin HAL refused with provider_pin_violation,
which may follow an attempt HAL paid for, again through HAL's gateway: one reservation
stands for one paid attempt, and the caller's next rung takes over with a reservation of
its own (GRIP#10881). An unknown_model refusal still goes, because HAL billed nothing.
"""

from __future__ import annotations

import contextlib
import sys
import threading
from typing import Iterator

# One module object, whatever name it is imported by: sovereign_council imports its
# neighbours bare (``import call_usage``) and /connect imports ``lib.call_usage``. Two
# objects would keep two thread-local stores, and a note would never reach its reader.
for _name in ("call_usage", "lib.call_usage"):
    sys.modules.setdefault(_name, sys.modules[__name__])

MAX_CALLS = 64
_LOCAL = threading.local()


def add(usage) -> None:
    """Note one provider response: its usage block, or None when its billing is unknown."""
    calls = getattr(_LOCAL, "calls", None)
    if calls is None:
        calls = _LOCAL.calls = []
    if len(calls) >= MAX_CALLS:
        calls[:] = [None]
        return
    calls.append(dict(usage) if isinstance(usage, dict) and usage else None)


def take() -> list:
    """Every call noted on this thread since the last take, oldest first, and clear them."""
    calls = getattr(_LOCAL, "calls", None) or []
    _LOCAL.calls = []
    return calls


@contextlib.contextmanager
def metering() -> Iterator[None]:
    """Mark this thread as making a metered call until the block ends, by an error too.
    A nested block ends by restoring the mark it found, so it never clears an outer one."""
    outer = getattr(_LOCAL, "metering", False)
    _LOCAL.metering = True
    try:
        yield
    finally:
        _LOCAL.metering = outer


def metered() -> bool:
    """Whether a /connect meter is metering a call on this thread."""
    return getattr(_LOCAL, "metering", False)
