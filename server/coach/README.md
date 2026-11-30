# Morning coach (server/coach/)

Transcribed speech → always-on local agent (Qwen 2.5 on Ollama) → spoken reply + validated
mirror actions. One model call per turn. Runs inside `mirror-api`; no extra process except
Ollama.

```
POST /api/coach/turn   {"text": "ugh five more minutes"}
POST /api/coach/event  {"kind": "arrived" | "silence" | "snooze" | "phone_pickup" | "timer_done" | "left"}
GET  /api/coach/state
```

Both POSTs answer:

```json
{"say": "Deal, but sit up first. I'll put on something gentle.",
 "phase": "waking",
 "actions":  [{"tool": "play_morning_music", "args": {"mood": "calm"}}],
 "failed":   [],
 "rejected": [],
 "latency_ms": 9400, "prompt_tokens_est": 1010, "fallback": false}
```

The same reply goes out on the WebSocket as `coach.say` (mirror), and each action as
`coach.<tool>` (`delegate_task` goes to the phone, everything else to all clients). To
deliver actions through a different networking layer, implement `ActionSink` in
`coach/sink.py`.

| File | What |
| --- | --- |
| `tools.py` | Tool argument models, the JSON schema passed to Ollama, `parse_turn()` validation |
| `prompt.py` | System prompt (static, cached) and the one-line `[state]` block |
| `memory.py` | Structured state, rolling history, summary, atomic JSON persistence |
| `model.py` | `OllamaChat` (`/api/chat` with `format`, `keep_alive=-1`) and `FakeChat` |
| `agent.py` | `CoachAgent.handle_text()` / `handle_event()`, compaction, fallbacks |
| `sink.py` | `HubSink` (WebSocket hub), `RecordingSink` (tests) |
| `../mirror_api/routers/coach.py` | HTTP routes |
| `../tests/coach/test_coach.py` | 16 tests, no model needed |
| `../scripts/bench_coach.py` | Runs the agent against a real Ollama model and times it |

---

## 1. Model, quantization and the agent runtime

### Measured on the real Pi 4 (2026-11-29)

One model was tested: **Qwen3 1.7B** (`qwen3:1.7b`, Q4_K_M, thinking off), running on the
Pi alongside MagicMirror and `mirror-api`, through the real `CoachAgent` with
`scripts/bench_coach.py` (10 turns across 8 scenarios).

| Measure | Result |
| --- | --- |
| Time per turn | **median 48 s, worst 72 s** (range 42–72 s) |
| Output speed | **1.7 tokens/s** (a turn is 60–90 output tokens) |
| Prompt evaluation | 5–25 s per turn (~820 prompt tokens reported per turn) |
| First load and warm-up | 133 s |
| Valid JSON | 10/10 turns: no fallbacks, no rejected actions |
| Automated checks | 15/18 |
| RAM available while loaded | ~1.4 GB (3.1 GB once Ollama was stopped) |
| CPU temperature | 62 °C at start, **83 °C at the end, with the soft thermal limit hit** (`throttled=0xe0008`) |

What the replies showed:

- **Worked:** short replies every time; added "finish the deck" as a to-do and delegated
  the haircut in one turn; played upbeat music when asked; sensible lines for "arrived",
  phone pickup and "I don't want to do anything".
- **Failed:** both reminders. "Call mom at 8:15" got a 2-minute timer, and "meds in 20
  minutes" got music. "I finished the deck" started a timer instead of `complete_todo`.
