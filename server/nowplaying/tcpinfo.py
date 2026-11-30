"""Kernel TCP statistics for the AirPlay stream, from `ss -tinH dst <phone ip>`.

AirPlay 2 "buffered" audio (what iOS uses for music) arrives over TCP, so the kernel's
per-socket TCP_INFO (read by `ss` over netlink sock_diag, no root needed) is the honest
source for what the network is doing: bytes received (-> bitrate), smoothed RTT and its
variance, retransmits and the delivery rate. Sampled once a second while a stream is
active; nothing runs while idle.

`ss` output (one socket = a state line, then an indented info line):

    ESTAB 0 0 192.168.1.10:7000 192.168.1.20:52345
    \t cubic wscale:7,7 rto:204 rtt:3.2/1.1 ... bytes_received:45678 ... retrans:0/2 ...
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import time
from collections import deque
from dataclasses import dataclass
from ipaddress import ip_address

from nowplaying.model import HISTORY_LEN, StreamStats

log = logging.getLogger(__name__)

_KV = re.compile(r"(\w+):(\S+)")
_RATE = re.compile(r"delivery_rate (\d+(?:\.\d+)?)([KMG]?)bps")
MAX_SAMPLE_GAP_S = 5.0
_UNIT = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9}


@dataclass
class SockInfo:
    local: str
    peer: str
    bytes_received: int = 0
    rtt_ms: float | None = None
    rttvar_ms: float | None = None
    retrans_total: int = 0
    delivery_bps: float | None = None


def parse_ss(text: str) -> list[SockInfo]:
    out: list[SockInfo] = []
    cur: SockInfo | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            parts = line.split()
            # State Recv-Q Send-Q Local:Port Peer:Port [Process]
            if len(parts) >= 5:
                cur = SockInfo(local=parts[3], peer=parts[4])
                out.append(cur)
            else:
                cur = None
            continue
        if cur is None:
            continue
        kv = dict(_KV.findall(line))
        if "bytes_received" in kv and kv["bytes_received"].isdigit():
            cur.bytes_received = int(kv["bytes_received"])
        if "rtt" in kv:
            a, _, b = kv["rtt"].partition("/")
            try:
                cur.rtt_ms = float(a)
                cur.rttvar_ms = float(b) if b else None
            except ValueError:
                pass
        if "retrans" in kv:  # "unacked/total"
            tot = kv["retrans"].partition("/")[2]
            cur.retrans_total = int(tot) if tot.isdigit() else 0
        m = _RATE.search(line)
        if m:
            cur.delivery_bps = float(m.group(1)) * _UNIT[m.group(2)]
    return out


class TcpSampler:
    def __init__(self, ss_path: str | None = None) -> None:
        self.ss = ss_path if ss_path is not None else shutil.which("ss")
        self._last: dict[tuple[str, str], int] = {}
        self._last_t: float | None = None
        self.history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.bitrate_kbps: float | None = None
        self.socks: list[SockInfo] = []
        self.total_bytes = 0
        self.note = "" if self.ss else "install iproute2 (`ss`) for socket statistics"

    async def run_ss(self, addr: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            self.ss, "-tinH", "state", "established", "dst", addr,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 2.0)
        except BaseException:
            # timeout or cancellation: don't leave a hung `ss` (and its pipe) behind
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(proc.wait())
            raise
        return out.decode("utf-8", "replace")

    async def sample(self, addr: str) -> None:
        try:
            ip_address(addr)  # only ever pass a literal IP to the subprocess
        except ValueError:
            return
        if not self.ss:
            return
        try:
            text = await self.run_ss(addr)
        except Exception as e:  # noqa: BLE001
            self.note = f"ss failed: {e}"
            return
        try:
            socks = parse_ss(text)
        except Exception as e:  # noqa: BLE001 - odd `ss` output must not break the stats loop
            self.note = f"ss output not understood: {e}"
            return
        self.ingest(socks, time.monotonic())

    def ingest(self, socks: list[SockInfo], t: float) -> None:
        """Bitrate = sum of per-socket byte deltas. A socket seen for the first time only
        sets its baseline (so a long-lived connection doesn't show up as one huge spike)."""
        delta = 0
        seen: dict[tuple[str, str], int] = {}
        for s in socks:
            key = (s.local, s.peer)
            seen[key] = s.bytes_received
            prev = self._last.get(key)
            if prev is not None and s.bytes_received >= prev:
                delta += s.bytes_received - prev
        # After a long gap (the stream was idle, so nobody sampled) the byte delta spans the
        # whole gap: use it as a new baseline instead of a bogus average rate.
        if self._last_t is not None and 0 < t - self._last_t <= MAX_SAMPLE_GAP_S:
            self.bitrate_kbps = delta * 8 / 1000 / (t - self._last_t)
            self.history.append(round(self.bitrate_kbps, 1))
            self.total_bytes += delta
        self._last, self._last_t, self.socks = seen, t, socks

    def stats(self) -> StreamStats:
        busiest = max(self.socks, key=lambda s: s.bytes_received, default=None)
        rate = busiest.delivery_bps if busiest else None
        return StreamStats(
            bitrate_kbps=round(self.bitrate_kbps, 1) if self.bitrate_kbps is not None else None,
            history_kbps=list(self.history),
            rtt_ms=busiest.rtt_ms if busiest else None,
            jitter_ms=busiest.rttvar_ms if busiest else None,  # RTT variance stands in for jitter
            retrans=sum(s.retrans_total for s in self.socks) if self.socks else None,
            bytes_received=self.total_bytes,
            delivery_kbps=rate / 1000 if rate else None,
            note=self.note,
        )
