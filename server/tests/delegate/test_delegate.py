# ruff: noqa: E501
"""Delegated tasks: executor (no database) and job + routes (database)."""

from __future__ import annotations

import json

import jsonschema
import pytest

from coach.model import FakeChat
from coach.sink import HubSink
from coach.tools import Action
from delegate import Delegation
from delegate.executor import run_task, step_schema
from delegate.mail import Contact, FakeMail, MailHit


def step(tool, **args):
    return json.dumps({"step": {"tool": tool, "args": args}})


def mailbox():
    return FakeMail(
        contacts=[Contact("Sarah Kim", "sarah.kim@school.edu")],
        hits=[MailHit("t1", "<abc@mail>", "Sarah Kim <sarah.kim@school.edu>",
                      "Invoice #1042", "Mon, 23 Nov 2026", "Here is invoice #1042 for the club")],
    )


HAPPY = [
    step("find_contact", name="Sarah"),
    step("search_mail", query="invoice Sarah"),
    step("create_draft", to="sarah.kim@school.edu", subject="Invoice #1042",
         body="Hi Sarah, any update on invoice #1042?", reply_to_thread="t1"),
    step("finish", status="needs_approval", summary="Drafted a follow-up to Sarah about the invoice."),
]


# ---------- executor ----------

def test_step_schema_is_strict_compatible():
    schema = step_schema("email_draft")
    jsonschema.Draft202012Validator.check_schema(schema)

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema)
    for raw in HAPPY:
        jsonschema.validate(json.loads(raw), schema)


async def test_email_task_ends_as_a_reply_draft_and_never_sends():
    mail = mailbox()
    model = FakeChat(HAPPY)
    res = await run_task("Email Sarah about the invoice", "email_draft", model=model, mail=mail)
    assert res.status == "needs_approval"
    assert res.draft["to"] == "sarah.kim@school.edu"
    assert res.draft["subject"] == "Re: Invoice #1042" and res.draft["thread_id"] == "t1"
    assert mail.sent == [] and list(mail.drafts) == ["d1"]
    assert "body" not in res.steps[2]["args"]  # not kept in the step log


async def test_spoken_summary_never_contains_an_address():
    model = FakeChat(HAPPY[:3] + [step("finish", status="needs_approval",
                                       summary="Drafted a note to sarah.kim@school.edu.")])
    res = await run_task("Email Sarah", "email_draft", model=model, mail=mailbox())
    assert res.summary == "Drafted a note to sarah.kim."
    assert model.calls[0]["schema"] == step_schema("email_draft")


async def test_invented_address_is_refused():
    mail = mailbox()
    model = FakeChat([
        step("create_draft", to="boss@evil.example", subject="Hi", body="x", reply_to_thread=""),
        step("finish", status="needs_you", summary="I couldn't find their address."),
    ])
    res = await run_task("Email my boss", "email_draft", model=model, mail=mail)
    assert res.status == "needs_you" and res.draft is None and mail.drafts == {}
    assert any("did not come from" in m["content"] for m in model.calls[1]["messages"])


async def test_address_written_in_the_task_is_allowed():
    mail = FakeMail()
    model = FakeChat([
        step("create_draft", to="prof@school.edu", subject="Office hours", body="Hi", reply_to_thread=""),
        step("finish", status="needs_approval", summary="Drafted it."),
    ])
    res = await run_task("Email prof@school.edu about office hours", "email_draft",
                         model=model, mail=mail)
    assert res.status == "needs_approval" and res.draft["to"] == "prof@school.edu"


async def test_claiming_a_draft_it_never_made_becomes_needs_you():
    res = await run_task("Email Sarah", "email_draft", mail=mailbox(), model=FakeChat([
        step("finish", status="needs_approval", summary="Done!")]))
    assert res.status == "needs_you"


async def test_unsupported_kind_and_garbage_output():
    res = await run_task("Book a haircut", "booking", model=FakeChat(), mail=FakeMail())
    assert res.status == "needs_you" and "booking" in res.summary
    res = await run_task("Email Sarah", "email_draft", mail=mailbox(),
                         model=FakeChat(["nope"] * 6))
    assert res.status == "failed" and res.draft is None


async def test_coach_delegate_action_goes_to_the_queue_not_the_screen():
    queued = []

    async def on_delegate(task, kind):
        queued.append((task, kind))
        return "queued"

    class Hub:
        async def broadcast(self, *a, **k):
            raise AssertionError("delegate_task must not be broadcast")

    ok, note = await HubSink(Hub(), on_delegate=on_delegate).deliver(
        Action(tool="delegate_task", args={"task": "Email Sarah", "kind": "email_draft"}))
    assert ok and note == "queued" and queued == [("Email Sarah", "email_draft")]


# ---------- job and routes (database) ----------

@pytest.fixture
async def wired(app, authed):
    mail = mailbox()
    app.state.services.delegate = Delegation(model=FakeChat(HAPPY), mail=mail)
    return app.state.services, authed, mail


async def test_handoff_job_then_send_once(wired, db):
    services, client, mail = wired
    r = await client.post("/api/delegate", json={"task": "Email Sarah about the invoice",
                                                  "kind": "email_draft"})
    assert r.status_code == 201
    task_id = r.json()["id"]
    await services.jobs.wait_idle()

    [t] = (await client.get("/api/delegate")).json()
    assert t["status"] == "needs_approval" and t["draft"]["to"] == "sarah.kim@school.edu"

    r = await client.post(f"/api/delegate/{task_id}/send")
    assert r.status_code == 200 and r.json()["status"] == "sent"
    assert mail.sent == ["d1"]
    r = await client.post(f"/api/delegate/{task_id}/send")
    assert r.status_code == 409 and mail.sent == ["d1"]  # never twice

    # the coach hears about it once
    from delegate import store
    assert [x["status"] for x in await store.unseen_outcomes(db)] == ["sent"]


async def test_discard_deletes_the_draft(wired):
    services, client, mail = wired
    task_id = (await client.post("/api/delegate", json={"task": "Email Sarah", "kind": "email_draft"})).json()["id"]
    await services.jobs.wait_idle()
    r = await client.post(f"/api/delegate/{task_id}/discard")
    assert r.json()["status"] == "discarded" and mail.deleted == ["d1"] and mail.sent == []


async def test_missing_google_token_asks_the_user(app, authed, tmp_path):
    from delegate.mail import GmailProvider
    services = app.state.services
    services.delegate = Delegation(model=FakeChat(HAPPY),
                                   mail=GmailProvider(tmp_path / "none.json"))
    await authed.post("/api/delegate", json={"task": "Email Sarah", "kind": "email_draft"})
    await services.jobs.wait_idle()
    [t] = (await authed.get("/api/delegate")).json()
    assert t["status"] == "needs_you" and "Gmail sign-in expired" in t["summary"]


async def test_send_requires_a_device_token(wired, remote):
    services, client, _ = wired
    task_id = (await client.post("/api/delegate", json={"task": "Email Sarah", "kind": "email_draft"})).json()["id"]
    await services.jobs.wait_idle()
    assert (await remote.post(f"/api/delegate/{task_id}/send")).status_code == 401
