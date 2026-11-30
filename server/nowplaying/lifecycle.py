"""Startup/shutdown hook: start the configured Now Playing source."""

from __future__ import annotations

from nowplaying.service import get_service


async def startup(services) -> None:
    await get_service(services).start()


async def shutdown(services) -> None:
    svc = getattr(services, "nowplaying", None)
    if svc is not None:
        await svc.stop()
        services.nowplaying = None
