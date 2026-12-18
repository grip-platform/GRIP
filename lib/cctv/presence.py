"""When to raise the people alert: a pure state machine with no I/O.

The capture app counts people once a second. The alert fires when ``need`` of
the last ``window`` one-second frames (3 of 5 by default) show ``min_people``
or more (2 by default). It fires once per occupation: the room must show fewer
than ``min_people`` for ``clear_seconds`` before it can fire again, and two
alerts are never closer than ``cooldown_seconds``. Voices never trigger it;
they only enrich the message.

A frame older than the window is forgotten, so a gap in the frames (the app
paused, the camera lost) can never complete a 3-of-5 from stale counts.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional, Tuple


@dataclass(frozen=True)
class Alert:
    t_ms: int
    people: int  # the largest count in the triggering window


@dataclass
class PresenceMachine:
    min_people: int = 2
    window: int = 5
    need: int = 3
    clear_seconds: int = 30
    cooldown_seconds: int = 300
    frame_seconds: float = 1.0
    _frames: Deque[Tuple[int, int]] = field(default_factory=deque)
    _armed: bool = True  # False while an alerted occupation lasts
    _below_since_ms: Optional[int] = None
    _last_alert_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if not 1 <= self.need <= self.window:
            raise ValueError("need must be between 1 and window")

    @property
    def occupied(self) -> bool:
        """True while an alert's occupation has not yet cleared."""
        return not self._armed

    def _forget_old(self, t_ms: int) -> None:
        horizon_ms = int((self.window + 0.5) * self.frame_seconds * 1000)
        while self._frames and t_ms - self._frames[0][0] > horizon_ms:
            self._frames.popleft()
        while len(self._frames) > self.window:
            self._frames.popleft()

    def _track_clearing(self, t_ms: int, people: int) -> None:
        if people >= self.min_people:
            self._below_since_ms = None
            return
        if self._below_since_ms is None:
            self._below_since_ms = t_ms
        if t_ms - self._below_since_ms >= self.clear_seconds * 1000:
            self._armed = True

    def observe(self, t_ms: int, people: int) -> Optional[Alert]:
        """Feed one frame's count; returns an Alert at the moment one is due."""
        self._frames.append((t_ms, people))
        self._forget_old(t_ms)
        if not self._armed:
            self._track_clearing(t_ms, people)
            return None
        hits = [count for _, count in self._frames if count >= self.min_people]
        if len(hits) < self.need:
            return None
        if self._last_alert_ms is not None and t_ms - self._last_alert_ms < self.cooldown_seconds * 1000:
            return None
        self._armed = False
        self._below_since_ms = None
        self._last_alert_ms = t_ms
        return Alert(t_ms=t_ms, people=max(hits))
