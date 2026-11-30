"""GET /api/netmon: the network panel's snapshot (last 120 s of interface samples and the
health of every connected device). Live updates: WebSocket topic "netmon" (see
netmon/service.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from mirror_api.deps import ServicesDep
from netmon import get_netmon

router = APIRouter(prefix="/api/netmon", tags=["netmon"])


@router.get("")
async def snapshot(services: ServicesDep) -> dict[str, Any]:
    return get_netmon(services).snapshot().model_dump(mode="json")
