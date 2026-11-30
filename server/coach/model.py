"""Chat backends for the coach: Ollama (on the Pi) and a scripted fake (tests, dev).

The Ollama client sends `format=<JSON schema>` so the output is grammar-constrained, and
`keep_alive=-1` so the model and its KV cache stay resident between turns.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any, Protocol

import httpx

Message = dict[str, str]


class ChatError(RuntimeError):
    pass


class ChatModel(Protocol):
    name: str

    async def chat(self, messages: list[Message], *, schema: dict[str, Any] | None,
                   max_tokens: int, temperature: float) -> str: ...


class OllamaChat:
    def __init__(self, *, base_url: str, model: str, num_ctx: int = 2048,
                 num_thread: int | None = None, keep_alive: int | str = -1,
                 think: bool | None = None, timeout_s: float = 300.0,
                 client: httpx.AsyncClient | None = None) -> None:
        self.name = f"ollama:{model}"
        self.model = model
        self.num_ctx = num_ctx
        self.num_thread = num_thread
        self.keep_alive = keep_alive
        # Models with a thinking mode (e.g. Qwen3) write hidden reasoning before answering,
        # which costs many seconds on a Pi. False turns it off. None sends nothing, which
        # models without a thinking mode require.
        self.think = think
        self.last_stats: dict[str, Any] = {}  # Ollama's timings for the last call
        self._client = client or httpx.AsyncClient(base_url=base_url.rstrip("/"),
                                                   timeout=timeout_s)

    async def chat(self, messages: list[Message], *, schema: dict[str, Any] | None,
                   max_tokens: int, temperature: float, allow_truncated: bool = False) -> str:
        options: dict[str, Any] = {
            "num_ctx": self.num_ctx,
            "num_predict": max_tokens,
            "temperature": temperature,
            "top_p": 0.8,  # Qwen2.5's recommended sampling
            "repeat_penalty": 1.05,
        }
        if self.num_thread:
            options["num_thread"] = self.num_thread
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        if schema is not None:
            body["format"] = schema
        if self.think is not None:
            body["think"] = self.think
        try:
            r = await self._client.post("/api/chat", json=body)
        except httpx.HTTPError as e:
            raise ChatError(f"ollama unreachable: {e}") from e
        if r.status_code != 200:
            raise ChatError(f"ollama {r.status_code}: {r.text[:200]}")
        data = r.json()
        ns = 1e9
        self.last_stats = {
            "prompt_tokens": data.get("prompt_eval_count", 0),
            "prompt_s": data.get("prompt_eval_duration", 0) / ns,
            "output_tokens": data.get("eval_count", 0),
            "output_s": data.get("eval_duration", 0) / ns,
            "load_s": data.get("load_duration", 0) / ns,
            "total_s": data.get("total_duration", 0) / ns,
        }
        if data.get("done_reason") == "length" and not allow_truncated:
            raise ChatError("output truncated (num_predict too small)")
        return data.get("message", {}).get("content", "")

    async def warm(self, system_prompt: str) -> None:
        """Load the model and evaluate the static prefix once, so the first real turn
        only pays for its own tokens."""
        await self.chat([{"role": "system", "content": system_prompt},
                         {"role": "user", "content": "ok"}],
                        schema=None, max_tokens=1, temperature=0.0, allow_truncated=True)

    async def aclose(self) -> None:
        await self._client.aclose()


class FakeChat:
    """Returns queued replies in order; records every request."""

    name = "fake"

    def __init__(self, replies: list[str | dict] | None = None) -> None:
        self.replies: deque[str] = deque()
        self.calls: list[dict[str, Any]] = []
        for r in replies or []:
            self.push(r)

    def push(self, reply: str | dict) -> None:
        self.replies.append(reply if isinstance(reply, str) else json.dumps(reply))

    async def chat(self, messages: list[Message], *, schema: dict[str, Any] | None,
                   max_tokens: int, temperature: float) -> str:
        self.calls.append({"messages": messages, "schema": schema,
                           "max_tokens": max_tokens, "temperature": temperature})
        if not self.replies:
            return json.dumps({"say": "I'm here.", "phase": "waking", "actions": []}) \
                if schema else "Nothing notable."
        return self.replies.popleft()

    async def warm(self, system_prompt: str) -> None:
        return None

    async def aclose(self) -> None:
        return None


FAL_CHAT_URL = "https://fal.run/openrouter/router/openai/v1/chat/completions"


class FalChat:
    """OpenAI-compatible chat through fal's OpenRouter route, using FAL_KEY.

    Structured output uses OpenAI's `response_format: json_schema` with `strict: true`.
    fal returns OpenRouter's cost in `usage.cost` (USD); it is kept in `last_usage` so the
    caller can write it to the spend ledger. `X-Fal-Store-IO: 0` asks fal not to keep the
    payload, as for every other fal call (HANDOFF A7). Verified 2026-11-29 with
    anthropic/claude-haiku-5.5 and google/gemini-2.5-flash.
    """

    def __init__(self, *, api_key: str, model: str, url: str = FAL_CHAT_URL,
                 timeout_s: float = 60.0, client: httpx.AsyncClient | None = None) -> None:
        if not api_key:
            raise ChatError("FAL_KEY is not set")
        self.name = f"fal:{model}"
        self.model = model
        self.url = url
        self._headers = {"Authorization": f"Key {api_key}", "X-Fal-Store-IO": "0"}
        self._client = client or httpx.AsyncClient(timeout=timeout_s)
        self.last_usage: dict[str, Any] = {}

    async def chat(self, messages: list[Message], *, schema: dict[str, Any] | None,
                   max_tokens: int, temperature: float) -> str:
        self.last_usage = {}  # set again only if this call reaches fal and is billed
        body: dict[str, Any] = {"model": self.model, "messages": messages,
                                "max_tokens": max_tokens, "temperature": temperature}
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "turn", "strict": True, "schema": schema}}
        try:
            r = await self._client.post(self.url, headers=self._headers, json=body)
        except httpx.HTTPError as e:
            raise ChatError(f"fal unreachable: {e}") from e
        if r.status_code != 200:
            raise ChatError(f"fal {r.status_code}: {r.text[:200]}")
        data = r.json()
        self.last_usage = data.get("usage") or {}
        choice = (data.get("choices") or [{}])[0]
        if choice.get("finish_reason") == "length":
            raise ChatError("output truncated (max_tokens too small)")
        return (choice.get("message") or {}).get("content") or ""

    async def aclose(self) -> None:
        await self._client.aclose()
