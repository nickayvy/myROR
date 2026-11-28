"""NetMonService (`services.netmon`): host bandwidth and device heartbeats for the
network panel (mirror module MMM-NetPulse, phone screen /network).

WebSocket, topic "netmon" ({"type": "subscribe", "topics": ["netmon"]}):

    netmon.snapshot  NetSnapshot          once on subscribing: the last 120 s of samples
                                          plus devices, so a chart is full at once
    netmon.sample    NetSample + devices  every second while anyone is subscribed
    netmon.devices   list[DeviceHealth]   immediately when a device changes state
                                          (alive -> suspect -> down, left, joined)

Heartbeats come in on the same socket (routers/ws.py): {"type": "heartbeat", "seq", "t"}
every 2 s from any client, answered with "heartbeat.ack". Devices are evaluated four times
a second, so a state change is pushed within 250 ms of the detector crossing a threshold
rather than on the next 1 s tick. The interface counters are only read while someone is
subscribed.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
from typing import Any

from netmon.heartbeat import HeartbeatRegistry, mono_ms
from netmon.ifstats import IfSampler
from netmon.model import NetSnapshot

log = logging.getLogger(__name__)


def now_ms() -> float:
    return time.time() * 1000.0

TOPIC = "netmon"
TICK_S = 0.25
SAMPLE_EVERY = 4  # ticks: 1 Hz


class NetMonService:
    def __init__(self, services: Any, sampler: IfSampler | None = None) -> None:
        self.services = services
        self.registry = HeartbeatRegistry()
        self.sampler = sampler or IfSampler()
        self._task: asyncio.Task | None = None
        self._ids = itertools.count(1)

    def new_id(self, kind: str, device_id: str | None) -> str:
        """Unique per connection, so a quick reconnect never overwrites the new socket's
        entry with the old one's departure."""
        tag = (device_id or "local")[-6:]
        return f"{kind}-{tag}-{next(self._ids)}"

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="netmon.loop")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None

    def snapshot(self) -> NetSnapshot:
        t = now_ms()
        return NetSnapshot(iface=self.sampler.iface,
                           history=[s for s in self.sampler.history_list() if t - s.t <= 125_000],
                           devices=self.registry.snapshot(mono_ms()), note=self.sampler.note)

    def devices_json(self) -> list[dict]:
        return [d.model_dump(mode="json") for d in self.registry.snapshot(mono_ms())]

    async def _loop(self) -> None:
        hub = self.services.hub
        for tick in itertools.count():
            await asyncio.sleep(TICK_S)
            try:
                t = now_ms()
                changed = self.registry.evaluate(mono_ms())
                watching = hub.subscribers(TOPIC) > 0
                if tick % SAMPLE_EVERY == 0:
                    if not watching:
                        self.sampler.reset()
                        continue
                    sample = await asyncio.to_thread(self.sampler.sample, t)
                    if sample is not None:
                        body = sample.model_dump(mode="json")
                        body["devices"] = self.devices_json()
                        await hub.broadcast("netmon.sample", body, topic=TOPIC)
                        continue  # devices went out with the sample
                if changed and watching:
                    await hub.broadcast("netmon.devices", self.devices_json(), topic=TOPIC)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the panel alive
                log.exception("netmon tick failed")


def get_netmon(services: Any) -> NetMonService:
    svc = getattr(services, "netmon", None)
    if svc is None:
        svc = NetMonService(services)
        services.netmon = svc
    return svc
