"""NowPlayingService: one per process (`services.nowplaying`). Owns the source, folds its
changes into a versioned `NowPlaying` snapshot and fans it out over the WebSocket hub.

Events (WebSocket, see mirror_api/ws.py for the envelope):

    nowplaying.state   NowPlaying       on every change (coalesced to one per loop turn),
                                        and once on subscribing
    nowplaying.stats   StreamStats      once a second, only while a stream is active and
                                        at least one client is subscribed

Both go only to clients subscribed to the "nowplaying" topic
({"type": "subscribe", "topics": ["nowplaying"]}).

Clients order `nowplaying.state` by `version` (a reconnect may deliver an older snapshot
after a newer event) and run the progress bar themselves from `playback` and their clock
offset, so the server never sends per-second position updates.

Each client's `time.sync` result (rtt, offset) is kept per connection and listed in
`stats.clients`, so the phone can show every subscriber's link, not just its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from nowplaying.artwork import ArtworkStore
from nowplaying.model import ClientLink, NowPlaying, StreamStats, now_ms

log = logging.getLogger(__name__)

TOPIC = "nowplaying"
STATS_INTERVAL_S = 1.0
LINK_TTL_S = 120.0


class NowPlayingService:
    def __init__(self, services: Any, mode: str) -> None:
        self.services = services
        self.mode = mode
        self.artwork = ArtworkStore()
        self.source: Any = None
        self.version = 0
        self._dirty = False
        self._task: asyncio.Task | None = None
        self._flushes: set[asyncio.Task] = set()  # strong refs: the loop only keeps weak ones
        self.links: dict[str, tuple[ClientLink, float]] = {}
        self.broadcasts = 0  # state events sent (tests)

    # -- lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        if self.mode == "sim":
            from nowplaying.lab import StreamLab

            self.source = StreamLab(self.artwork, self.changed)
        elif self.mode == "airplay":
            from nowplaying.shairport import AirPlaySource

            pipe = self.services.settings.shairport_metadata_pipe
            self.source = AirPlaySource(pipe, self.artwork, self.changed)
        else:
            return
        try:
            await self.source.start()
        except Exception:  # noqa: BLE001 - the card is optional; never stop the mirror API
            log.exception("now playing: source %s failed to start; running without it", self.mode)
            with contextlib.suppress(Exception):
                await self.source.stop()
            self.source = None
            return
        self._task = asyncio.create_task(self._stats_loop(), name="nowplaying.stats")
        log.info("now playing: source=%s", self.mode)

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._flushes) if t]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._task = None
        self._flushes.clear()
        if self.source is not None:
            await self.source.stop()

    # -- state ------------------------------------------------------------------

    def changed(self) -> None:
        """Called by sources (synchronously, from the event loop). Several changes in one
        loop turn (a metadata bundle) become one event."""
        self.version += 1
        if self._dirty:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop (unit tests): nothing to broadcast to, and
            return  # _dirty must stay False or no later change would ever be sent
        self._dirty = True
        task = loop.create_task(self._broadcast_state(), name="nowplaying.flush")
        self._flushes.add(task)
        task.add_done_callback(self._flushes.discard)

    async def _broadcast_state(self) -> None:
        await asyncio.sleep(0)
        self._dirty = False
        self.broadcasts += 1
        snap = self.snapshot().model_dump(mode="json")
        await self.services.hub.broadcast("nowplaying.state", snap, topic=TOPIC)

    def snapshot(self) -> NowPlaying:
        src = self.source
        if src is None:
            return NowPlaying(source="off", version=self.version)
        active = src.active if hasattr(src, "active") else src.playback.state != "stopped"
        return NowPlaying(
            source=self.mode,  # type: ignore[arg-type]
            active=bool(active),
            track=src.track,
            playback=src.playback,
            peer=src.peer(),
            transport=src.transport_label,
            controls=self.mode == "sim",
            version=self.version,
            server_time_ms=now_ms(),
        )

    def stats(self) -> StreamStats:
        if self.source is None:
            return StreamStats(note="now playing is off")
        s = self.source.stats()
        s.at_ms = now_ms()
        s.clients = self.client_links()
        return s

    # -- per-client links (time.sync) --------------------------------------------

    def record_link(self, kind: str, client_id: str, rtt_ms: float | None,
                    offset_ms: float | None) -> None:
        self.links[client_id] = (ClientLink(kind=kind, id=client_id, rtt_ms=rtt_ms,
                                            offset_ms=offset_ms), time.monotonic())

    def forget_link(self, client_id: str) -> None:
        self.links.pop(client_id, None)

    def client_links(self) -> list[ClientLink]:
        now = time.monotonic()
        out = []
        for cid, (link, t) in list(self.links.items()):
            if now - t > LINK_TTL_S:
                del self.links[cid]
                continue
            out.append(link.model_copy(update={"age_s": round(now - t, 1)}))
        return sorted(out, key=lambda c: (c.kind, c.id))

    # -- loop ------------------------------------------------------------------

    async def _stats_loop(self) -> None:
        hub = self.services.hub
        while True:
            await asyncio.sleep(STATS_INTERVAL_S)
            try:
                if hub.subscribers(TOPIC) == 0:
                    continue
                snap = self.snapshot()
                if not snap.active:
                    continue
                if hasattr(self.source, "sample"):
                    await self.source.sample()
                await hub.broadcast("nowplaying.stats", self.stats().model_dump(mode="json"),
                                    topic=TOPIC)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a bad sample must not end the loop
                log.exception("now playing stats failed")


def get_service(services: Any) -> NowPlayingService:
    svc = getattr(services, "nowplaying", None)
    if svc is None:
        svc = NowPlayingService(services, services.settings.nowplaying_mode)
        services.nowplaying = svc
    return svc
