"""Wire models for Now Playing. Every timestamp is server wall-clock milliseconds since the
epoch (float), so a client that knows its clock offset (see `time.sync` in routers/ws.py)
can place `playback.anchor_ms` on its own clock and run the progress bar locally.

    position now = playback.position_ms + (server_now_ms - playback.anchor_ms) * rate
"""

from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, Field

PlayState = Literal["playing", "paused", "stopped"]


def now_ms() -> float:
    return time.time() * 1000.0


class Track(BaseModel):
    title: str = ""
    artist: str = ""
    album: str = ""
    duration_ms: float | None = None
    # /api/nowplaying/artwork/<sha256>.<ext>: content-addressed, cacheable forever
    artwork_url: str | None = None


class Playback(BaseModel):
    state: PlayState = "stopped"
    position_ms: float = 0.0
    anchor_ms: float = Field(default_factory=now_ms)
    rate: float = 1.0

    def position_at(self, t_ms: float) -> float:
        if self.state != "playing":
            return self.position_ms
        return self.position_ms + max(0.0, t_ms - self.anchor_ms) * self.rate


class Peer(BaseModel):
    """The device streaming to the mirror."""

    name: str = ""  # e.g. "Nick's iPhone" (shairport `snam`)
    address: str = ""  # its IP (shairport `clip`)
    agent: str = ""  # client user agent (shairport `snua`)


class NowPlaying(BaseModel):
    source: Literal["off", "sim", "airplay"] = "off"
    active: bool = False  # false: hide the card
    track: Track = Field(default_factory=Track)
    playback: Playback = Field(default_factory=Playback)
    peer: Peer = Field(default_factory=Peer)
    transport: str = ""  # "AirPlay 2 · buffered", "Simulated RTP/UDP", ...
    controls: bool = False  # true when play/pause/next can be sent from the phone
    version: int = 0  # bumped on every change; clients drop older versions
    server_time_ms: float = Field(default_factory=now_ms)


class ClientLink(BaseModel):
    """What one WebSocket subscriber reported about its own link (time.sync results)."""

    kind: str
    id: str
    rtt_ms: float | None = None
    offset_ms: float | None = None
    age_s: float = 0.0


class StreamStats(BaseModel):
    at_ms: float = Field(default_factory=now_ms)
    transport: str = ""
    codec: str = ""
    # Measured receive rate over the last second, and its history (one sample per second,
    # oldest first, at most HISTORY_LEN).
    bitrate_kbps: float | None = None
    history_kbps: list[float] = Field(default_factory=list)
    target_kbps: float | None = None  # what the sender is trying to send (ABR tier)
    delivery_kbps: float | None = None  # kernel TCP delivery-rate estimate (AirPlay)
    rtt_ms: float | None = None
    jitter_ms: float | None = None  # RFC 3550 interarrival jitter
    loss_pct: float | None = None  # last report interval
    packets_received: int | None = None
    packets_lost: int | None = None  # cumulative, RFC 3550 style (expected - received)
    reordered: int | None = None
    buffer_ms: float | None = None  # media buffered ahead of the playout point
    underruns: int | None = None
    retrans: int | None = None  # TCP retransmits (AirPlay 2 buffered audio)
    bytes_received: int | None = None
    quality_events: list[str] = Field(default_factory=list)  # newest last, "320→160 kbps: loss 9%"
    clients: list[ClientLink] = Field(default_factory=list)
    note: str = ""


HISTORY_LEN = 60
