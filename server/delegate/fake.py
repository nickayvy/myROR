# ruff: noqa: E501
"""DELEGATE_LLM=fake: a scripted model and a demo mailbox, so dev stacks and the phone UI
can walk a task to "needs your OK" without a model or a Google account.

The model picks the first capitalised word after "email" as the contact, looks it up,
drafts to the first match, then finishes. No contact found: it finishes with needs_you.
"""

from __future__ import annotations

import json
import re
from typing import Any

from delegate.mail import Contact, FakeMail, MailHit


def demo_mail() -> FakeMail:
    return FakeMail(
        contacts=[Contact("Sarah Kim", "sarah.kim@example.com"),
                  Contact("Sam Ortiz", "sam.ortiz@example.com")],
        hits=[MailHit("t-demo", "<demo@example.com>", "Sarah Kim <sarah.kim@example.com>",
                      "Invoice #1042", "Mon, 23 Nov 2026", "Here is invoice #1042 for the club")],
    )


class ScriptedDelegateChat:
    name = "scripted-delegate"
    model = "scripted"

    def __init__(self) -> None:
        self.last_usage: dict[str, Any] = {}

    async def chat(self, messages, *, schema, max_tokens, temperature) -> str:
        task = messages[1]["content"].split("\n")[0].removeprefix("Task: ")
        results = [m["content"] for m in messages if m["role"] == "user"][1:]
        last = results[-1] if results else ""

        def step(tool: str, **args: Any) -> str:
            return json.dumps({"step": {"tool": tool, "args": args}})

        if not results:
            m = re.search(r"\bemail\s+([A-Z][a-z]+)", task, re.I)
            return step("find_contact", name=(m.group(1) if m else task.split()[-1]).title())
        if last.startswith("[result] no contacts"):
            return step("finish", status="needs_you",
                        summary="I couldn't find that person in your contacts.")
        if "draft saved" in last:
            return step("finish", status="needs_approval",
                        summary=f"Drafted an email for: {task}.")
        m = re.search(r"([^;<]+)<([^>]+)>", last.removeprefix("[result] "))
        if m and last.startswith("[result]"):
            first = m.group(1).strip().split()[0]
            topic = re.sub(r"^\s*email\s+\w+\s*", "", task, flags=re.I) or "a quick note"
            return step("create_draft", to=m.group(2).strip(), subject=topic[:1].upper() + topic[1:],
                        body=f"Hi {first},\n\nJust following up {topic}. Let me know when you get a chance.\n\nThanks!",
                        reply_to_thread="")
        return step("finish", status="failed", summary="The demo helper got stuck.")

    async def aclose(self) -> None:
        return None
