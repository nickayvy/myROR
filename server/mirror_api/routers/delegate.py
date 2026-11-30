"""Delegated tasks, for the phone.

GET  /api/delegate              recent tasks with status, summary and any draft
POST /api/delegate              {"task", "kind"}: hand off a task by hand (the coach does it too)
POST /api/delegate/{id}/send    send the waiting draft (the only way anything is sent)
POST /api/delegate/{id}/discard delete the waiting draft

Device token required (the default for routers), so only a paired phone, or the Pi
itself, can send.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from delegate import DelegationDisabled, get_delegation, store, submit
from delegate.mail import MailError
from mirror_api.deps import ServicesDep

router = APIRouter(prefix="/api/delegate", tags=["delegate"])


class DraftOut(BaseModel):
    to: str
    subject: str
    body: str


class TaskOut(BaseModel):
    id: UUID
    created_at: datetime
    updated_at: datetime
    task: str
    kind: str
    status: str
    summary: str
    draft: DraftOut | None = None


class TaskIn(BaseModel):
    task: str = Field(min_length=3, max_length=200)
    kind: Literal["email_draft", "errand", "booking", "research", "other"]


def _out(row: dict[str, Any]) -> TaskOut:
    draft = (row.get("result") or {}).get("draft")
    show = draft and row["status"] in ("needs_approval", "sent")
    return TaskOut(id=row["id"], created_at=row["created_at"], updated_at=row["updated_at"],
                   task=row["task"], kind=row["kind"], status=row["status"],
                   summary=row["summary"],
                   draft=DraftOut(to=draft["to"], subject=draft["subject"],
                                  body=draft["body"]) if show else None)


@router.get("", response_model=list[TaskOut])
async def list_tasks(services: ServicesDep) -> list[TaskOut]:
    return [_out(r) for r in await store.recent(services.db)]


@router.post("", response_model=TaskOut, status_code=status.HTTP_201_CREATED)
async def create_task(services: ServicesDep, body: TaskIn) -> TaskOut:
    task_id = await submit(services, body.task, body.kind)
    return _out(await store.get(services.db, task_id))


async def _waiting(services: Any, task_id: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
    row = await store.get(services.db, task_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such task")
    draft = (row["result"] or {}).get("draft")
    if row["status"] != "needs_approval" or not draft:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"task is {row['status']}, not awaiting approval")
    return row, draft


def _mail(services: Any) -> Any:
    try:
        return get_delegation(services).mail
    except DelegationDisabled as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "delegation is off") from e


@router.post("/{task_id}/send", response_model=TaskOut)
async def send(services: ServicesDep, task_id: UUID) -> TaskOut:
    row, draft = await _waiting(services, task_id)
    # Claim the row first, so a double tap cannot send twice.
    if not await store.update(services.db, task_id, status="running",
                              only_from=("needs_approval",)):
        raise HTTPException(status.HTTP_409_CONFLICT, "already being handled")
    try:
        await _mail(services).send_draft(draft["draft_id"])
    except (MailError, HTTPException) as e:
        await store.update(services.db, task_id, status="needs_approval")
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"send failed: {e}") from e
    summary = f"Sent: {draft['subject']}."
    await store.update(services.db, task_id, status="sent", summary=summary)
    await services.hub.broadcast("delegate.updated",
                                 {"id": str(task_id), "status": "sent", "summary": summary})
    return _out(await store.get(services.db, task_id))


@router.post("/{task_id}/discard", response_model=TaskOut)
async def discard(services: ServicesDep, task_id: UUID) -> TaskOut:
    row, draft = await _waiting(services, task_id)
    try:
        await _mail(services).delete_draft(draft["draft_id"])
    except MailError:
        pass  # already deleted in Gmail is fine; the task is discarded either way
    await store.update(services.db, task_id, status="discarded", summary="Draft discarded.")
    await services.hub.broadcast("delegate.updated", {"id": str(task_id), "status": "discarded"})
    return _out(await store.get(services.db, task_id))
