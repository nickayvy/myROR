"""The coach's tools: argument models, the JSON schema the model is constrained to, and
validation of what it produced.

One model turn returns one JSON object:

    {"say": "...", "phase": "...", "actions": [{"tool": "add_todo", "args": {...}}, ...]}

`turn_schema()` is passed to Ollama as `format`, so decoding is grammar-constrained to
that shape (tool names are an enum, every argument object is closed). Grammar support for
every keyword is not guaranteed across Ollama versions, so `parse_turn()` validates again
with pydantic and drops any action that fails. An action that is not in the registry, or
whose arguments do not validate, never reaches the mirror.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

MAX_ACTIONS = 4
SAY_MAX = 320

Phase = Literal["waking", "up", "planning", "first_task", "rolling", "wrap"]
PHASES: tuple[str, ...] = Phase.__args__  # type: ignore[attr-defined]

# "+10m" (relative, the model is bad at clock arithmetic) or "07:45" (absolute, 24 h)
WHEN_PATTERN = r"^(\+[1-9][0-9]{0,2}m|([01][0-9]|2[0-3]):[0-5][0-9])$"


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AddTodo(_Args):
    title: str = Field(min_length=2, max_length=80)
    priority: Literal["high", "normal", "low"] = "normal"


class CompleteTodo(_Args):
    title: str = Field(min_length=2, max_length=80)


class SetReminder(_Args):
    text: str = Field(min_length=2, max_length=80)
    when: str = Field(pattern=WHEN_PATTERN)

    @field_validator("when")
    @classmethod
    def _bound_relative(cls, v: str) -> str:
        if v.startswith("+") and int(v[1:-1]) > 720:
            raise ValueError("relative reminders are limited to 12 hours")
        return v


class StartTimer(_Args):
    minutes: int = Field(ge=1, le=90)
    label: str = Field(min_length=2, max_length=40)


class PlayMorningMusic(_Args):
    mood: Literal["calm", "upbeat", "focus"]


class StopMusic(_Args):
    pass


class PushMirrorMessage(_Args):
    text: str = Field(min_length=1, max_length=60)
    style: Literal["info", "nudge", "celebrate"] = "info"
    seconds: int = Field(default=30, ge=3, le=600)


class DelegateTask(_Args):
    task: str = Field(min_length=3, max_length=120)
    kind: Literal["email_draft", "errand", "booking", "research", "other"]


@dataclass(frozen=True)
class Tool:
    name: str
    args: type[_Args]
    hint: str  # one line for the system prompt; keep it short, it is in every prefix


TOOLS: dict[str, Tool] = {t.name: t for t in (
    Tool("add_todo", AddTodo, "title, priority high|normal|low"),
    Tool("complete_todo", CompleteTodo, "title (matches an existing to-do)"),
    Tool("set_reminder", SetReminder, 'text, when "+10m" or "07:45"'),
    Tool("start_timer", StartTimer, "minutes 1-90, label (use for the first small task)"),
    Tool("play_morning_music", PlayMorningMusic, "mood calm|upbeat|focus"),
    Tool("stop_music", StopMusic, "no args"),
    Tool("push_mirror_message", PushMirrorMessage,
         "text max 60 chars, style info|nudge|celebrate, seconds"),
    Tool("delegate_task", DelegateTask,
         "task, kind email_draft|errand|booking|research|other (sent to the phone queue)"),
)}


def _closed(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip pydantic's titles and close the object so the grammar cannot add keys."""
    props = {k: {kk: vv for kk, vv in v.items() if kk != "title"}
             for k, v in schema.get("properties", {}).items()}
    out: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    # Everything is required in the grammar: small models skip optional keys unpredictably,
    # and a required key with an enum is cheaper than a guess. Defaults still apply in
    # pydantic if a key ever goes missing.
    out["required"] = list(props)
    return out


def turn_schema() -> dict[str, Any]:
    variants = [{
        "type": "object",
        "properties": {"tool": {"type": "string", "enum": [t.name]},
                       "args": _closed(t.args.model_json_schema())},
        "required": ["tool", "args"],
        "additionalProperties": False,
    } for t in TOOLS.values()]
    return {
        "type": "object",
        "properties": {
            # "say" first: it is what the user waits for, and a streaming client can start
            # TTS as soon as the string closes.
            "say": {"type": "string", "maxLength": SAY_MAX},
            "phase": {"type": "string", "enum": list(PHASES)},
            "actions": {"type": "array", "maxItems": MAX_ACTIONS, "items": {"anyOf": variants}},
        },
        "required": ["say", "phase", "actions"],
        "additionalProperties": False,
    }


def tool_catalog() -> str:
    return "\n".join(f"- {t.name}: {t.hint}" for t in TOOLS.values())


class Action(BaseModel):
    tool: str
    args: dict[str, Any]


class Turn(BaseModel):
    say: str
    phase: str
    actions: list[Action]
    rejected: list[dict[str, Any]] = []  # what was dropped and why (logged, never executed)


class TurnParseError(ValueError):
    pass


def _extract_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Unconstrained fallbacks sometimes wrap the object in prose or ```json fences.
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise TurnParseError("no JSON object in model output") from None
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError as e:
            raise TurnParseError(f"invalid JSON: {e}") from None


def parse_turn(raw: str, *, previous_phase: str = "waking") -> Turn:
    """Validate a model turn. Raises TurnParseError only when there is nothing usable to
    say; bad actions are dropped individually."""
    data = _extract_json(raw)
    if not isinstance(data, dict):
        raise TurnParseError("model output is not an object")
    say = data.get("say")
    if not isinstance(say, str) or not say.strip():
        raise TurnParseError("missing 'say'")
    phase = data.get("phase") if data.get("phase") in PHASES else previous_phase

    actions: list[Action] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()
    raw_actions = data.get("actions") if isinstance(data.get("actions"), list) else []
    for item in raw_actions:
        if len(actions) >= MAX_ACTIONS:
            rejected.append({"action": item, "why": "too many actions"})
            continue
        if not isinstance(item, dict) or item.get("tool") not in TOOLS:
            rejected.append({"action": item, "why": "unknown tool"})
            continue
        tool = TOOLS[item["tool"]]
        try:
            args = tool.args.model_validate(item.get("args") or {}).model_dump()
        except ValidationError as e:
            rejected.append({"action": item, "why": e.errors(include_url=False)[0]["msg"]})
            continue
        key = json.dumps([tool.name, args], sort_keys=True)
        if key in seen:  # small models repeat themselves
            continue
        seen.add(key)
        actions.append(Action(tool=tool.name, args=args))
    return Turn(say=say.strip()[:SAY_MAX], phase=phase, actions=actions, rejected=rejected)
