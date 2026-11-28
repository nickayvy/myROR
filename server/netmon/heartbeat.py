"""Device heartbeats with a φ-accrual failure detector.

A fixed timeout ("down after 5 s") is either too slow on a good link or too twitchy on a
bad one. The φ-accrual detector (Hayashibara et al., 2004; used by Cassandra and Akka)
instead learns each device's heartbeat rhythm: from the recent inter-arrival times it
models the next arrival as Normal(mean, std) and reports

    φ = -log10( P(a heartbeat arrives later than now | history) )

so φ = 1 means a 10 % chance the device is still fine and merely late, φ = 3 is 0.1 %,
φ = 8 is 1e-8. It rises smoothly with silence, and faster for a device whose heartbeats
have been regular. The normal tail uses the logistic approximation Akka uses,
1/(1+exp(-y(1.5976 + 0.070566 y²))), computed in log space so a long silence gives a
large finite φ instead of infinity.

States: alive (φ < SUSPECT_PHI), suspect, down (φ ≥ DOWN_PHI). A device that closes its
WebSocket cleanly is `left` straight away: telling a clean exit from a crash is the point.
A client that never sends {"type": "heartbeat"} is shown as `connected` (no detector), so
old clients are not falsely reported down.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

from netmon.model import DeviceHealth, DeviceKind, DeviceState

SUSPECT_PHI = 1.0
DOWN_PHI = 8.0
LEFT_TTL_MS = 15_000.0
DOWN_TTL_MS = 60_000.0
LN10 = math.log(10.0)


def mono_ms() -> float:
    """The registry's clock. Monotonic on purpose: a Pi without an RTC steps its wall clock
    by years when NTP first syncs, which as a heartbeat gap would mark every device down and
    then poison the learned rhythm."""
    return time.monotonic() * 1000.0


class PhiAccrual:
    def __init__(self, expected_ms: float = 2000.0, *, window: int = 100,
                 min_std_ms: float = 400.0, acceptable_pause_ms: float = 1000.0) -> None:
        self.min_std_ms = min_std_ms
        self.acceptable_pause_ms = acceptable_pause_ms
        self.intervals: deque[float] = deque(maxlen=window)
        # Bootstrap like Akka: two samples at mean ± mean/4, so a new device is judged
        # against the rhythm it promised instead of being suspect after its first beat.
        std = expected_ms / 4
        self.intervals.extend((expected_ms - std, expected_ms + std))
        self.last_ms: float | None = None
        self.samples = 0  # real intervals seen (excludes the two bootstrap values)

    def heartbeat(self, t_ms: float) -> None:
        if self.last_ms is not None:
            gap = t_ms - self.last_ms
            if gap <= 0:
                return  # duplicate or clock went backwards: not an interval
            self.intervals.append(gap)
            self.samples += 1
        self.last_ms = t_ms

    @property
    def mean(self) -> float:
        return sum(self.intervals) / len(self.intervals)

    @property
    def std(self) -> float:
        m = self.mean
        var = sum((x - m) ** 2 for x in self.intervals) / len(self.intervals)
        return math.sqrt(var)

    def phi(self, t_ms: float) -> float:
        if self.last_ms is None:
            return 0.0
        delta = t_ms - self.last_ms
        std = max(self.std, self.min_std_ms)
        y = (delta - self.mean - self.acceptable_pause_ms) / std
        a = y * (1.5976 + 0.070566 * y * y)
        # P(later) = 1/(1+exp(a));  φ = log10(1 + exp(a)), evaluated without overflow
        if a > 0:
            return (a + math.log1p(math.exp(-a))) / LN10
        return math.log1p(math.exp(a)) / LN10


@dataclass
class Device:
    id: str
    kind: DeviceKind
    name: str
    expected_ms: float
    joined_ms: float
    detector: PhiAccrual | None = None  # armed by the first explicit heartbeat
    beats: int = 0
    rtt_ms: float | None = None
    offset_ms: float | None = None
    state: DeviceState = "connected"
    state_since_ms: float = 0.0
    ended: str | None = None  # "left" or "lost" once the connection is gone
    idle: bool = False
    extra: dict = field(default_factory=dict)


class HeartbeatRegistry:
    def __init__(self) -> None:
        self.devices: dict[str, Device] = {}

    # -- membership ---------------------------------------------------------------

    def join(self, id_: str, kind: DeviceKind, name: str, now_ms: float,
             expected_ms: float = 2000.0) -> Device:
        d = Device(id=id_, kind=kind, name=name, expected_ms=expected_ms, joined_ms=now_ms,
                   state_since_ms=now_ms)
        self.devices[id_] = d
        return d

    def beat(self, id_: str, now_ms: float) -> None:
        d = self.devices.get(id_)
        if d is None or d.ended:
            return
        if d.detector is None:
            d.detector = PhiAccrual(d.expected_ms)
        if d.idle:
            d.detector.last_ms = None  # a beat while idle: the quiet gap is not an interval
        d.detector.heartbeat(now_ms)
        d.beats += 1

    def link(self, id_: str, rtt_ms: float | None, offset_ms: float | None) -> None:
        d = self.devices.get(id_)
        if d is not None:
            if rtt_ms is not None:
                d.rtt_ms = rtt_ms
            if offset_ms is not None:
                d.offset_ms = offset_ms

    def rename(self, id_: str, name: str) -> None:
        d = self.devices.get(id_)
        if d is not None and name:
            d.name = name

    def set_idle(self, id_: str, idle: bool, now_ms: float | None = None) -> None:
        d = self.devices.get(id_)
        if d is not None and d.idle != idle:
            d.idle = idle
            if not idle and now_ms is not None:
                # Silence while idle was expected: restart the clock from now instead of
                # judging it. Starting it (rather than clearing it) means a device that
                # never beats again after resuming still goes suspect and then down.
                if d.detector is None:
                    d.detector = PhiAccrual(d.expected_ms)
                d.detector.last_ms = now_ms
            elif not idle and d.detector is not None:
                d.detector.last_ms = None

    def unjudge(self, id_: str) -> None:
        """Stop judging a device (it is shown `connected`): its liveness can't be observed."""
        d = self.devices.get(id_)
        if d is not None:
            d.detector = None

    def end(self, id_: str, clean: bool) -> None:
        """The connection is gone. A clean close is `left`; anything else keeps whatever
        the detector concluded and ends as `down`."""
        d = self.devices.get(id_)
        if d is not None and not d.ended:
            d.ended = "left" if clean else "lost"

    def remove(self, id_: str) -> None:
        self.devices.pop(id_, None)

    # -- evaluation ---------------------------------------------------------------

    def _verdict(self, d: Device, now_ms: float) -> tuple[DeviceState, float | None]:
        if d.ended == "left":
            return "left", None
        phi = d.detector.phi(now_ms) if d.detector is not None else None
        if d.ended == "lost":
            return "down", phi
        if d.idle:
            return "idle", None
        if phi is None:
            return "connected", None
        if phi >= DOWN_PHI:
            return "down", phi
        if phi >= SUSPECT_PHI:
            return "suspect", phi
        return "alive", phi

    def evaluate(self, now_ms: float) -> bool:
        """Update states and evict old entries. True when anything visible changed."""
        changed = False
        for d in list(self.devices.values()):
            state, _ = self._verdict(d, now_ms)
            if state != d.state:
                d.state = state
                d.state_since_ms = now_ms
                changed = True
            age = now_ms - d.state_since_ms
            if (state == "left" and age > LEFT_TTL_MS) or (
                    state == "down" and d.ended and age > DOWN_TTL_MS):
                del self.devices[d.id]
                changed = True
        return changed

    def snapshot(self, now_ms: float) -> list[DeviceHealth]:
        out = []
        for d in self.devices.values():
            state, phi = self._verdict(d, now_ms)
            det = d.detector
            last = (now_ms - det.last_ms) if det is not None and det.last_ms is not None else None
            out.append(DeviceHealth(
                id=d.id, kind=d.kind, name=d.name, state=state,
                phi=round(min(phi, 99.0), 2) if phi is not None else None,
                last_heard_ms=round(last) if last is not None else None,
                interval_ms=round(det.mean) if det is not None and det.samples > 0 else None,
                interval_std_ms=round(det.std, 1) if det is not None and det.samples > 0 else None,
                beats=d.beats, rtt_ms=d.rtt_ms, offset_ms=d.offset_ms,
                since_ms=round(now_ms - d.state_since_ms),
            ))
        order = {"source": 0, "mirror": 1, "phone": 2}
        return sorted(out, key=lambda h: (order.get(h.kind, 9), h.name, h.id))
