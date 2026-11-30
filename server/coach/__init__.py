"""Morning coach: an always-on, local-LLM agent that turns transcribed speech into a spoken
reply plus validated mirror actions. See coach/README.md."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from coach.agent import CoachAgent, CoachConfig, CoachReply
from coach.memory import StateStore
from coach.model import FakeChat, FalChat, OllamaChat
from coach.sink import HubSink

__all__ = ["CoachAgent", "CoachConfig", "CoachReply", "CoachDisabled", "get_agent"]


class CoachDisabled(RuntimeError):
    pass


def _delegator(services: Any):
    async def on_delegate(task: str, kind: str) -> str:
        from delegate import submit

        await submit(services, task, kind)
        return "queued"
    return on_delegate


def _outcomes(services: Any):
    """Finished delegated tasks the coach has not mentioned yet, as one [state] item."""
    async def extra() -> list[str]:
        from delegate import store

        rows = await store.unseen_outcomes(services.db)
        if not rows:
            return []
        await store.mark_seen(services.db, [r["id"] for r in rows])
        items = "; ".join(f"{r['summary']} ({r['status'].replace('_', ' ')})" for r in rows[:3])
        return [f"delegated tasks: {items}"]
    return extra


def _spend_hooks(services: Any, model_name: str):
    """Record each paid coach call in the spend ledger (purpose coach.turn / coach.summary)
    and stop calling the model once the monthly cap is reached."""
    from mirror_api.spend import SpendCapExceeded

    async def on_usage(usage: dict, purpose: str) -> None:
        await services.spend.record(
            provider="fal", model=model_name, purpose=f"coach.{purpose}",
            est_usd=Decimal(str(usage.get("cost") or 0)),
            units={"in": usage.get("prompt_tokens"), "out": usage.get("completion_tokens")})

    async def budget_ok() -> bool:
        try:
            await services.spend.check("coach")
        except SpendCapExceeded:
            return False
        return True

    return on_usage, budget_ok


def get_agent(services: Any) -> CoachAgent:
    agent = getattr(services, "coach", None)
    if agent is not None:
        return agent
    s = services.settings
    if s.coach_llm == "off":
        raise CoachDisabled("COACH_LLM=off")
    on_usage = budget_ok = None  # local and fake models cost nothing
    if s.coach_llm == "ollama":
        model: Any = OllamaChat(base_url=s.coach_ollama_url, model=s.coach_model,
                                num_ctx=s.coach_num_ctx, num_thread=s.coach_num_thread,
                                think=s.coach_think)
    elif s.coach_llm == "fal":
        model = FalChat(api_key=s.fal_key, model=s.coach_fal_model, timeout_s=20.0)
        on_usage, budget_ok = _spend_hooks(services, s.coach_fal_model)
    else:
        model = FakeChat()
    agent = CoachAgent(
        model=model, sink=HubSink(services.hub, on_delegate=_delegator(services)),
        store=StateStore(s.data_dir / "coach" / "state.json"),
        config=CoachConfig(history_budget_tokens=s.coach_history_budget, tz=s.tz),
        extra_state=_outcomes(services) if s.delegate_llm != "off" else None,
        on_usage=on_usage, budget_ok=budget_ok,
    )
    services.coach = agent
    return agent
