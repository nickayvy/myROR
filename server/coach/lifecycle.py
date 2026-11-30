"""Load the model and evaluate the system prompt at startup, in the background, so the
first morning turn does not pay for it. Never blocks or fails startup."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from coach import CoachDisabled, get_agent

log = logging.getLogger(__name__)
_warm_task: asyncio.Task | None = None


async def startup(services: Any) -> None:
    global _warm_task
    try:
        agent = get_agent(services)
    except CoachDisabled:
        return

    async def _warm() -> None:
        try:
            await agent.warm()
            log.info("coach: model warm (%s)", agent.model.name)
        except Exception as e:  # noqa: BLE001 - Ollama may still be starting
            log.warning("coach: warm-up failed, first turn will be slow: %s", e)

    _warm_task = asyncio.create_task(_warm())


async def shutdown(services: Any) -> None:
    if _warm_task and not _warm_task.done():
        _warm_task.cancel()
    agent = getattr(services, "coach", None)
    if agent is not None:
        await agent.aclose()
        await agent.model.aclose()
