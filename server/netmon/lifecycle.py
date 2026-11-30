"""Startup/shutdown hook: start the network panel's sampler and heartbeat evaluator."""

from __future__ import annotations

from netmon.service import get_netmon


async def startup(services) -> None:
    await get_netmon(services).start()


async def shutdown(services) -> None:
    svc = getattr(services, "netmon", None)
    if svc is not None:
        await svc.stop()
