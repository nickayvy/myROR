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

`stats.clients` lists every connected device's health from the network panel's
heartbeat registry (netmon/), including its time.sync result (rtt, offset).

The audio source is a device there too (id "source"): one beat per second in which media
or metadata arrived, `idle` while paused. If an AirPlay sender stays silent while the card
says "playing" (shairport-sync died, or the phone left without pend/aend), the detector
marks it down and after STALE_AFTER_MS the card is hidden.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from netmon import get_netmon
from netmon.heartbeat import mono_ms
from nowplaying.artwork import ArtworkStore
from nowplaying.model import NowPlaying, StreamStats, now_ms

log = logging.getLogger(__name__)

TOPIC = "nowplaying"
STATS_INTERVAL_S = 1.0
SOURCE_ID = "source"
STALE_AFTER_MS = 20_000.0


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
        elif self.mode == "spotify":
            from nowplaying.spotify import SpotifySource

            st = self.services.settings
            self.source = SpotifySource(st.spotify_client_id, st.spotify_redirect_uri,
                                        st.local_data_dir / "spotify" / "token.json",
                                        self.artwork, self.changed)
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
        name = {"sim": "Stream lab", "spotify": "Spotify"}.get(self.mode, "AirPlay sender")
        self.registry.join(SOURCE_ID, "source", name, mono_ms(), expected_ms=1000.0)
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
            self.registry.end(SOURCE_ID, clean=True)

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
        s.clients = self.registry.snapshot(mono_ms())
        return s

    @property
    def registry(self):
        return get_netmon(self.services).registry

    def _source_heartbeat(self) -> None:
        """Once a second: beat if traffic arrived, idle while paused, and hide an AirPlay
        card whose sender has gone silent."""
        src, reg = self.source, self.registry
        playing = src.playback.state == "playing"
        now = mono_ms()
        reg.set_idle(SOURCE_ID, not playing, now)
        peer = src.peer().name if hasattr(src, "peer") else ""
        if peer:
            reg.rename(SOURCE_ID, peer)
        seen = src.traffic_seen()
        if not getattr(src, "observes_traffic", True):
            # Metadata only (no `ss`, or no peer address yet): a long song is silent, so
            # silence proves nothing. Don't judge, and never hide the card.
            reg.unjudge(SOURCE_ID)
            return
        if seen:
            reg.beat(SOURCE_ID, now)
        if self.mode != "airplay" or not playing or getattr(src, "stale", False):
            return
        d = reg.devices.get(SOURCE_ID)
        if d is not None and d.state == "down" and now - d.state_since_ms > STALE_AFTER_MS:
            log.warning("now playing: AirPlay sender silent; hiding the card")
            src.stale = True
            self.changed()

    # -- loop ------------------------------------------------------------------

    async def _stats_loop(self) -> None:
        hub = self.services.hub
        while True:
            await asyncio.sleep(STATS_INTERVAL_S)
            try:
                # Sample while playing even with nobody watching: the stream's bytes are
                # the AirPlay sender's heartbeat.
                if hasattr(self.source, "sample") and self.source.playback.state == "playing":
                    await self.source.sample()
                self._source_heartbeat()
                if hub.subscribers(TOPIC) == 0 or not self.snapshot().active:
                    continue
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
