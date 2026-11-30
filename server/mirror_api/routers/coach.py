"""POST /api/coach/turn (transcribed speech), POST /api/coach/event (sensor events),
GET /api/coach/state.

Both POSTs return the spoken reply and the actions that were delivered. Actions are also
pushed over the WebSocket as `coach.<tool>` events and the reply as `coach.say`.
"""

from __future__ import annotations

from typing import Any, get_args

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from coach import CoachDisabled, get_agent
from coach.agent import EventKind
from mirror_api.deps import ServicesDep

router = APIRouter(prefix="/api/coach", tags=["coach"])


class TurnIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class EventIn(BaseModel):
    kind: EventKind


class TurnOut(BaseModel):
    say: str
    phase: str
    actions: list[dict[str, Any]]
    failed: list[dict[str, Any]]
    rejected: list[dict[str, Any]]
    latency_ms: int
    prompt_tokens_est: int
    fallback: bool


def _agent(services: Any):
    try:
        return get_agent(services)
    except CoachDisabled as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "coach is off (COACH_LLM)") from e


@router.post("/turn", response_model=TurnOut)
async def turn(services: ServicesDep, body: TurnIn) -> TurnOut:
    reply = await _agent(services).handle_text(body.text)
    return TurnOut(**reply.__dict__)


@router.post("/event", response_model=TurnOut)
async def event(services: ServicesDep, body: EventIn) -> TurnOut:
    reply = await _agent(services).handle_event(body.kind)
    return TurnOut(**reply.__dict__)


@router.get("/state")
async def state(services: ServicesDep) -> dict[str, Any]:
    return {**_agent(services).snapshot(), "events": list(get_args(EventKind))}
