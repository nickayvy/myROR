"""Where executed actions go. The coach decides; a sink delivers.

`HubSink` pushes each action to the mirror (and phone, for delegated tasks) over this
backend's WebSocket hub. If your own networking layer delivers mirror commands, implement
`ActionSink.deliver` against it instead; nothing else in the coach changes.
"""

from __future__ import annotations

from typing import Any, Protocol

from coach.tools import Action


class ActionSink(Protocol):
    async def deliver(self, action: Action) -> tuple[bool, str]:
        """Send one validated action. Returns (ok, short note for the model)."""
        ...

    async def say(self, text: str, *, phase: str) -> None:
        """Hand the spoken reply to TTS / the mirror caption."""
        ...


# Which client sees which action. Delegated tasks belong on the phone.
AUDIENCE: dict[str, str] = {"delegate_task": "phone"}


class HubSink:
    def __init__(self, hub: Any, on_delegate: Any = None) -> None:
        self.hub = hub
        # async (task, kind) -> note. Hands delegate_task to the job queue (delegate/).
        self.on_delegate = on_delegate

    async def deliver(self, action: Action) -> tuple[bool, str]:
        if action.tool == "delegate_task" and self.on_delegate is not None:
            try:
                note = await self.on_delegate(action.args["task"], action.args["kind"])
            except Exception as e:  # noqa: BLE001 - database down: say so, don't crash the turn
                return False, f"could not queue ({type(e).__name__})"
            return True, note
        audience = AUDIENCE.get(action.tool, "all")
        n = await self.hub.broadcast(f"coach.{action.tool}", action.args, audience=audience)
        if n == 0:
            # Still "ok" for the coach's own state (to-dos live here), but tell the model
            # nothing is listening so it does not promise music that will not play.
            return (action.tool in ("add_todo", "complete_todo", "delegate_task"),
                    "no mirror connected")
        return True, "ok"

    async def say(self, text: str, *, phase: str) -> None:
        await self.hub.broadcast("coach.say", {"text": text, "phase": phase}, audience="mirror")


class RecordingSink:
    """Test sink: records everything, can be told to fail a tool."""

    def __init__(self, fail: set[str] | None = None) -> None:
        self.delivered: list[Action] = []
        self.said: list[str] = []
        self.fail = fail or set()

    async def deliver(self, action: Action) -> tuple[bool, str]:
        if action.tool in self.fail:
            return False, "device offline"
        self.delivered.append(action)
        return True, "ok"

    async def say(self, text: str, *, phase: str) -> None:
        self.said.append(text)
