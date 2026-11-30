"""The always-on coach: transcribed text (or a sensor event) in, spoken reply and validated
mirror actions out.

One model call per turn. The model returns its reply *and* its actions together, the
actions run, and their outcome rides along with the next turn instead of triggering a
second call. On a Pi 4 a second call would double the wait for every tool use.

    agent = CoachAgent(model=OllamaChat(...), sink=HubSink(hub), store=StateStore(path))
    reply = await agent.handle_text("ugh five more minutes")
    reply = await agent.handle_event("arrived")     # the coach speaks first
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from coach.memory import CoachState, StateStore, estimate_tokens
from coach.model import ChatError, ChatModel, Message
from coach.prompt import SUMMARY_PROMPT, SYSTEM_PROMPT, state_block
from coach.sink import ActionSink
from coach.tools import Action, Turn, TurnParseError, parse_turn, turn_schema

log = logging.getLogger(__name__)

EventKind = Literal["arrived", "silence", "snooze", "phone_pickup", "timer_done", "left"]
EVENT_TEXT: dict[str, str] = {
    "arrived": "[event] they just walked up to the mirror. Greet them and start the morning.",
    "silence": "[event] they have been quiet for a while. Nudge gently with the next step.",
    "snooze": "[event] they hit snooze again.",
    "phone_pickup": "[event] they picked up their phone and are scrolling.",
    "timer_done": "[event] the timer just finished. Check if the task is done.",
    "left": "[event] they walked away. Say one short line for later.",
}

FALLBACK_SAY = "Sorry, I lost that. Say it once more?"
BUDGET_SAY = ("I'm out of AI budget for this month, so I'll stay quiet. "
              "Your list is still on the phone.")

UsageHook = Callable[[dict[str, Any], str], Awaitable[None]]  # (usage, purpose)
BudgetGate = Callable[[], Awaitable[bool]]  # True: a paid call is allowed


@dataclass
class CoachReply:
    say: str
    phase: str
    actions: list[dict[str, Any]] = field(default_factory=list)  # delivered, validated
    failed: list[dict[str, Any]] = field(default_factory=list)   # validated, sink said no
    rejected: list[dict[str, Any]] = field(default_factory=list)  # never executed
    latency_ms: int = 0
    prompt_tokens_est: int = 0
    fallback: bool = False


@dataclass
class CoachConfig:
    history_budget_tokens: int = 700  # history beyond this is folded into the summary
    max_reply_tokens: int = 220
    temperature: float = 0.4
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))


class CoachAgent:
    def __init__(self, *, model: ChatModel, sink: ActionSink, store: StateStore,
                 config: CoachConfig | None = None,
                 clock: Callable[[], datetime] | None = None,
                 extra_state: Callable[[], list[str]] | None = None,
                 on_usage: UsageHook | None = None,
                 budget_ok: BudgetGate | None = None) -> None:
        self.model = model
        self.sink = sink
        self.store = store
        self.cfg = config or CoachConfig()
        self._clock = clock or (lambda: datetime.now(self.cfg.tz))
        # Optional one-liners from elsewhere (first calendar event, weather, finished
        # delegated tasks), e.g. lambda: ["first event 09:30 standup"]. May be async.
        self._extra_state = extra_state or (lambda: [])
        # Spend tracking. The model leaves its last call's usage (with fal's reported cost)
        # on `last_usage`; every paid call, retries and summaries included, is handed to
        # on_usage once. budget_ok is asked before a turn; False skips the model.
        self._on_usage = on_usage
        self._budget_ok = budget_ok
        self._lock = asyncio.Lock()  # one model, one turn at a time
        self._schema = turn_schema()
        self._compactor: asyncio.Task | None = None
        self.state: CoachState = store.load()

    # ---------- public API ----------
    async def handle_text(self, text: str) -> CoachReply:
        text = " ".join(text.split())[:500]
        if not text:
            return CoachReply(say="", phase=self.state.phase)
        return await self._turn(f"[heard] {text}")

    async def handle_event(self, kind: EventKind) -> CoachReply:
        return await self._turn(EVENT_TEXT[kind])

    def snapshot(self) -> dict[str, Any]:
        s = self.state
        return {"day": s.day, "phase": s.phase, "turns": s.turns,
                "todos": [t.__dict__ for t in s.todos], "delegated": s.delegated,
                "summary": s.summary, "history_tokens_est": s.history_tokens()}

    async def warm(self) -> None:
        warm = getattr(self.model, "warm", None)
        if warm:
            await warm(SYSTEM_PROMPT)

    async def aclose(self) -> None:
        if self._compactor and not self._compactor.done():
            await asyncio.wait([self._compactor], timeout=30)

    # ---------- one turn ----------
    async def _turn(self, body: str) -> CoachReply:
        async with self._lock:
            started = time.monotonic()
            now = self._clock()
            self.state.roll_day(now.date())
            extra = self._extra_state()
            if inspect.isawaitable(extra):
                try:
                    extra = await extra
                except Exception:  # noqa: BLE001 - optional context; never block a turn
                    log.exception("coach: extra_state failed")
                    extra = []
            user_msg = self._user_message(now, body, extra)
            messages = self._messages(user_msg)

            if await self._allowed():
                turn, raw, fallback = await self._ask(messages)
            else:
                turn = Turn(say=BUDGET_SAY, phase=self.state.phase, actions=[])
                raw, fallback = turn.model_dump_json(include={"say", "phase", "actions"}), True
            delivered, failed, notes = await self._execute(turn.actions)
            self._remember(user_msg, raw, turn, delivered, failed, notes)

            reply = CoachReply(
                say=turn.say, phase=turn.phase,
                actions=[a.model_dump() for a in delivered],
                failed=[a.model_dump() for a in failed],
                rejected=turn.rejected,
                latency_ms=int((time.monotonic() - started) * 1000),
                prompt_tokens_est=sum(estimate_tokens(m["content"]) for m in messages),
                fallback=fallback,
            )
            if turn.rejected:
                log.warning("coach dropped actions: %s", turn.rejected)
        try:
            await self.sink.say(reply.say, phase=reply.phase)
        except Exception:  # noqa: BLE001 - a dead mirror must not lose the turn
            log.exception("coach: sink.say failed")
        self._schedule_compaction()
        return reply

    async def _allowed(self) -> bool:
        if self._budget_ok is None:
            return True
        try:
            return await self._budget_ok()
        except Exception:  # noqa: BLE001 - a ledger outage must not silence the coach
            log.exception("coach: budget check failed; allowing the turn")
            return True

    async def _note_usage(self, purpose: str) -> None:
        usage = getattr(self.model, "last_usage", None)
        if not usage:
            return
        self.model.last_usage = {}  # count each call once
        if self._on_usage is None:
            return
        try:
            await self._on_usage(dict(usage), purpose)
        except Exception:  # noqa: BLE001 - never lose a turn over bookkeeping
            log.exception("coach: recording usage failed")

    def _user_message(self, now: datetime, body: str, extra: list[str]) -> str:
        clock = now.strftime("%H:%M %a")
        lines = [state_block(clock=clock, phase=self.state.phase,
                             todos=self.state.open_todos(), extra=list(extra))]
        if self.state.pending_results:
            lines.append(f"[done] {self.state.pending_results}")
        lines.append(body)
        return "\n".join(lines)

    def _messages(self, user_msg: str) -> list[Message]:
        # Order matters for cache reuse: static system prompt, then the summary (changes
        # only on compaction), then history (append-only between compactions), then the
        # new message. Anything changing earlier in the list would invalidate the cache
        # for everything after it.
        msgs: list[Message] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if self.state.summary:
            msgs.append({"role": "system",
                         "content": f"Earlier this morning: {self.state.summary}"})
        msgs.extend(self.state.history)
        msgs.append({"role": "user", "content": user_msg})
        return msgs

    async def _ask(self, messages: list[Message]) -> tuple[Turn, str, bool]:
        """Constrained call, one stricter retry, then a canned reply with no actions."""
        prev = self.state.phase
        for attempt, temp in enumerate((self.cfg.temperature, 0.0)):
            try:
                try:
                    raw = await self.model.chat(messages, schema=self._schema,
                                                max_tokens=self.cfg.max_reply_tokens,
                                                temperature=temp)
                finally:
                    await self._note_usage("turn")  # paid even when the output is unusable
                return parse_turn(raw, previous_phase=prev), raw, False
            except (ChatError, TurnParseError) as e:
                log.warning("coach turn attempt %d failed: %s", attempt + 1, e)
                if isinstance(e, ChatError) and "unreachable" in str(e):
                    break  # retrying a dead server only adds latency
        turn = Turn(say=FALLBACK_SAY, phase=prev, actions=[])
        return turn, turn.model_dump_json(include={"say", "phase", "actions"}), True

    async def _execute(self, actions: list[Action]
                       ) -> tuple[list[Action], list[Action], list[str]]:
        delivered: list[Action] = []
        failed: list[Action] = []
        notes: list[str] = []
        for a in actions:
            try:
                ok, note = await self.sink.deliver(a)
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"error: {type(e).__name__}"
            self._apply(a, ok)
            (delivered if ok else failed).append(a)
            if ok:
                notes.append(f"{a.tool} ok" if note == "ok" else f"{a.tool} ok ({note})")
            else:
                notes.append(f"{a.tool} FAILED ({note})")
                log.info("coach action %s failed: %s", a.tool, note)
        return delivered, failed, notes

    def _apply(self, a: Action, ok: bool) -> None:
        """Keep the coach's own state in step with what actually happened."""
        if not ok:
            return
        if a.tool == "add_todo":
            self.state.add_todo(a.args["title"], a.args.get("priority", "normal"))
        elif a.tool == "complete_todo":
            self.state.complete_todo(a.args["title"])
        elif a.tool == "delegate_task":
            self.state.delegated.append({"task": a.args["task"], "kind": a.args["kind"]})

    def _remember(self, user_msg: str, raw: str, turn: Turn,
                  delivered: list[Action], failed: list[Action], notes: list[str]) -> None:
        s = self.state
        s.phase = turn.phase
        s.turns += 1
        # Stored exactly as sent and received, for prefix reuse on the next call.
        s.history.append({"role": "user", "content": user_msg})
        s.history.append({"role": "assistant", "content": raw})
        notes = notes + [
            f"{r['action'].get('tool', '?') if isinstance(r['action'], dict) else '?'}"
            f" not run ({r['why']})" for r in turn.rejected]
        s.pending_results = "; ".join(notes)
        self.store.save(s)

    # ---------- rolling summary ----------
    def _schedule_compaction(self) -> None:
        if self.state.history_tokens() <= self.cfg.history_budget_tokens:
            return
        if self._compactor and not self._compactor.done():
            return
        self._compactor = asyncio.create_task(self._compact())

    async def _compact(self) -> None:
        # Runs under the turn lock right after a reply was sent, i.e. while the person
        # is reacting. If they speak sooner, their turn waits for it (a few seconds).
        async with self._lock:
            old = self.state.split_for_compaction(self.cfg.history_budget_tokens)
            if not old:
                return
            transcript = "\n".join(f"{m['role']}: {m['content']}" for m in old)
            if self.state.summary:
                transcript = f"Previous summary: {self.state.summary}\n{transcript}"
            try:
                try:
                    text = await self.model.chat(
                        [{"role": "system", "content": SUMMARY_PROMPT},
                         {"role": "user", "content": transcript}],
                        schema=None, max_tokens=110, temperature=0.2)
                finally:
                    await self._note_usage("summary")
                self.state.summary = " ".join(text.split())[:480]
            except ChatError as e:
                # No model: keep what code already knows. The to-dos are in [state] anyway.
                log.warning("coach compaction failed, keeping old summary: %s", e)
            self.store.save(self.state)
