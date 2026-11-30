"""Now Playing API (device token or the mirror).

GET  /api/nowplaying            {"state": NowPlaying, "stats": StreamStats, "lab": {...}|null}
POST /api/nowplaying/control    {"action": "play|pause|toggle|next|previous|seek",
                                 "position_ms": float}   sim source only (409 otherwise)
GET  /api/nowplaying/lab        link emulator state (sim only)
POST /api/nowplaying/lab        {"preset": "lan|far_wifi|congested|lossy|edge"} and/or any of
                                {"loss_pct", "burst", "latency_ms", "jitter_ms",
                                 "bandwidth_kbps"}; returns the new lab state

Live updates arrive on the WebSocket as nowplaying.state / nowplaying.stats.
Artwork is served by routers/nowplaying_artwork.py.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from mirror_api.deps import ServicesDep
from nowplaying import get_service

router = APIRouter(prefix="/api/nowplaying", tags=["nowplaying"])


class ControlBody(BaseModel):
    action: Literal["play", "pause", "toggle", "next", "previous", "seek"]
    position_ms: float | None = Field(default=None, ge=0)


class LabBody(BaseModel):
    preset: str | None = None
    loss_pct: float | None = Field(default=None, ge=0, le=60)
    burst: bool | None = None
    latency_ms: float | None = Field(default=None, ge=0, le=2000)
    jitter_ms: float | None = Field(default=None, ge=0, le=500)
    bandwidth_kbps: float | None = Field(default=None, ge=0, le=100_000)


def _lab(services):
    svc = get_service(services)
    if svc.mode != "sim" or svc.source is None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "only the simulated source can be controlled from here")
    return svc.source


@router.get("")
async def get_now_playing(services: ServicesDep) -> dict[str, Any]:
    svc = get_service(services)
    lab = svc.source.lab_state() if svc.mode == "sim" and svc.source is not None else None
    return {"state": svc.snapshot().model_dump(mode="json"),
            "stats": svc.stats().model_dump(mode="json"), "lab": lab}


@router.post("/control")
async def control(body: ControlBody, services: ServicesDep) -> dict[str, Any]:
    lab = _lab(services)
    a = body.action
    if a == "toggle":
        a = "pause" if lab.playback.state == "playing" else "play"
    if a == "play":
        lab.play()
    elif a == "pause":
        lab.pause()
    elif a == "next":
        lab.skip(1)
    elif a == "previous":
        lab.skip(-1)
    elif a == "seek":
        if body.position_ms is None:
            raise HTTPException(422, "position_ms is required")
        lab.seek(body.position_ms)
    return get_service(services).snapshot().model_dump(mode="json")


@router.get("/lab")
async def get_lab(services: ServicesDep) -> dict[str, Any]:
    return _lab(services).lab_state()


@router.post("/lab")
async def set_lab(body: LabBody, services: ServicesDep) -> dict[str, Any]:
    lab = _lab(services)
    fields = body.model_dump(exclude={"preset"}, exclude_none=True)
    try:
        lab.set_impairment(body.preset, **fields)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return lab.lab_state()
