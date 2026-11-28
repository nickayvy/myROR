"""Interface bandwidth from the kernel's counters, the same numbers Task Manager or
`ip -s link` show: /proc/net/dev (bytes/packets/errors per interface), /proc/net/route
(which interface carries the default route) and /proc/net/wireless (Wi-Fi link quality
and signal). Plain file reads: no root, no subprocess, cheap enough for 1 Hz on a Pi.

Counters only grow, so throughput is the delta between two reads over the elapsed time.
On 32-bit kernels (older Raspberry Pi OS) they are 32 bits and wrap at 4 GiB, about every
9 minutes at 60 Mbit/s, so a smaller value is taken as a wrap when the previous value
fits in 32 bits, and as a counter reset (interface re-created) otherwise.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from netmon.model import NetSample, WifiInfo

U32 = 1 << 32
HISTORY_LEN = 120
MAX_GAP_S = 5.0  # longer between samples (e.g. nobody watching): restart the baseline
SKIP = ("lo",)


@dataclass(frozen=True)
class Counters:
    rx_bytes: int
    rx_packets: int
    rx_errs: int
    rx_drop: int
    tx_bytes: int
    tx_packets: int
    tx_errs: int
    tx_drop: int


def parse_dev(text: str) -> dict[str, Counters]:
    out: dict[str, Counters] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue  # the two header lines have "|" but no ":" before the numbers
        name, _, rest = line.partition(":")
        f = rest.split()
        if len(f) < 16:
            continue
        try:
            n = [int(x) for x in f[:16]]
        except ValueError:
            continue
        out[name.strip()] = Counters(n[0], n[1], n[2], n[3], n[8], n[9], n[10], n[11])
    return out


def default_iface(route_text: str) -> str | None:
    """Interface of the default route (destination 0.0.0.0, flag RTF_UP) with the lowest
    metric."""
    best: tuple[int, str] | None = None
    for line in route_text.splitlines()[1:]:
        f = line.split()
        if len(f) < 7:
            continue
        try:
            dest, flags, metric = int(f[1], 16), int(f[3], 16), int(f[6])
        except ValueError:
            continue
        if dest == 0 and flags & 0x1 and (best is None or metric < best[0]):
            best = (metric, f[0])
    return best[1] if best else None


def parse_wireless(text: str) -> dict[str, WifiInfo]:
    """/proc/net/wireless: 'wlan0: 0000   58.  -52.  -256 ...' (link, level dBm, noise)."""
    out: dict[str, WifiInfo] = {}
    for line in text.splitlines()[2:]:
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        f = rest.split()
        if len(f) < 3:
            continue
        try:
            link = float(f[1].rstrip("."))
            level = float(f[2].rstrip("."))
        except ValueError:
            continue
        # Older drivers report level as an unsigned byte (e.g. 204 = -52 dBm)
        if level > 63:
            level -= 256
        out[name.strip()] = WifiInfo(link_quality=link, signal_dbm=level)
    return out


WRAP_WINDOW = 1 << 30  # a real 32-bit wrap leaves the old value within this of 2^32


def delta(new: int, old: int) -> int:
    if new >= old:
        return new - old
    if U32 - WRAP_WINDOW <= old < U32:
        return new + U32 - old  # 32-bit wrap: the old value was close to the top
    # Counters reset (interface re-created). On a 64-bit kernel a counter below 4 GiB
    # that goes down is a reset too, not a wrap, or it would show a multi-Gbit spike.
    return new


class IfSampler:
    def __init__(self, proc: Path = Path("/proc"), clock=time.monotonic) -> None:
        self.proc = proc
        self.clock = clock
        self._prev: dict[str, Counters] | None = None
        self._prev_t: float | None = None
        self.history: deque[NetSample] = deque(maxlen=HISTORY_LEN)
        self._hist_lock = threading.Lock()  # sample() runs in a worker thread
        self.iface: str | None = None
        self.note = ""

    def _read(self, name: str) -> str:
        try:
            return (self.proc / "net" / name).read_text()
        except OSError:
            return ""

    def history_list(self) -> list[NetSample]:
        with self._hist_lock:
            return list(self.history)

    def reset(self) -> None:
        self._prev = None
        self._prev_t = None

    def sample(self, wall_ms: float) -> NetSample | None:
        """Read the counters; returns a sample once there is a previous read to diff."""
        text = self._read("dev")
        if not text:
            self.note = "/proc/net/dev is not readable on this system"
            return None
        now = self.clock()
        cur = parse_dev(text)
        prev, prev_t = self._prev, self._prev_t
        self._prev, self._prev_t = cur, now
        if prev is None or prev_t is None or not (0 < now - prev_t <= MAX_GAP_S):
            return None
        dt = now - prev_t
        iface = default_iface(self._read("route"))
        if iface not in cur:
            # no default route: show the busiest real interface instead
            moved = {n: delta(c.rx_bytes, prev[n].rx_bytes) + delta(c.tx_bytes, prev[n].tx_bytes)
                     for n, c in cur.items() if n in prev and n not in SKIP}
            iface = max(moved, key=moved.get) if moved else None
        self.iface = iface
        if iface is None or iface not in prev:
            return None  # interface just appeared: next read has a baseline
        c, p = cur[iface], prev[iface]
        errors = sum(delta(a, b) for a, b in (
            (c.rx_errs, p.rx_errs), (c.rx_drop, p.rx_drop),
            (c.tx_errs, p.tx_errs), (c.tx_drop, p.tx_drop)))
        s = NetSample(
            t=wall_ms, iface=iface,
            rx_kbps=round(delta(c.rx_bytes, p.rx_bytes) * 8 / 1000 / dt, 2),
            tx_kbps=round(delta(c.tx_bytes, p.tx_bytes) * 8 / 1000 / dt, 2),
            rx_pps=round(delta(c.rx_packets, p.rx_packets) / dt, 1),
            tx_pps=round(delta(c.tx_packets, p.tx_packets) / dt, 1),
            errors=errors,
            wifi=parse_wireless(self._read("wireless")).get(iface),
        )
        with self._hist_lock:
            self.history.append(s)
        self.note = ""
        return s
