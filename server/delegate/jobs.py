"""`delegate.run`: do one delegated task and store the outcome."""

from __future__ import annotations

import logging
from decimal import Decimal
from uuid import UUID

from coach.model import ChatError
from delegate import DelegationDisabled, get_delegation, store
from delegate.executor import run_task
from delegate.mail import MailNotConfigured
from mirror_api.jobs import JobContext, job

log = logging.getLogger(__name__)
PURPOSE = "delegate"


async def _finish(ctx: JobContext, task_id: UUID, status: str, summary: str,
                  result: dict | None = None, error: str | None = None) -> None:
    await store.update(ctx.db, task_id, status=status, summary=summary,
                       result=result, error=error)
    await ctx.hub.broadcast("delegate.updated",
                            {"id": str(task_id), "status": status, "summary": summary})


@job("delegate.run", max_attempts=3)
async def run(ctx: JobContext, payload: dict) -> None:
    task_id = UUID(payload["task_id"])
    row = await store.get(ctx.db, task_id)
    if row is None or row["status"] not in ("queued", "running"):
        return  # already done (a re-run after a crash must not make a second draft)
    if (row["result"] or {}).get("draft"):
        await _finish(ctx, task_id, "needs_approval", row["summary"] or "A draft is ready.")
        return
    await store.update(ctx.db, task_id, status="running")
    try:
        d = get_delegation(ctx.services)
    except DelegationDisabled:
        await _finish(ctx, task_id, "needs_you",
                      "Task hand-off is turned off, so it's on your list.")
        return
    await ctx.spend.check(PURPOSE)  # SpendCapExceeded defers the job (jobs.py)

    try:
        res = await run_task(row["task"], row["kind"], model=d.model, mail=d.mail,
                             user_name=ctx.settings.delegate_user_name)
    except MailNotConfigured as e:
        log.warning("delegate: %s", e)
        await _finish(ctx, task_id, "needs_you",
                      "I need access to your school email first. Connect it from the setup steps.",
                      error=str(e))
        return
    except ChatError as e:
        if ctx.is_last_attempt:
            await _finish(ctx, task_id, "failed", "The task helper is unreachable right now.",
                          error=str(e))
            return
        raise

    for u in res.usage:
        await ctx.spend.record(provider="fal", model=getattr(d.model, "model", "?"),
                               purpose=PURPOSE, est_usd=Decimal(str(u.get("cost") or 0)),
                               units={"in": u.get("prompt_tokens"),
                                      "out": u.get("completion_tokens")},
                               job_id=ctx.job_id)
    await _finish(ctx, task_id, res.status, res.summary,
                  result={"draft": res.draft, "steps": res.steps})
