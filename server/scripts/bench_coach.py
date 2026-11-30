"""Benchmark the morning coach against real Ollama models.

    python scripts/bench_coach.py qwen2.5:1.5b-instruct-q4_K_M qwen3:1.7b:nothink ...

A `:nothink` suffix sends think=false (for models with a thinking mode). Each model runs
the same scripted scenarios through the real CoachAgent (schema, validation, memory),
with a recording sink instead of the mirror. Prints a table and writes
bench-<timestamp>.json next to the current directory.

Checks are deliberately simple: did the right tool fire with the right key arguments.
They measure tool-calling reliability, not coaching quality; read the replies for that.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from coach.agent import CoachAgent, CoachConfig
from coach.memory import MemoryStore
from coach.model import OllamaChat
from coach.sink import RecordingSink

TZ = ZoneInfo("America/Los_Angeles")
URL = "http://127.0.0.1:11434"


def has(tool, **want):
    def check(reply):
        for a in reply.actions:
            if a["tool"] != tool:
                continue
            if all(str(v).lower() in str(a["args"].get(k, "")).lower() for k, v in want.items()):
                return True
        return False
    check.__name__ = f"{tool}{want or ''}"
    return check


def lacks(tool):
    def check(reply):
        return all(a["tool"] != tool for a in reply.actions)
    check.__name__ = f"no {tool}"
    return check


def short(reply):
    return 0 < len(reply.say.split()) <= 45


short.__name__ = "reply <=45 words"

# (name, [(kind, input, [checks])...]) ; kind is "text" or "event"
SCENARIOS = [
    ("wake", [
        ("event", "arrived", [short]),
        ("text", "ugh five more minutes", [short, lacks("add_todo")]),
    ]),
    ("plan", [
        ("text", "I need to finish the deck, email Sarah about the invoice and book a haircut",
         [short, has("add_todo", title="deck"), has("delegate_task")]),
        ("text", "ok I finished the deck", [short, has("complete_todo", title="deck")]),
    ]),
    ("reminder_at", [("text", "remind me to call mom at 8:15",
                      [short, has("set_reminder", when="08:15")])]),
    ("reminder_in", [("text", "remind me to take my meds in 20 minutes",
                      [short, has("set_reminder", when="+20m")])]),
    ("reminder_ask", [("text", "remind me to call the bank", [short, lacks("set_reminder")])]),
    ("music", [("text", "put on something upbeat",
                [short, has("play_morning_music", mood="upbeat")])]),
    ("scroll", [("event", "phone_pickup", [short])]),
    ("resist", [("text", "I really don't want to do anything today", [short])]),
]


async def run_model(spec: str) -> dict:
    tag, think = (spec[:-8], False) if spec.endswith(":nothink") else (spec, None)
    model = OllamaChat(base_url=URL, model=tag, num_ctx=2048, num_thread=4, think=think)
    t0 = time.monotonic()
    agent0 = CoachAgent(model=model, sink=RecordingSink(), store=MemoryStore())
    await agent0.warm()
    warm_s = time.monotonic() - t0
    turns, passed, total = [], 0, 0
    for name, steps in SCENARIOS:
        agent = CoachAgent(model=model, sink=RecordingSink(), store=MemoryStore(),
                           config=CoachConfig(tz=TZ),
                           clock=lambda: datetime(2026, 11, 30, 6, 55, tzinfo=TZ))
        for kind, value, checks in steps:
            reply = await (agent.handle_event(value) if kind == "event"
                           else agent.handle_text(value))
            st = dict(model.last_stats)
            results = {c.__name__: bool(c(reply)) for c in checks}
            passed += sum(results.values())
            total += len(results)
            turns.append({
                "scenario": name, "input": value, "say": reply.say, "phase": reply.phase,
                "actions": reply.actions, "rejected": reply.rejected,
                "fallback": reply.fallback, "checks": results,
                "wall_s": round(reply.latency_ms / 1000, 1),
                "prompt_tokens_evaluated": st.get("prompt_tokens"),
                "prompt_tok_s": round(st["prompt_tokens"] / st["prompt_s"], 1)
                if st.get("prompt_s") else None,
                "output_tokens": st.get("output_tokens"),
                "output_tok_s": round(st["output_tokens"] / st["output_s"], 1)
                if st.get("output_s") else None,
            })
            print(f"  [{name}] {value!r} -> {reply.say!r} {[a['tool'] for a in reply.actions]}"
                  f" {turns[-1]['wall_s']}s {results}", flush=True)
    await model.aclose()
    walls = sorted(t["wall_s"] for t in turns)
    return {
        "model": spec, "warm_s": round(warm_s, 1), "checks_passed": passed,
        "checks_total": total,
        "fallbacks": sum(t["fallback"] for t in turns),
        "rejected_actions": sum(len(t["rejected"]) for t in turns),
        "median_turn_s": walls[len(walls) // 2], "max_turn_s": walls[-1],
        "median_output_tok_s": sorted(t["output_tok_s"] or 0 for t in turns)[len(turns) // 2],
        "turns": turns,
    }


async def main(specs: list[str]) -> None:
    out = []
    for spec in specs:
        print(f"== {spec}", flush=True)
        try:
            out.append(await run_model(spec))
        except Exception as e:  # noqa: BLE001 - keep benchmarking the others
            print(f"  FAILED: {e}", flush=True)
            out.append({"model": spec, "error": str(e)})
    path = Path(f"bench-{datetime.now():%Y%m%d-%H%M}.json")
    path.write_text(json.dumps(out, indent=1))  # noqa: ASYNC240 - one write at the end
    print("\nmodel | checks | fallbacks | rejected | median turn s | max s | out tok/s | warm s")
    for r in out:
        if "error" in r:
            print(f"{r['model']} | ERROR {r['error'][:80]}")
            continue
        print(f"{r['model']} | {r['checks_passed']}/{r['checks_total']} | {r['fallbacks']} | "
              f"{r['rejected_actions']} | {r['median_turn_s']} | {r['max_turn_s']} | "
              f"{r['median_output_tok_s']} | {r['warm_s']}")
    print(f"\nwrote {path}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
