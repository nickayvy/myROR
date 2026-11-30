"""Wire models for the network panel (see service.py for the events)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DeviceKind = Literal["mirror", "phone", "source"]
# alive/suspect/down: the φ-accrual detector's verdict. left: closed its socket cleanly.
# connected: connected but does not send heartbeats (no detector). idle: an audio source
# that is paused, so silence is expected.
DeviceState = Literal["alive", "suspect", "down", "left", "connected", "idle"]


class DeviceHealth(BaseModel):
    id: str
    kind: DeviceKind
    name: str
    state: DeviceState
    phi: float | None = None  # suspicion level; None until the detector is armed
    last_heard_ms: float | None = None  # ms since the last heartbeat
    interval_ms: float | None = None  # mean heartbeat interval
    interval_std_ms: float | None = None
    beats: int = 0
    rtt_ms: float | None = None  # from time.sync / heartbeat acks, when reported
    offset_ms: float | None = None
    since_ms: float = 0.0  # ms in the current state


class WifiInfo(BaseModel):
    link_quality: float | None = None  # /proc/net/wireless "link", usually out of 70
    signal_dbm: float | None = None


class NetSample(BaseModel):
    t: float  # server wall clock, ms
    iface: str | None = None
    rx_kbps: float = 0.0
    tx_kbps: float = 0.0
    rx_pps: float = 0.0
    tx_pps: float = 0.0
    errors: int = 0  # errs + drops on the interface during this interval
    wifi: WifiInfo | None = None


class NetSnapshot(BaseModel):
    iface: str | None = None
    interval_ms: float = 1000.0
    history: list[NetSample] = Field(default_factory=list)
    devices: list[DeviceHealth] = Field(default_factory=list)
    note: str = ""