- **Copied the prompt:** three replies repeated example 1 almost word for word ("Deal, but
  let's make them count…") to inputs it didn't fit.

**The JSON schema is not what makes it slow.** The same model with no schema wrote 2.3
tokens/s, a simple schema 2.3, and the full coach schema 2.0, all with the CPU already hot.
The model itself is the limit on this CPU, made worse by heat.

**Conclusion: a local model on this Pi 4 is not usable for spoken coaching.** Nearly a
minute per reply, and the reliability isn't there. Options, best first:

1. **Run the coach on Claude Haiku 5.5 through the existing Claude client and spend
   ledger.** Expect 1–3 s per turn; a `ChatModel` for it is about 30 lines against
   `providers/llm/claude.py`, and the schema, validation and memory are unchanged. Costs a
   fraction of a cent per turn against the $5/month cap (not measured).
2. **Cool the Pi** (heatsink and fan). It was throttling by the end, so this would help,
   but even unthrottled it would likely stay far above 10 s per turn [UNTESTED].
3. **Run the model on another machine** on the home network (`COACH_OLLAMA_URL` points
   anywhere), e.g. the desktop with the 3080.
4. **A smaller model** (e.g. `qwen3:0.6b`): faster, but reliability would likely drop
   further [UNTESTED].

Two latency tricks still apply to any backend: stream the `say` field to TTS (it is the
first key, so speech can start before the actions finish; not built yet), and keep the
static prefix cached (section 2).

### Ollama setup on the Pi (as installed for the test)

Installed without `sudo` into `~/.local/ollama` (official arm64 build, 0.40.19, 2.3 GB
unpacked; the model is 1.4 GB in `~/.ollama`). It was started as a transient user unit
and **stopped after the test**; it does not start on boot:

```bash
systemd-run --user --unit=ollama-coach \
  -E OLLAMA_HOST=127.0.0.1:11434 -E OLLAMA_KEEP_ALIVE=-1 -E OLLAMA_NUM_PARALLEL=1 \
  -E OLLAMA_MAX_LOADED_MODELS=1 -E OLLAMA_CONTEXT_LENGTH=2048 \
  ~/.local/ollama/bin/ollama serve
```

Why those settings: `KEEP_ALIVE=-1` stops a reload (133 s) between turns; one parallel
slot keeps one KV cache, so the prompt prefix is reused; loopback only, because the API is
the only client. Then in `.env`:

```ini
COACH_LLM=ollama
COACH_MODEL=qwen3:1.7b
COACH_THINK=false
```

At startup the API warms the model in the background (`coach/lifecycle.py`). To remove
everything: `rm -rf ~/.local/ollama ~/.ollama` on the Pi.

### OpenClaw, Muse, Instinct

- **OpenClaw** is a real, well-documented always-on agent gateway (Node.js) with an Ollama
  provider (`openclaw models set ollama/<model>`, native `/api/chat`, streaming plus tool
  calls), session pruning (trims old tool results in memory before each call), compaction
  (persists a summary of older turns) and heartbeats. Its own docs and third-party guides
  say context length is the most common reason it underperforms on local models, and most
  Pi guides run OpenClaw on the Pi with the *model in the cloud*.
  **I recommend against it for this build.** On a 4 GB Pi 4 it would share RAM with
  MagicMirror, the API and the model, and its general-purpose agent prompt and tool surface
  run to thousands of tokens. Every one of those is CPU prompt-eval time on the Pi. The
  three ideas worth taking from it are built here instead, sized for a 2,048-token window:
  pruning (`pending_results` replaces tool-result messages), compaction (the rolling
  summary), and an always-on loop (events via `/api/coach/event`).
  If you later run the model in the cloud, OpenClaw becomes reasonable: expose the coach
  tools as HTTP endpoints and let OpenClaw call them.
- **Muse** and **Instinct**: I found no documentation for an agent framework under
  either name. If you have a link or repository, send it and I'll check it against this
  design.

---

## 2. Staying always-on with minimal tokens

The agent is a long-lived object in the API process. "Always on" means: model resident
(`keep_alive=-1`), state on disk (survives restarts), events can start a turn without
speech. Token use is kept small by four rules:

1. **Static prefix, changing tail.** Message order is
   `[system prompt] [summary] [history…] [new user message]`. Ollama's runner reuses the
   KV cache for the longest prefix matching the previous request, so only new tokens are
   evaluated. Everything that changes per turn (clock, phase, to-dos, weather) is packed
   into one `[state]` line *inside the new user message*, never into the system prompt.
   A test (`test_history_is_a_stable_prefix_across_turns`) guards this.
2. **History stored byte-for-byte as sent**, including the raw model JSON, so the cached
   prefix matches exactly.
3. **No tool-result round trip.** The model emits reply and actions together; outcomes
   ("play_morning_music FAILED (no mirror connected)") ride in a `[done]` line on the
   *next* turn. That halves model calls compared with the usual call → tool → call loop.
4. **Code owns the facts.** To-dos, delegated tasks and the phase are kept by code from
   executed actions and re-sent in `[state]`, so the model never needs old turns to
   remember them. When history passes `COACH_HISTORY_BUDGET` (700 estimated tokens),
   the oldest pairs are folded into a ≤60-word summary by one small, unconstrained call
   that runs right after a reply has been sent. A new day starts a fresh session; only
   unfinished to-dos carry over.

Budget at 2,048 context: system prompt ~950 tokens (estimate), summary ≤ 120, history ≤ 700,
new message ~60, reply ≤ 220. Total stays under ~2,050 in the worst case. If you raise the
history budget, raise `COACH_NUM_CTX` too.

---

## 3. The coach's behaviour

The system prompt is in `prompt.py` (`SYSTEM_PROMPT`). It gives the coach a name (Sol), an
ordered job (out of bed → one 2–10 minute first task with a timer → top three priorities →
delegate annoying tasks), a speaking style (1–3 sentences, under 40 words, leads with a
concrete step, at most one question, shrinks the step when the person resists, names
doomscrolling once and redirects) and action rules (only on agreement or when harmless;
only values the person said or that are in `[state]`; ask instead of guessing). It carries
two short examples because small models follow examples far better than rules.

The longer dialogues below are for testing and tuning, not for the prompt (they would cost
prefix tokens on every model load).

**Negotiating a first task**

```
[event: arrived 06:48]
Sol:  Morning! Before anything else: feet on the floor. I'll put on something gentle.
      → play_morning_music {mood: calm}
User: no. ten more minutes
Sol:  Ten minutes in bed turns into thirty. How about two minutes sitting up with the music, then decide?
User: fine. I'm sitting
Sol:  That's the hard part done. Quick one: brush teeth or make coffee first?
User: coffee
Sol:  Coffee it is. Five-minute timer, go.
      → start_timer {minutes: 5, label: "Make coffee"}   phase: first_task
[event: timer_done]
Sol:  Timer's up. Coffee in hand?
User: yeah
Sol:  Nice, momentum. What are the three things that matter today?
      → push_mirror_message {text: "Coffee done", style: celebrate, seconds: 20}   phase: planning
```

**Doomscrolling**

```
[event: phone_pickup]
Sol:  Phone's out. Is that for something, or is the feed winning?
User: just checking stuff
Sol:  Give it back to me for ten minutes. Then you can check whatever's left. Deal?
User: ok deal
Sol:  Deal. I'll nudge you at the ten.
      → set_reminder {text: "Phone break over", when: "+10m"}
```

**Prioritising and delegating in one turn**

```
User: I have to finish the deck, email Sarah about the invoice, book a haircut, and the kitchen is a mess
Sol:  The deck is today's big one. Sarah's email and the haircut go to your phone queue. Kitchen gets a ten-minute timer after the deck.
      → add_todo {title: "Finish the deck", priority: high}
      → delegate_task {task: "Email Sarah about the invoice", kind: email_draft}
      → delegate_task {task: "Book a haircut", kind: booking}
      → add_todo {title: "Ten-minute kitchen reset", priority: low}
```

**Missing information: ask instead of guessing**

```
User: remind me to call mom
Sol:  Sure. When: after breakfast or at a set time?
User: like 8:15
Sol:  Done, 8:15.
      → set_reminder {text: "Call mom", when: "08:15"}
```

---

## 4. Tools and how the JSON is enforced

| Tool | Arguments |
| --- | --- |
| `add_todo` | `title` (2–80 chars), `priority` high \| normal \| low |
| `complete_todo` | `title` (fuzzy-matched against open to-dos) |
| `set_reminder` | `text` (2–80), `when` `"+10m"` (≤ 12 h) or `"07:45"` |
| `start_timer` | `minutes` 1–90, `label` (2–40) |
| `play_morning_music` | `mood` calm \| upbeat \| focus |
| `stop_music` | none |
| `push_mirror_message` | `text` (≤ 60), `style` info \| nudge \| celebrate, `seconds` 3–600 |
| `delegate_task` | `task` (3–120), `kind` email_draft \| errand \| booking \| research \| other |

Relative reminders exist because small models are bad at clock arithmetic: "in ten
minutes" becomes `+10m`, and the receiving side does the maths.

Every turn is one object:

```json
{"say": "...", "phase": "waking|up|planning|first_task|rolling|wrap",
 "actions": [{"tool": "<name>", "args": {...}}, ...]}
```

Three layers keep parameters from being invented:

1. **Grammar-constrained decoding.** `turn_schema()` is sent as Ollama's `format`. Each
   action is an `anyOf` variant whose `tool` is a one-value enum and whose `args` object is
   closed (`additionalProperties: false`, all keys required, enums for every choice). The
   model physically cannot emit an unknown tool or key, as far as Ollama's schema-to-grammar
   conversion supports these keywords.
2. **Validation after decoding.** Ollama's grammar may not enforce every keyword
   (`pattern`, `maxLength`, `anyOf` support has varied between versions), so `parse_turn()`
   re-validates each action with pydantic. Bad actions are dropped one by one (the reply
   and the good actions survive), duplicates are removed, and at most 4 run. Dropped
   actions are returned in `rejected` and told to the model on the next turn.
3. **Retry, then a safe fallback.** Unusable output gets one retry at temperature 0; after
   that the coach says "Sorry, I lost that. Say it once more?" and runs nothing. An
   unreachable Ollama is not retried.

**Why `format` and not Ollama's `tools` field:** Qwen 2.5's native tool calling (Hermes
style `<tool_call>` tags, parsed by Ollama's template) works, but it is not
grammar-constrained, and small models often answer with either text or tool calls rather
than both. A single constrained object gets speech and several actions in one pass,
which is what the mirror needs.

---

## Spend tracking

With `COACH_LLM=fal`, every paid model call (each turn attempt, retries included, and each
background summary) is written to the spend ledger as provider `fal`, purpose
`coach.turn` or `coach.summary`, using the cost fal reports in `usage.cost`. It counts
against the same monthly cap as everything else. Before each turn the coach checks the
cap; once it is reached it answers with a short "out of AI budget" line and makes no call.
A ledger or database failure never blocks a turn: the call goes ahead and the failure is
logged. Local (Ollama) and fake models are not recorded, since they cost nothing.

## 5. Not verified yet

- Only Qwen3 1.7B was run on the Pi (section 1). Ollama accepted the full schema
  (`anyOf`, `pattern`) and every turn came back as valid JSON. Nothing else was measured.
- Whether Ollama reuses the cached prompt between turns is unclear from the numbers:
  every turn reported ~820 prompt tokens, but prompt time varied from 5 to 25 s.
- The `[state]` line does not yet include calendar or weather. Pass
  `extra_state=lambda: ["first event 09:30 standup", "54F rain"]` to `CoachAgent`, fed
  from `integrations.today`.
- Nothing on the mirror consumes `coach.*` WebSocket events yet (`MMM-Stylist` needs
  handlers for `coach.say`, timers, messages, music), and presence does not yet call
  `/api/coach/event` with `arrived`.
- Token counts in the code are estimates (characters ÷ 3), not tokenizer counts.

## Sources

- [OpenClaw: Ollama provider](https://docs.openclaw.ai/providers/ollama),
  [session pruning](https://docs.openclaw.ai/concepts/session-pruning),
  [compaction](https://docs.openclaw.ai/reference/session-management-compaction/compaction),
  [Ollama's OpenClaw integration](https://docs.ollama.com/integrations/openclaw),
  [Raspberry Pi: OpenClaw](https://www.raspberrypi.com/news/turn-your-raspberry-pi-into-an-ai-agent-with-openclaw/)
- [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs),
  [Ollama chat API](https://docs.ollama.com/api/chat)
- [Qwen function calling](https://qwen.readthedocs.io/en/latest/framework/function_call.html),
  [llama.cpp function calling (Qwen 2.5 → Hermes format)](https://sources.debian.org/src/llama.cpp/8064%2Bdfsg-2/docs/function-calling.md)
- [Qwen3 on Ollama](https://ollama.com/library/qwen3),
  [Qwen2.5-3B-Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF),
  [bartowski ARM quants](https://huggingface.co/bartowski/Qwen2.5-3B-Instruct-GGUF),
  [Pi 5 LLM benchmarks](https://stratospherelinuxips.readthedocs.io/en/develop/immune/research_rpi_llm_performance.html)
