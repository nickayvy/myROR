"""Delegated tasks: the coach's `delegate_task` action becomes a row in delegated_tasks
and a `delegate.run` job. The job asks a cloud model (through fal) to do the task with a
few tools; email tasks end as a Gmail draft that the phone approves. See README.md."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class DelegationDisabled(RuntimeError):
    pass


@dataclass
class Delegation:
    model: Any  # coach.model.ChatModel
    mail: Any   # delegate.mail.MailProvider


def get_delegation(services: Any) -> Delegation:
    d = getattr(services, "delegate", None)
    if d is not None:
        return d
    s = services.settings
    if s.delegate_llm == "off":
        raise DelegationDisabled("DELEGATE_LLM=off")
    from coach.model import FalChat
    from delegate.mail import GmailProvider

    if s.delegate_llm == "fal":
        model: Any = FalChat(api_key=s.fal_key, model=s.delegate_model)
        mail: Any = GmailProvider(s.google_token_path)
    else:
        from delegate.fake import ScriptedDelegateChat, demo_mail

        model, mail = ScriptedDelegateChat(), demo_mail()
    d = Delegation(model=model, mail=mail)
    services.delegate = d
    return d


async def submit(services: Any, task: str, kind: str) -> Any:
    """Create the row and queue the job. Returns the task id."""
    from delegate import store

    task_id = await store.create(services.db, task, kind)
    await services.jobs.enqueue("delegate.run", {"task_id": str(task_id)})
    await services.hub.broadcast("delegate.updated", {"id": str(task_id), "status": "queued"},
                                 audience="phone")
    return task_id
