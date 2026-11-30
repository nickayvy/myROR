# ruff: noqa: E501  (prompt text reads better unwrapped)
"""Run one delegated task: a short loop where the model picks one tool per step from a
fixed list, the code runs it, and the result goes back to the model.

Every step is a strict JSON-schema object, so the model can only name a tool that exists
for the task's kind, with exactly that tool's arguments. Code then re-checks what matters:
a draft can only go to an address that came from a contact lookup, a mail search, or the
task text itself. There is no send tool. The furthest the model can get is a draft
waiting for approval on the phone.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from coach.model import ChatModel
from delegate.mail import MailError, MailHit, MailNotConfigured, MailProvider

log = logging.getLogger(__name__)

MAX_STEPS = 6
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")

SYSTEM = """You carry out one task for the user, a student, using only the tools offered. You work by yourself; nobody is there to answer questions until you finish.

Email tasks:
1. find_contact with the person's name to get their address. If several people match and the task does not say which, finish with status needs_you and name the candidates.
2. search_mail for the topic, to reply in the right thread and get details right (invoice numbers, dates). Skip it if the task is clearly a new conversation.
3. create_draft. Short, friendly, plain text, written as the user, signed with their first name if you know it, otherwise no signature. Never invent facts (amounts, dates, promises) that are not in the task or the mail you found; leave them out or keep them general.
4. After create_draft, finish with status needs_approval and a one-sentence summary of the draft.

Finish with needs_you if you cannot do the task safely (no address found, missing facts), and failed if a tool keeps failing. Summaries are spoken aloud by a mirror: one sentence, no email addresses."""


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


S = {"type": "string"}
TOOLS: dict[str, dict[str, Any]] = {
    "find_contact": _obj({"name": S}),
    "search_mail": _obj({"query": S}),
    "create_draft": _obj({"to": S, "subject": S, "body": S,
                          "reply_to_thread": {"type": "string",
                                              "description": "thread_id from search_mail, or empty"}}),
}
KIND_TOOLS = {"email_draft": ("find_contact", "search_mail", "create_draft")}


def step_schema(kind: str) -> dict[str, Any]:
    variants = [_obj({"tool": {"type": "string", "enum": [t]}, "args": TOOLS[t]})
                for t in KIND_TOOLS[kind]]
    variants.append(_obj({"tool": {"type": "string", "enum": ["finish"]}, "args": _obj({
        "status": {"type": "string", "enum": ["needs_approval", "needs_you", "failed"]},
        "summary": S})}))
    return _obj({"step": {"anyOf": variants}})


@dataclass
class TaskResult:
    status: str  # needs_approval | needs_you | failed
    summary: str
    draft: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    usage: list[dict[str, Any]] = field(default_factory=list)


def supported(kind: str) -> bool:
    return kind in KIND_TOOLS


async def run_task(task: str, kind: str, *, model: ChatModel, mail: MailProvider,
                   user_name: str = "") -> TaskResult:
    if not supported(kind):
        return TaskResult("needs_you", f"I can't do {kind.replace('_', ' ')} tasks yet, "
                                       "so it's on your list.")
    schema = step_schema(kind)
    intro = f"Task: {task}"
    if user_name:
        intro += f"\nThe user's name: {user_name}"
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM},
                                      {"role": "user", "content": intro}]
    known_addresses = {m.group(0).lower() for m in EMAIL_RE.finditer(task)}
    threads: dict[str, MailHit] = {}
    result = TaskResult("failed", "I couldn't finish that one.")

    for _ in range(MAX_STEPS):
        try:
            # A ChatError propagates: the job retries, and nothing irreversible has happened
            # unless a draft exists (the job checks for that before retrying).
            raw = await model.chat(messages, schema=schema, max_tokens=700, temperature=0.2)
        finally:
            usage = getattr(model, "last_usage", None)
            if usage:
                result.usage.append(dict(usage))
        try:
            step = json.loads(raw)["step"]
            tool, args = step["tool"], step["args"]
        except (json.JSONDecodeError, KeyError, TypeError):
            messages += [{"role": "assistant", "content": raw},
                         {"role": "user", "content": "[error] Reply with one valid step."}]
            continue
        messages.append({"role": "assistant", "content": raw})
        result.steps.append({"tool": tool, "args": _redact(tool, args)})

        if tool == "finish":
            result.status = args["status"]
            # Summaries are spoken aloud: never read out an address, whatever the prompt said.
            result.summary = EMAIL_RE.sub(lambda m: m.group(0).split("@")[0],
                                          args["summary"]).strip()
            if result.status == "needs_approval" and not result.draft:
                result.status = "needs_you"  # claimed a draft it never made
            return result

        if tool not in KIND_TOOLS[kind]:
            feedback = f"[error] {tool} is not available."
        else:
            try:
                feedback = await _run_tool(tool, args, mail, known_addresses, threads, result)
            except MailNotConfigured:
                raise  # no point letting the model try again; the job tells the user
            except MailError as e:
                feedback = f"[error] {tool} failed: {e}"
        messages.append({"role": "user", "content": feedback})
        if result.draft and tool == "create_draft":
            # Draft made. Ask for the summary only, so the loop always ends here.
            continue

    if result.draft:
        result.status = "needs_approval"
        result.summary = f"Drafted an email: {result.draft['subject']}."
    return result


async def _run_tool(tool: str, args: dict[str, Any], mail: MailProvider,
                    known: set[str], threads: dict[str, MailHit], result: TaskResult) -> str:
    if tool == "find_contact":
        contacts = await mail.find_contacts(args["name"])
        known.update(c.email.lower() for c in contacts)
        if not contacts:
            return "[result] no contacts found"
        return "[result] " + "; ".join(f"{c.name} <{c.email}>" for c in contacts)

    if tool == "search_mail":
        hits = await mail.search(args["query"])
        for h in hits:
            threads[h.thread_id] = h
            known.update(m.group(0).lower() for m in EMAIL_RE.finditer(h.sender))
        if not hits:
            return "[result] no matching mail in the last 90 days"
        return "[result] " + "\n".join(
            f"thread_id={h.thread_id} | from {h.sender} | {h.date} | {h.subject} | {h.snippet}"
            for h in hits)

    if tool == "create_draft":
        if result.draft:
            return "[error] a draft already exists; finish now."
        to = args["to"].strip()
        if to.lower() not in known:
            return ("[error] that address did not come from find_contact, search_mail or the "
                    "task. Look it up, or finish with needs_you.")
        reply_to = threads.get(args.get("reply_to_thread") or "")
        subject = args["subject"].strip() or (reply_to.subject if reply_to else "")
        if reply_to and not subject.lower().startswith("re:"):
            subject = f"Re: {reply_to.subject}" if reply_to.subject else subject
        draft = await mail.create_draft(to=to, subject=subject, body=args["body"].strip(),
                                        reply_to=reply_to)
        result.draft = {"draft_id": draft.draft_id, "to": draft.to, "subject": draft.subject,
                        "body": draft.body, "thread_id": draft.thread_id}
        return "[result] draft saved. Now finish with needs_approval and a one-sentence summary."

    return f"[error] unknown tool {tool}"


def _redact(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    # Steps are stored for debugging; keep the body out of the log copy.
    if tool == "create_draft":
        return {k: v for k, v in args.items() if k != "body"}
    return args
