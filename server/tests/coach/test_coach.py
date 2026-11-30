"""Coach agent: schema, validation, memory, compaction, failure paths. No model needed."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import jsonschema
import pytest

from coach.agent import FALLBACK_SAY, CoachAgent, CoachConfig
from coach.memory import CoachState, MemoryStore, StateStore
from coach.model import ChatError, FakeChat
from coach.prompt import SYSTEM_PROMPT
from coach.sink import RecordingSink
from coach.tools import TOOLS, parse_turn, turn_schema

TZ = ZoneInfo("America/Los_Angeles")


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def make(replies=None, *, fail=None, budget=700, at=None):
    model = FakeChat(replies)
    sink = RecordingSink(fail)
    clock = Clock(at or datetime(2026, 11, 30, 6, 55, tzinfo=TZ))
    agent = CoachAgent(model=model, sink=sink, store=MemoryStore(),
                       config=CoachConfig(history_budget_tokens=budget, tz=TZ), clock=clock)
    return agent, model, sink, clock


def turn(say, actions=(), phase="waking"):
    return {"say": say, "phase": phase, "actions": list(actions)}


# ---------- schema and validation ----------

def test_schema_is_valid_and_accepts_the_prompt_examples():
    schema = turn_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    examples = [line.split("assistant: ", 1)[1] for line in SYSTEM_PROMPT.splitlines()
                if line.startswith("assistant: ")]
    assert len(examples) == 2
    for ex in examples:
        jsonschema.validate(json.loads(ex), schema)
        assert parse_turn(ex).rejected == []


def test_schema_rejects_unknown_tool_and_extra_args():
    schema = turn_schema()
    bad_tool = turn("hi", [{"tool": "order_pizza", "args": {}}])
    extra = turn("hi", [{"tool": "start_timer", "args": {"minutes": 5, "label": "x y", "x": 1}}])
    for doc in (bad_tool, extra):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(doc, schema)


def test_every_tool_has_a_closed_argument_object():
    variants = turn_schema()["properties"]["actions"]["items"]["anyOf"]
    assert {v["properties"]["tool"]["enum"][0] for v in variants} == set(TOOLS)
    assert all(v["properties"]["args"]["additionalProperties"] is False for v in variants)


def test_parse_drops_hallucinated_actions_and_keeps_good_ones():
    raw = json.dumps(turn("Okay!", [
        {"tool": "add_todo", "args": {"title": "Pay rent", "priority": "high"}},
        {"tool": "send_email", "args": {"to": "boss"}},                      # unknown
        {"tool": "set_reminder", "args": {"text": "Leave", "when": "soon"}},  # bad format
        {"tool": "start_timer", "args": {"minutes": 500, "label": "Run"}},    # out of range
        {"tool": "play_morning_music", "args": {"mood": "metal"}},            # not in enum
        {"tool": "add_todo", "args": {"title": "Pay rent", "priority": "high"}},  # duplicate
    ]))
    t = parse_turn(raw)
    assert [a.tool for a in t.actions] == ["add_todo"]
    assert len(t.rejected) == 4


def test_parse_accepts_both_reminder_forms_and_bounds_relative():
    ok = parse_turn(json.dumps(turn("k", [
        {"tool": "set_reminder", "args": {"text": "Leave", "when": "+15m"}},
        {"tool": "set_reminder", "args": {"text": "Call", "when": "07:45"}}])))
    assert len(ok.actions) == 2
    too_far = parse_turn(json.dumps(turn("k", [
        {"tool": "set_reminder", "args": {"text": "Leave", "when": "+900m"}}])))
    assert too_far.actions == [] and too_far.rejected


def test_parse_recovers_json_wrapped_in_prose_and_bad_phase():
    raw = 'Sure! ```json\n{"say": "Up you get.", "phase": "nonsense", "actions": []}\n```'
    t = parse_turn(raw, previous_phase="planning")
    assert t.say == "Up you get." and t.phase == "planning"


# ---------- agent turns ----------

async def test_turn_executes_multiple_actions_and_updates_state():
    agent, model, sink, _ = make([turn("Slides first. Dentist goes to your phone.", [
        {"tool": "add_todo", "args": {"title": "Finish slides", "priority": "high"}},
        {"tool": "delegate_task", "args": {"task": "Book dentist", "kind": "booking"}},
        {"tool": "start_timer", "args": {"minutes": 5, "label": "Start laundry"}},
    ], phase="first_task")])
    reply = await agent.handle_text("  slides, dentist,   laundry ")
    assert [a["tool"] for a in reply.actions] == ["add_todo", "delegate_task", "start_timer"]
    assert reply.phase == "first_task" and not reply.fallback
    assert sink.said == ["Slides first. Dentist goes to your phone."]
    assert agent.state.open_todos() == ["Finish slides (!)"]
    assert agent.state.delegated == [{"task": "Book dentist", "kind": "booking"}]
    sent = model.calls[0]
    assert sent["schema"] == turn_schema()
    assert sent["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert sent["messages"][-1]["content"].endswith("[heard] slides, dentist, laundry")
    assert "06:55 Mon" in sent["messages"][-1]["content"]


async def test_action_results_ride_on_the_next_turn():
    agent, model, _, _ = make([
        turn("Music on.", [{"tool": "play_morning_music", "args": {"mood": "upbeat"}}]),
        turn("Fine, no music."),
    ], fail={"play_morning_music"})
    r1 = await agent.handle_text("put on music")
    assert r1.actions == [] and r1.failed[0]["tool"] == "play_morning_music"
    await agent.handle_text("where's the music")
    last = model.calls[1]["messages"][-1]["content"]
    assert "[done] play_morning_music FAILED (device offline)" in last


async def test_history_is_a_stable_prefix_across_turns():
    agent, model, _, _ = make([turn("one"), turn("two"), turn("three")])
    for text in ("a", "b", "c"):
        await agent.handle_text(text)
    first, second, third = (c["messages"] for c in model.calls)
    # Each request starts with the whole previous request (minus nothing), plus the reply.
    assert second[: len(first)] == first
    assert third[: len(second)] == second


async def test_invalid_output_retries_once_at_temperature_zero_then_falls_back():
    agent, model, sink, _ = make(["not json", "still not json"])
    reply = await agent.handle_text("hello")
    assert reply.fallback and reply.say == FALLBACK_SAY and reply.actions == []
    assert [c["temperature"] for c in model.calls] == [0.4, 0.0]
    assert sink.delivered == []

    agent2, model2, _, _ = make(["{oops", turn("Morning!")])
    assert (await agent2.handle_text("hi")).say == "Morning!"


async def test_unreachable_model_does_not_retry():
    agent, model, _, _ = make()

    async def down(*a, **k):
        model.calls.append({})
        raise ChatError("ollama unreachable: connection refused")

    model.chat = down
    reply = await agent.handle_text("hi")
    assert reply.fallback and len(model.calls) == 1


async def test_event_turn_speaks_first():
    agent, model, _, _ = make([turn("Morning! Feet on the floor.")])
    reply = await agent.handle_event("arrived")
    assert reply.say.startswith("Morning")
    assert "[event] they just walked up" in model.calls[0]["messages"][-1]["content"]


async def test_new_day_resets_session_but_keeps_open_todos():
    agent, _, _, clock = make([
        turn("ok", [{"tool": "add_todo", "args": {"title": "Taxes", "priority": "normal"}},
                    {"tool": "add_todo", "args": {"title": "Gym", "priority": "low"}}],
             phase="rolling"),
        turn("ok", [{"tool": "complete_todo", "args": {"title": "gym"}}], phase="rolling"),
        turn("New day."),
    ])
    await agent.handle_text("add taxes and gym")
    await agent.handle_text("did the gym")
    clock.at = datetime(2026, 12, 1, 6, 50, tzinfo=TZ)
    await agent.handle_text("morning")
    s = agent.state
    assert s.day == "2026-12-01" and s.turns == 1
    assert s.open_todos() == ["Taxes"] and len(s.history) == 2


async def test_compaction_folds_old_turns_into_a_summary():
    long = "x" * 300
    agent, model, _, _ = make([turn(long), turn(long), turn(long), "They agreed to laundry.",
                               turn("next")], budget=300)
    for t in ("a", "b", "c"):
        await agent.handle_text(t)
    await agent._compactor  # the background task scheduled after the turn
    assert agent.state.summary == "They agreed to laundry."
    assert agent.state.history_tokens() <= 300
    assert agent.state.history[0]["role"] == "user"
    await agent.handle_text("d")
    msgs = model.calls[-1]["messages"]
    assert msgs[1] == {"role": "system", "content": "Earlier this morning: They agreed to laundry."}
    summary_call = model.calls[3]
    assert summary_call["schema"] is None and summary_call["max_tokens"] == 110


def test_state_file_round_trip(tmp_path):
    store = StateStore(tmp_path / "coach" / "state.json")
    s = CoachState(day="2026-11-30", phase="planning")
    s.add_todo("Slides", "high")
    store.save(s)
    back = store.load()
    assert back.phase == "planning" and back.open_todos() == ["Slides (!)"]
    (tmp_path / "coach" / "state.json").write_text("{corrupt")
    assert store.load().phase == "waking"


def test_system_prompt_stays_small():
    # The prefix is evaluated on a Pi 4 CPU after every model load. Keep it lean.
    from coach.memory import estimate_tokens
    assert estimate_tokens(SYSTEM_PROMPT) < 1000


# ---------- spend tracking ----------

class PricedChat(FakeChat):
    """FakeChat that reports a cost for every call, like FalChat."""

    async def chat(self, messages, *, schema, max_tokens, temperature):
        out = await super().chat(messages, schema=schema, max_tokens=max_tokens,
                                 temperature=temperature)
        self.last_usage = {"cost": 0.0004, "prompt_tokens": 900, "completion_tokens": 40}
        return out


def priced(replies, **kw):
    agent, _, sink, clock = make(**kw)
    model = PricedChat(replies)
    agent.model = model
    recorded = []

    async def on_usage(usage, purpose):
        recorded.append((purpose, usage["cost"]))

    agent._on_usage = on_usage
    return agent, model, recorded


async def test_every_paid_call_is_recorded_once_including_retries():
    agent, model, recorded = priced(["not json", turn("Morning!")])
    reply = await agent.handle_text("hi")
    assert reply.say == "Morning!"
    assert recorded == [("turn", 0.0004), ("turn", 0.0004)]  # the bad attempt was billed too
    assert model.last_usage == {}


async def test_summary_calls_are_recorded_as_summary():
    long = "x" * 300
    agent, model, recorded = priced([turn(long), turn(long), turn(long), "They agreed."],
                                    budget=300)
    for t in ("a", "b", "c"):
        await agent.handle_text(t)
    await agent._compactor
    assert [p for p, _ in recorded] == ["turn", "turn", "turn", "summary"]


async def test_a_broken_ledger_never_breaks_a_turn():
    agent, _, _ = priced([turn("Still here.")])

    async def boom(usage, purpose):
        raise RuntimeError("database down")

    agent._on_usage = boom
    assert (await agent.handle_text("hi")).say == "Still here."


async def test_budget_gate_skips_the_model_and_says_why():
    from coach.agent import BUDGET_SAY
    agent, model, recorded = priced([turn("should not be used")])

    async def no():
        return False

    agent._budget_ok = no
    reply = await agent.handle_text("hi")
    assert reply.say == BUDGET_SAY and reply.fallback and reply.actions == []
    assert model.calls == [] and recorded == []


async def test_budget_check_failure_allows_the_turn():
    agent, _, _ = priced([turn("Morning!")])

    async def broken():
        raise RuntimeError("ledger unreachable")

    agent._budget_ok = broken
    assert (await agent.handle_text("hi")).say == "Morning!"


async def test_spend_hooks_write_the_ledger_and_enforce_the_cap(app, db):
    from coach import _spend_hooks
    services = app.state.services
    on_usage, budget_ok = _spend_hooks(services, "google/gemini-2.5-flash")
    await on_usage({"cost": 0.0004, "prompt_tokens": 900, "completion_tokens": 40}, "turn")
    row = await db.fetchrow("SELECT provider, model, purpose, est_usd, units FROM api_spend"
                            " WHERE purpose = 'coach.turn'")
    assert row["provider"] == "fal" and row["model"] == "google/gemini-2.5-flash"
    assert float(row["est_usd"]) == 0.0004 and row["units"] == {"in": 900, "out": 40}
    assert await budget_ok() is True
    services.spend.caps[services.spend.ledger] = 0.0001  # already over this tiny cap
    assert await budget_ok() is False
