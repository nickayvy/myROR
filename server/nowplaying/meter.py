"""Receiver-side stream measurement, after RFC 3550 (RTP) section 6.4 and appendix A.

`RtpMeter.on_packet(seq, rtp_ts, size, arrival_ms)` for every datagram, then `report()`
once per interval gives what an RTCP receiver report carries (fraction lost since the
last report, cumulative lost, extended highest sequence number, interarrival jitter)
plus the receive bitrate and a playout-buffer estimate.

Sequence numbers are 16-bit and wrap; they are extended to 32 bits with a cycle count
(A.1). Duplicates and late (reordered) packets are counted but not double-counted.
Jitter (A.8) is J += (|D| - J) / 16 where D is the change in transit time between
consecutive packets, computed in milliseconds rather than RTP units.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

SEQ_MOD = 1 << 16
MAX_DROPOUT = 3000
MAX_MISORDER = 100


@dataclass
class Report:
    fraction_lost: float  # 0..1 over the last interval
    cumulative_lost: int
    extended_max_seq: int
    jitter_ms: float
    received: int
    reordered: int
    duplicates: int
    bitrate_kbps: float
    buffer_ms: float | None
    underruns: int


class ByteRate:
    """Bytes received over a sliding window, in kbit/s."""

    def __init__(self, window_ms: float = 1000.0) -> None:
        self.window_ms = window_ms
        self._samples: deque[tuple[float, int]] = deque()
        self._bytes = 0

    def add(self, t_ms: float, n: int) -> None:
        self._samples.append((t_ms, n))
        self._bytes += n
        self._trim(t_ms)

    def kbps(self, t_ms: float) -> float:
        self._trim(t_ms)
        return self._bytes * 8 / self.window_ms  # bits per ms == kbit/s

    def _trim(self, t_ms: float) -> None:
        while self._samples and self._samples[0][0] <= t_ms - self.window_ms:
            self._bytes -= self._samples.popleft()[1]


class RtpMeter:
    def __init__(self, clock_rate: int = 48000, playout_delay_ms: float = 250.0) -> None:
        self.clock_rate = clock_rate
        self.playout_delay_ms = playout_delay_ms
        self.rate = ByteRate()
        self.reset()

    def reset(self) -> None:
        self.base_seq: int | None = None
        self.max_seq = 0
        self.cycles = 0
        self.received = 0
        self.reordered = 0
        self.duplicates = 0
        self.jitter_ms = 0.0
        self._last_transit: float | None = None
        self._last_ts: int | None = None  # previous RTP timestamp (u32)
        self._ts_ext = 0  # RTP timestamp extended across u32 wraps (every ~25 h at 48 kHz)
        self._expected_prior = 0
        self._received_prior = 0
        self._seen: deque[int] = deque(maxlen=512)  # recent extended seqs (dup check)
        self._seen_set: set[int] = set()
        # playout: media time (ms) at which playback started, and the wall time it did
        self._first_media_ms: float | None = None
        self._playout_start_ms: float | None = None
        self._max_media_ms = 0.0
        self.underruns = 0
        self._underrun = False

    # -- per packet -----------------------------------------------------------

    def on_packet(self, seq: int, rtp_ts: int, size: int, arrival_ms: float,
                  *, playout: bool = True) -> None:
        """`playout=False` still counts the packet for loss and rate but keeps it out of the
        jitter and playout-buffer estimates (stragglers arriving after an intentional
        pause would otherwise restart the playout clock and look like an underrun)."""
        seq &= 0xFFFF
        ext = self._extend(seq)
        if ext is None:
            return
        if ext in self._seen_set:
            self.duplicates += 1
            return
        if ext < self.extended_max:
            self.reordered += 1
        if self.base_seq is not None and ext < self.base_seq:
            # late packet from before the first one we saw: widen the expected range, or it
            # would count as received without ever having been expected
            self.base_seq = ext
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(ext)
        self._seen_set.add(ext)
        self.received += 1
        self.rate.add(arrival_ms, size)

        # RTP timestamps are u32: unwrap with a signed delta to the previous one
        rtp_ts &= 0xFFFFFFFF
        if self._last_ts is None:
            self._ts_ext = rtp_ts
        else:
            d = (rtp_ts - self._last_ts) & 0xFFFFFFFF
            self._ts_ext += d - (1 << 32) if d >= 1 << 31 else d
        self._last_ts = rtp_ts
        if not playout:
            return
        media_ms = self._ts_ext * 1000.0 / self.clock_rate
        transit = arrival_ms - media_ms
        if self._last_transit is not None:
            d = abs(transit - self._last_transit)
            self.jitter_ms += (d - self.jitter_ms) / 16.0
        self._last_transit = transit

        if self._first_media_ms is None:
            self._first_media_ms = media_ms
            self._playout_start_ms = arrival_ms + self.playout_delay_ms
        self._max_media_ms = max(self._max_media_ms, media_ms + 20.0)

    def _extend(self, seq: int) -> int | None:
        if self.base_seq is None:
            self.base_seq = seq
            self.max_seq = seq
            return seq
        udelta = (seq - self.max_seq) % SEQ_MOD
        if udelta == 0:
            return self.cycles + seq  # duplicate of the newest
        if udelta < MAX_DROPOUT:
            if seq < self.max_seq:
                self.cycles += SEQ_MOD  # wrapped
            self.max_seq = seq
            return self.cycles + seq
        if udelta <= SEQ_MOD - MAX_MISORDER:
            # A huge jump: the sender restarted. Resynchronise (A.1 does this after two
            # sequential packets; one is enough for our purposes).
            self.reset()
            return self._extend(seq)
        # Late, reordered packet from before max_seq (counted in on_packet)
        cycles = self.cycles - SEQ_MOD if seq > self.max_seq else self.cycles
        return cycles + seq

    # -- per report interval -------------------------------------------------

    @property
    def extended_max(self) -> int:
        return self.cycles + self.max_seq

    def report(self, now_ms: float) -> Report:
        if self.base_seq is None:
            expected = 0
        else:
            expected = self.extended_max - self.base_seq + 1
        lost = max(0, expected - self.received)
        exp_int = expected - self._expected_prior
        rec_int = self.received - self._received_prior
        self._expected_prior = expected
        self._received_prior = self.received
        lost_int = exp_int - rec_int
        fraction = lost_int / exp_int if exp_int > 0 and lost_int > 0 else 0.0
        return Report(
            fraction_lost=fraction,
            cumulative_lost=lost,
            extended_max_seq=self.extended_max,
            jitter_ms=self.jitter_ms,
            received=self.received,
            reordered=self.reordered,
            duplicates=self.duplicates,
            bitrate_kbps=self.rate.kbps(now_ms),
            buffer_ms=self.buffer_ms(now_ms),
            underruns=self.underruns,
        )

    def prerolling(self, now_ms: float) -> bool:
        """True while the initial buffer is still filling (not a stall: the buffer level
        says nothing about the link yet)."""
        return (self._first_media_ms is not None and self._playout_start_ms is not None
                and now_ms < self._playout_start_ms and not self._underrun)

    def pause_playout(self) -> None:
        """The stream paused on purpose: the next packet pre-rolls again instead of the
        gap counting as an underrun."""
        self._first_media_ms = None
        self._playout_start_ms = None
        self._max_media_ms = 0.0
        self._last_transit = None
        self._underrun = False

    def buffer_ms(self, now_ms: float) -> float | None:
        """Media received ahead of the playout point. The playout clock starts
        `playout_delay_ms` after the first packet and then runs in real time; when the
        buffer empties that is an underrun (an audible stall) and the clock re-buffers."""
        if self._first_media_ms is None or self._playout_start_ms is None:
            return None
        if now_ms < self._playout_start_ms:  # pre-roll: filling the buffer
            return max(0.0, self._max_media_ms - self._first_media_ms)
        played = self._first_media_ms + (now_ms - self._playout_start_ms)
        ahead = self._max_media_ms - played
        if ahead <= 0:
            if not self._underrun:
                self.underruns += 1
                self._underrun = True
            # re-buffer: playback waits for the delay again from the newest media
            self._first_media_ms = self._max_media_ms
            self._playout_start_ms = now_ms + self.playout_delay_ms
            return 0.0
        self._underrun = False
        excess = ahead - (self.playout_delay_ms + 250.0)
        if excess > 0:
            # Adaptive playout: when the link got faster the buffer is deeper than it needs
            # to be (added latency); play slightly faster until it is back near the target.
            self._playout_start_ms -= excess * 0.1
        return ahead
