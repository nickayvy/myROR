"""delegated_tasks rows."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

COLS = "id, created_at, updated_at, task, kind, status, summary, result, error, seen"


async def create(db: Any, task: str, kind: str) -> UUID:
    return await db.fetchval(
        "INSERT INTO delegated_tasks (task, kind) VALUES (%s, %s) RETURNING id", (task, kind))


async def get(db: Any, task_id: UUID) -> dict[str, Any] | None:
    return await db.fetchrow(f"SELECT {COLS} FROM delegated_tasks WHERE id = %s", (task_id,))


async def recent(db: Any, limit: int = 30) -> list[dict[str, Any]]:
    return await db.fetch(
        f"SELECT {COLS} FROM delegated_tasks ORDER BY created_at DESC LIMIT %s", (limit,))


async def update(db: Any, task_id: UUID, *, status: str, summary: str | None = None,
                 result: dict[str, Any] | None = None, error: str | None = None,
                 only_from: tuple[str, ...] | None = None) -> bool:
    """Set status (and optionally summary/result/error). With only_from, the update
    happens only if the current status is one of those: a guard against double sends."""
    sets = ["status = %s", "updated_at = now()"]
    params: list[Any] = [status]
    if summary is not None:
        sets.append("summary = %s")
        params.append(summary)
    if result is not None:
        sets.append("result = %s")
        params.append(Jsonb(result))
    if error is not None:
        sets.append("error = %s")
        params.append(error)
    where = "id = %s"
    params.append(task_id)
    if only_from:
        where += " AND status = ANY(%s)"
        params.append(list(only_from))
    n = await db.execute(f"UPDATE delegated_tasks SET {', '.join(sets)} WHERE {where}", params)
    return n > 0


async def unseen_outcomes(db: Any) -> list[dict[str, Any]]:
    return await db.fetch(
        "SELECT id, summary, status FROM delegated_tasks WHERE NOT seen AND status IN"
        " ('needs_approval', 'needs_you', 'failed', 'sent') ORDER BY updated_at")


async def mark_seen(db: Any, ids: list[UUID]) -> None:
    if ids:
        await db.execute("UPDATE delegated_tasks SET seen = true WHERE id = ANY(%s)", (ids,))
