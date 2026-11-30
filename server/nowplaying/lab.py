"""Stream lab: a simulated music stream that really crosses the network stack.

Used when NOWPLAYING_SOURCE=sim (the default with mock hardware), so the Now Playing card,
the measurements and the phone's "network lab" can be developed and demonstrated without
an iPhone or a Pi. Nothing in here is faked at the measurement layer:

    sender ──UDP datagrams──▶ [NetEm: loss, delay, jitter, bandwidth cap] ──▶ receiver
       ▲                                                                       │
       └──────────── receiver reports (RTCP-style, also UDP, also NetEm) ◀─────┘

- The sender paces one audio frame every FRAME_MS (like RTP audio), sized for the current
  bitrate tier. Each datagram carries a 16-bit sequence number, an RTP timestamp at
  CLOCK_RATE and the sender's send time.
- NetEm is a small Linux-netem-like link emulator on the event loop: Bernoulli or bursty
  (Gilbert-Elliott) loss, base latency plus random jitter (which reorders packets), and a
  token-bucket bandwidth cap with a bounded queue (tail drop) — what a congested Wi-Fi hop
  looks like.
- The receiver measures with nowplaying.meter.RtpMeter (RFC 3550 loss, jitter, extended
  sequence numbers) and once a second sends a receiver report back: fraction lost,
  buffer level, receive rate and the timestamp echo used for RTT (RFC 3550 LSR/DLSR).
- The sender runs adaptive bitrate on those reports: down a tier on loss or a draining
  buffer, back up after a run of clean reports.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import socket
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass

from nowplaying.artwork import ArtworkStore
from nowplaying.meter import RtpMeter
from nowplaying.model import HISTORY_LEN, Peer, Playback, StreamStats, Track, now_ms

log = logging.getLogger(__name__)

FRAME_MS = 20
CLOCK_RATE = 48000
TIERS_KBPS = (96, 160, 256, 320)
# seq u16, rtp ts u32, sender send time (µs, u64), tier index u8
MEDIA = struct.Struct("!HIQB")
# fraction lost f32, extended max seq u32, buffer ms f32, rate kbps f32,
# echoed sender time µs u64, delay since that packet arrived µs u32
REPORT = struct.Struct("!fIffQI")
REPORT_INTERVAL_S = 1.0
CLEAN_REPORTS_TO_STEP_UP = 8
RESUME_HOLD_S = 1.5
PROBE_BACKOFF_MAX = 64  # clean reports required after a failed probe (doubles each time)
QUEUE_LIMIT_S = 0.4  # bandwidth-cap queue; packets that would wait longer are dropped


def _us() -> int:
    return int(time.monotonic() * 1_000_000)


def _mono_ms() -> float:
    # The receiver measures on the monotonic clock: a wall-clock step (NTP) in the middle of
    # a stream must not show up as a jitter spike or a stall.
    return time.monotonic() * 1000.0


@dataclass
class Impairment:
    loss_pct: float = 0.0
    burst: bool = False  # Gilbert-Elliott bursty loss instead of independent drops
    latency_ms: float = 4.0
    jitter_ms: float = 1.0
    bandwidth_kbps: float = 0.0  # 0 = unlimited

    def clamp(self) -> Impairment:
        self.loss_pct = min(max(self.loss_pct, 0.0), 60.0)
        self.latency_ms = min(max(self.latency_ms, 0.0), 2000.0)
        self.jitter_ms = min(max(self.jitter_ms, 0.0), 500.0)
        self.bandwidth_kbps = min(max(self.bandwidth_kbps, 0.0), 100_000.0)
        return self


PRESETS: dict[str, Impairment] = {
    "lan": Impairment(),
    "far_wifi": Impairment(loss_pct=1.0, latency_ms=25, jitter_ms=18),
    "congested": Impairment(loss_pct=2.0, latency_ms=60, jitter_ms=40, bandwidth_kbps=200),
    "lossy": Impairment(loss_pct=12.0, burst=True, latency_ms=15, jitter_ms=10),
    "edge": Impairment(loss_pct=3.0, latency_ms=180, jitter_ms=80, bandwidth_kbps=110),
}


class NetEm:
    """Schedules datagrams through an emulated link instead of sending them at once."""

    def __init__(self, imp: Impairment, rng: random.Random, *, shape: bool = True) -> None:
        self.imp = imp
        self.rng = rng
        self.shape = shape  # apply the bandwidth cap (off for the small report path)
        self._link_free_at = 0.0
        self._bad = False  # Gilbert-Elliott state
        self.sent = 0
        self.dropped_loss = 0
        self.dropped_queue = 0
        self._handles: set[asyncio.TimerHandle] = set()

    def _lose(self) -> bool:
        p = self.imp.loss_pct / 100.0
        if p <= 0:
            self._bad = False
            return False
        if not self.imp.burst:
            return self.rng.random() < p
        # Two-state Markov chain with mean burst length 4 and long-run loss rate p:
        # P(bad->good) = 1/4, P(good->bad) = p/(1-p) * 1/4; drop every packet while bad.
        r = 0.25
        q = min(1.0, p / max(1e-9, 1 - p) * r)
        self._bad = (self.rng.random() >= r) if self._bad else (self.rng.random() < q)
        return self._bad

    def submit(self, transport: asyncio.DatagramTransport, data: bytes, addr) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._lose():
            self.dropped_loss += 1
            return
        depart = now
        if self.shape and self.imp.bandwidth_kbps > 0:
            start = max(now, self._link_free_at)
            if start - now > QUEUE_LIMIT_S:
                self.dropped_queue += 1
                return
            self._link_free_at = start + len(data) * 8 / (self.imp.bandwidth_kbps * 1000.0)
            depart = self._link_free_at
        delay = (self.imp.latency_ms + self.rng.uniform(0, self.imp.jitter_ms)) / 1000.0
        handle: asyncio.TimerHandle | None = None

        def fire() -> None:
            self._handles.discard(handle)  # type: ignore[arg-type]
            if not transport.is_closing():
                transport.sendto(data, addr)
                self.sent += 1

        handle = loop.call_at(depart + delay, fire)
        self._handles.add(handle)

    def cancel(self) -> None:
        for h in self._handles:
            h.cancel()
        self._handles.clear()


class _Recv(asyncio.DatagramProtocol):
    def __init__(self, on_datagram: Callable[[bytes, tuple], None]) -> None:
        self.on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr) -> None:
        self.on_datagram(data, addr)


# Fictional catalogue for the simulator (title, artist, album, seconds, two colours)
CATALOGUE = [
    ("Glass Weather", "The Halyards", "Low Pressure", 214, "#ff7a59", "#5b2a86"),
    ("Morning Static", "Juno Vale", "Signal / Noise", 187, "#21d4fd", "#2152ff"),
    ("Packet Loss Lullaby", "Ninefold", "Retransmit", 241, "#f9d423", "#e65c00"),
    ("Slow Start", "Cassia & the Window", "Congestion Avoidance", 199, "#43e97b", "#038c6e"),
    ("Half-Open", "Ostrava Lights", "Three-Way Handshake", 226, "#fa709a", "#5f2c82"),
]


def cover_svg(title: str, artist: str, c1: str, c2: str) -> bytes:
    initials = "".join(w[0] for w in title.split()[:2]).upper()
    esc = artist.replace("&", "&amp;").replace("<", "&lt;")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600" width="600" height="600">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{c1}"/>'
        f'<stop offset="1" stop-color="{c2}"/></linearGradient></defs>'
        '<rect width="600" height="600" fill="url(#g)"/>'
        '<circle cx="420" cy="180" r="140" fill="#fff" fill-opacity=".12"/>'
        f'<text x="48" y="500" font-family="Helvetica,Arial,sans-serif" font-size="170" '
        f'font-weight="700" fill="#fff" fill-opacity=".92">{initials}</text>'
        f'<text x="52" y="560" font-family="Helvetica,Arial,sans-serif" font-size="30" '
        f'fill="#fff" fill-opacity=".8">{esc}</text></svg>'
    ).encode()


class StreamLab:
    """Owns the sockets, the sender, the receiver, ABR and the simulated playback."""

    name = "sim"
    transport_label = "Simulated RTP over UDP (loopback, emulated link)"
    codec_label = "Opus-like frames · 20 ms"

    def __init__(self, artwork: ArtworkStore, on_change: Callable[[], None], *,
                 seed: int | None = None, autoplay: bool = True) -> None:
        self.artwork = artwork
        self.on_change = on_change
        self.rng = random.Random(seed)
        self.imp = Impairment()
        self.preset = "lan"
        self.down = NetEm(self.imp, self.rng)
        self.up = NetEm(self.imp, self.rng, shape=False)
        self.meter = RtpMeter(clock_rate=CLOCK_RATE)
        self.tier = len(TIERS_KBPS) - 1
        self.autoplay = autoplay
        self._clean_reports = 0
        self._clean_needed = CLEAN_REPORTS_TO_STEP_UP
        self._last_step_up = -1e9
        self._hold_until = 0.0
        self.history: deque[float] = deque(maxlen=HISTORY_LEN)
        self.events: deque[str] = deque(maxlen=6)
        self.rtt_ms: float | None = None
        self._last_report: dict | None = None
        self._last_rr = None
        self._traffic = False
        self._send_t: asyncio.DatagramTransport | None = None
        self._recv_t: asyncio.DatagramTransport | None = None
        self._recv_addr = None
        self._send_addr = None
        self._tasks: list[asyncio.Task] = []
        self._seq = 0
        self._t0_us = _us()
        # receiver-side state for the timestamp echo (RTCP LSR/DLSR)
        self._last_sender_us = 0
        self._last_sender_arrival_us = 0
        # playback
        self.index = 0
        self.playback = Playback(state="stopped")
        self.track = Track()
        self._covers: list[str] = [self.artwork.put(cover_svg(t, a, c1, c2), "image/svg+xml")
                                   for t, a, _al, _d, c1, c2 in CATALOGUE]

    # -- lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            self._recv_t, _ = await loop.create_datagram_endpoint(
                lambda: _Recv(self._on_media), local_addr=("127.0.0.1", 0),
                family=socket.AF_INET)
            self._send_t, _ = await loop.create_datagram_endpoint(
                lambda: _Recv(self._on_report), local_addr=("127.0.0.1", 0),
                family=socket.AF_INET)
        except BaseException:
            for tr in (self._send_t, self._recv_t):
                if tr is not None:
                    tr.close()
            self._send_t = self._recv_t = None
            raise
        self._recv_addr = self._recv_t.get_extra_info("sockname")
        self._send_addr = self._send_t.get_extra_info("sockname")
        self._load(0)
        if self.autoplay:
            self.play()
            self._hold_until = 0.0  # a fresh stream has no half-empty window to forgive
        self._tasks = [asyncio.create_task(self._sender(), name="nowplaying.lab.sender"),
                       asyncio.create_task(self._reporter(), name="nowplaying.lab.reporter")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []
        self.down.cancel()
        self.up.cancel()
        for tr in (self._send_t, self._recv_t):
            if tr is not None:
                tr.close()
        self._send_t = self._recv_t = None

    # -- playback ---------------------------------------------------------------

    def _load(self, index: int) -> None:
        self.index = index % len(CATALOGUE)
        title, artist, album, secs, _c1, _c2 = CATALOGUE[self.index]
        self.track = Track(title=title, artist=artist, album=album, duration_ms=secs * 1000.0,
                           artwork_url=self._covers[self.index])

    def position_ms(self) -> float:
        return self.playback.position_at(now_ms())

    def play(self) -> None:
        if self.playback.state == "playing":
            return
        self.playback = Playback(state="playing", position_ms=self.playback.position_ms,
                                 anchor_ms=now_ms())
        # The first reports after (re)starting describe a half-empty window and a buffer
        # that is still pre-rolling, not the link: don't adapt on them.
        self._hold_until = max(self._hold_until, time.monotonic() + RESUME_HOLD_S)
        self._clean_reports = 0
        self.on_change()

    def pause(self) -> None:
        if self.playback.state != "playing":
            return
        self.playback = Playback(state="paused", position_ms=self.position_ms(), anchor_ms=now_ms())
        self.meter.pause_playout()
        self.on_change()

    def skip(self, delta: int) -> None:
        state = "playing" if self.playback.state != "paused" else "paused"
        if delta < 0 and self.position_ms() > 3000:
            pass  # "previous" within the first 3 s goes back a track; later it restarts
        else:
            self._load(self.index + delta)
        self.playback = Playback(state=state, position_ms=0.0, anchor_ms=now_ms())
        self.on_change()

    def seek(self, position_ms: float) -> None:
        dur = self.track.duration_ms or 0.0
        pos = min(max(0.0, position_ms), max(0.0, dur - 500))
        self.playback = Playback(state=self.playback.state, position_ms=pos, anchor_ms=now_ms())
        self.on_change()

    def _tick_track_end(self) -> None:
        dur = self.track.duration_ms
        if dur and self.playback.state == "playing" and self.position_ms() >= dur:
            self._load(self.index + 1)
            self.playback = Playback(state="playing", position_ms=0.0, anchor_ms=now_ms())
            self.on_change()

    # -- impairment -------------------------------------------------------------

    def set_impairment(self, preset: str | None = None, **fields) -> Impairment:
        changes = {k: v for k, v in fields.items() if v is not None}
        if preset is not None:
            if preset not in PRESETS:
                raise ValueError(f"unknown preset {preset!r}")
            base = asdict(PRESETS[preset])
        else:
            base = asdict(self.imp)
        base.update(changes)
        new = Impairment(**base).clamp()
        # mutate in place: the NetEms hold a reference
        for k, v in asdict(new).items():
            setattr(self.imp, k, v)
        match = [name for name, p in PRESETS.items() if asdict(p) == asdict(self.imp)]
        self.preset = match[0] if match else "custom"
        self._clean_needed = CLEAN_REPORTS_TO_STEP_UP  # the link changed: probe afresh
        return self.imp

    # -- sender -----------------------------------------------------------------

    async def _sender(self) -> None:
        loop = asyncio.get_running_loop()
        nxt = loop.time()
        while True:
            nxt += FRAME_MS / 1000.0
            delay = nxt - loop.time()
            if delay < -0.5:  # the loop stalled; don't send a burst to catch up
                nxt = loop.time()
            elif delay > 0:
                await asyncio.sleep(delay)
            try:
                self._tick_track_end()
                if self.playback.state != "playing" or self._send_t is None:
                    continue
                kbps = TIERS_KBPS[self.tier]
                payload = int(kbps * 1000 / 8 * FRAME_MS / 1000)
                now_us = _us()
                rtp = ((now_us - self._t0_us) * CLOCK_RATE // 1_000_000) & 0xFFFFFFFF
                head = MEDIA.pack(self._seq & 0xFFFF, rtp, now_us, self.tier)
                self._seq += 1
                self.down.submit(self._send_t, head + bytes(max(0, payload - MEDIA.size)),
                                 self._recv_addr)
            except Exception:  # noqa: BLE001 - one bad frame must not silence the stream
                log.exception("stream lab sender")

    def _on_report(self, data: bytes, _addr) -> None:
        if len(data) < REPORT.size:
            return
        frac, _ext, buf, rate, echo_us, dlsr_us = REPORT.unpack_from(data)
        if echo_us:
            self.rtt_ms = max(0.0, (_us() - echo_us - dlsr_us) / 1000.0)
        self._last_report = {"fraction": frac, "buffer_ms": buf, "rate": rate}
        self._adapt(frac, buf, rate)

    def _adapt(self, frac: float, buf: float, rate: float) -> None:
        if self.playback.state != "playing":
            return
        now = time.monotonic()
        target = TIERS_KBPS[self.tier]
        starved = rate > 0 and rate < 0.8 * target
        reason = ""
        if frac > 0.05:
            reason = f"loss {frac * 100:.0f}%"
        elif buf >= 0 and buf < 120:
            reason = f"buffer {buf:.0f} ms"
        elif starved:
            reason = f"throughput {rate:.0f} kbps"
        if reason and now >= self._hold_until:
            self._clean_reports = 0
            if now - self._last_step_up < 20.0:
                # the last step up did not hold: the next probe waits twice as long, or a
                # link that can't carry the next tier would flap every ~10 s
                self._clean_needed = min(self._clean_needed * 2, PROBE_BACKOFF_MAX)
            if self.tier > 0:
                self.tier -= 1
                self._note(f"{target}→{TIERS_KBPS[self.tier]} kbps · {reason}")
            self._hold_until = now + 3.0
        elif not reason:
            self._clean_reports += 1
            if now - self._last_step_up > 20.0:
                self._clean_needed = CLEAN_REPORTS_TO_STEP_UP  # the last probe held
            if self._clean_reports >= self._clean_needed and self.tier < len(TIERS_KBPS) - 1:
                self.tier += 1
                self._clean_reports = 0
                self._last_step_up = now
                self._note(f"{target}→{TIERS_KBPS[self.tier]} kbps · link clean")

    def _note(self, text: str) -> None:
        self.events.append(f"{time.strftime('%H:%M:%S')} {text}")

    # -- receiver ---------------------------------------------------------------

    def _on_media(self, data: bytes, _addr) -> None:
        if len(data) < MEDIA.size:
            return
        seq, rtp, sent_us, _tier = MEDIA.unpack_from(data)
        # stragglers still in flight after a pause count for loss but not for playout
        self.meter.on_packet(seq, rtp, len(data), _mono_ms(),
                             playout=self.playback.state == "playing")
        self._last_sender_us = sent_us
        self._last_sender_arrival_us = _us()
        self._traffic = True

    def traffic_seen(self) -> bool:
        """True if media arrived since the last call (the source's heartbeat)."""
        seen, self._traffic = self._traffic, False
        return seen

    async def _reporter(self) -> None:
        while True:
            await asyncio.sleep(REPORT_INTERVAL_S)
            try:
                t = _mono_ms()
                rep = self.meter.report(t)
                self.history.append(round(rep.bitrate_kbps, 1))
                self._last_rr = rep
                if self.playback.state != "playing" or self._recv_t is None:
                    continue
                buf = rep.buffer_ms
                if buf is None or self.meter.prerolling(t):
                    buf = -1.0  # unknown: a filling pre-roll buffer is not a draining one
                dlsr = (_us() - self._last_sender_arrival_us) if self._last_sender_us else 0
                pkt = REPORT.pack(rep.fraction_lost, rep.extended_max_seq & 0xFFFFFFFF, buf,
                                  rep.bitrate_kbps, self._last_sender_us,
                                  min(max(dlsr, 0), 0xFFFFFFFF))
                self.up.submit(self._recv_t, pkt, self._send_addr)
            except Exception:  # noqa: BLE001
                log.exception("stream lab reporter")

    # -- views ------------------------------------------------------------------

    def peer(self) -> Peer:
        return Peer(name="Stream lab", address="127.0.0.1", agent="nowplaying.lab")

    def stats(self) -> StreamStats:
        rep = self._last_rr
        playing = self.playback.state == "playing"
        return StreamStats(
            transport=self.transport_label,
            codec=self.codec_label,
            bitrate_kbps=round(rep.bitrate_kbps, 1) if rep else None,
            history_kbps=list(self.history),
            target_kbps=float(TIERS_KBPS[self.tier]) if playing else None,
            rtt_ms=round(self.rtt_ms, 1) if self.rtt_ms is not None else None,
            jitter_ms=round(rep.jitter_ms, 2) if rep else None,
            loss_pct=round(rep.fraction_lost * 100, 2) if rep else None,
            packets_received=rep.received if rep else None,
            packets_lost=rep.cumulative_lost if rep else None,
            reordered=rep.reordered if rep else None,
            buffer_ms=round(rep.buffer_ms, 0) if rep and rep.buffer_ms is not None else None,
            underruns=rep.underruns if rep else None,
            bytes_received=None,
            quality_events=list(self.events),
            note="",  # the lab panel shows the preset itself
        )

    def lab_state(self) -> dict:
        return {"preset": self.preset, "impairment": asdict(self.imp),
                "presets": {k: asdict(v) for k, v in PRESETS.items()},
                "tiers_kbps": list(TIERS_KBPS), "tier_kbps": TIERS_KBPS[self.tier],
                "netem": {"sent": self.down.sent, "dropped_loss": self.down.dropped_loss,
                          "dropped_queue": self.down.dropped_queue}}
