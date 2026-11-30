"""Coach memory: a small structured state, a rolling window of recent turns, and a rolling
summary of older ones. Persisted as one JSON file so a restart mid-morning resumes.

Three layers, cheapest first:
1. `CoachState` fields (phase, to-dos, delegated tasks). Code maintains these from executed
   actions, so the model never has to remember them; they are re-sent each turn in a
   one-line [state] block.
2. `history`: the last few messages, stored exactly as sent so the next request shares
   the longest possible prefix with the one before (KV-cache reuse).
3. `summary`: older turns folded into ~60 words by the model, during idle time.

A new calendar day starts a new session. Unfinished to-dos carry over; history and
summary do not.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from coach.model import Message


def estimate_tokens(text: str) -> int:
    # Qwen2.5's tokenizer averages roughly 3.5-4 characters per token on English. This is
    # an estimate for budgeting, not a count; err high.
    return len(text) // 3 + 1


@dataclass
class Todo:
    title: str
    priority: str = "normal"
    done: bool = False


@dataclass
class CoachState:
    day: str = ""
    phase: str = "waking"
    todos: list[Todo] = field(default_factory=list)
    delegated: list[dict[str, str]] = field(default_factory=list)
    summary: str = ""
    history: list[Message] = field(default_factory=list)
    pending_results: str = ""  # outcome of the last turn's actions, sent with the next turn
    turns: int = 0

    # --- to-dos (kept by code, not by the model) ---
    def open_todos(self) -> list[str]:
        order = {"high": 0, "normal": 1, "low": 2}
        todos = sorted((t for t in self.todos if not t.done), key=lambda t: order[t.priority])
        return [f"{t.title}{' (!)' if t.priority == 'high' else ''}" for t in todos]

    def add_todo(self, title: str, priority: str) -> bool:
        if any(t.title.lower() == title.lower() and not t.done for t in self.todos):
            return False
        self.todos.append(Todo(title, priority))
        return True

    def complete_todo(self, title: str) -> str | None:
        """Mark the best match done; returns its title, or None when nothing matches."""
        needle = title.lower()
        for t in self.todos:
            if not t.done and (needle in t.title.lower() or t.title.lower() in needle):
                t.done = True
                return t.title
        return None

    # --- session ---
    def roll_day(self, today: date) -> bool:
        if self.day == today.isoformat():
            return False
        self.day = today.isoformat()
        self.phase = "waking"
        self.todos = [t for t in self.todos if not t.done]
        self.delegated = []
        self.summary = ""
        self.history = []
        self.pending_results = ""
        self.turns = 0
        return True

    def history_tokens(self) -> int:
        return sum(estimate_tokens(m["content"]) for m in self.history)

    def split_for_compaction(self, budget: int) -> list[Message]:
        """Remove and return the oldest messages so history fits in half the budget.
        Messages leave in user/assistant pairs, so the window always starts on a user
        turn. Returns [] when history is within budget."""
        if self.history_tokens() <= budget:
            return []
        old: list[Message] = []
        while len(self.history) > 2 and self.history_tokens() > budget // 2:
            old.extend(self.history[:2])
            del self.history[:2]
        return old

    # --- persistence ---
    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CoachState:
        data = dict(data)
        data["todos"] = [Todo(**t) for t in data.get("todos", [])]
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> CoachState:
        try:
            return CoachState.from_json(json.loads(self.path.read_text()))
        except (FileNotFoundError, json.JSONDecodeError, TypeError, KeyError):
            return CoachState()

    def save(self, state: CoachState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".coach-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(state.to_json(), f)
        os.replace(tmp, self.path)  # atomic: a power cut never leaves half a file


class MemoryStore(StateStore):
    """In-memory store for tests."""

    def __init__(self) -> None:
        self._data: dict[str, Any] | None = None

    def load(self) -> CoachState:
        return CoachState.from_json(self._data) if self._data else CoachState()

    def save(self, state: CoachState) -> None:
        self._data = json.loads(json.dumps(state.to_json()))
