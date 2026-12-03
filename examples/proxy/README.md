# `jevtools serve`: Jev behind an OpenAI-compatible endpoint

`jevtools serve` is a small HTTP proxy (spec §7.2.4). It speaks OpenAI Chat Completions with tools. Any client
that can point an OpenAI SDK's `base_url` somewhere can use Jev for tool calling, in any language, with no port of
jevtools. The client keeps sending its usual `messages` and `tools`. The proxy builds candidate pools in code, asks
Jev typed questions and sends back one of these:

- a `tool_calls` message;
- a confirm card or a clarify menu: an assistant message whose `content` is the question and whose `x_jev` lists
  the options;
- an empty stop marked `x_jev.outcome = "abstain"` or `"done"`.

Everything in this folder is a demo. The contacts, accounts and files in `data/` are **synthetic**. They are
generated from `jevtools.demo` by `examples/fixtures/regenerate.py`.

## 1. Run the proxy

```bash
pip install "jevtools[serve] @ git+https://github.com/umatter/jevtools@v0.1.0"   # not on PyPI; in a checkout: uv pip install -e ".[serve]"
export OPENROUTER_API_KEY=...        # or TYPESAFE_API_KEY=...
jevtools serve --config examples/proxy/jevtools.toml --host 127.0.0.1 --port 8787
```

`jevtools.toml` sets up four things:

- the backend: `auto` picks TypeSafe if `TYPESAFE_API_KEY` is set, else OpenRouter Decisions;
- default context: timezone, locale and user;
- three candidate sources read from JSON files: a `contacts` registry, an `accounts` registry and a `files` index;
- the pending-card TTL.

Relative paths resolve against the TOML file.

**Without a key**, the example config fails at startup (`allow_offline = false`). To try the plumbing offline, ask
for the `LexicalSimulator` explicitly:

```bash
JEVTOOLS_BACKEND=simulator jevtools serve --config examples/proxy/jevtools.toml
```

The simulator is a lexical test double, not a model: its answers are never evidence about Jev's accuracy. So that
it cannot send an email or move money by itself, the proxy never executes a non-read call on a test double. Such a
call comes back as a confirm card (rule `P9.<tier>.test_double`), and only the user's click runs it: choosing an
option, or a short reply such as "yes" or "send" that names one. Free text the test double reads as a confirmation,
or as a change, brings back a card and runs nothing. Reads still execute. Every answer's `x_jev` carries `backend` and `test_double`, and `/healthz` reports both plus `dev`, so a
client can tell what answered. `--dev` (or `dev = true` in the TOML) lets a test double execute non-read calls; use
it for development only.

Check the proxy is up:

```bash
curl -s http://127.0.0.1:8787/healthz     # {"status":"ok","backend":"openrouter_decisions",...}
curl -s http://127.0.0.1:8787/v1/models   # lists "jevtools"
```

## 2. Python: the OpenAI SDK

[`client.py`](client.py) does not import jevtools; it is what any app would write:

```bash
pip install openai
python examples/proxy/client.py --base-url http://127.0.0.1:8787/v1
```

```python
from openai import OpenAI

# the proxy holds the Jev key; TOOLS are plain OpenAI function tools
client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused")
response = client.chat.completions.create(
    model="jevtools",
    messages=[{"role": "user", "content": "Email Anna that I'll be 10 minutes late"}],
    tools=TOOLS,
    extra_body={"jevtools": {"context": {"now": "2026-09-24T14:05:00+02:00"}}},
)
message = response.choices[0].message
message.tool_calls  # set when the call can run now
message.content  # otherwise: the card or menu text
message.model_dump()["x_jev"]  # outcome, options, pending_id, confidence, idempotency_key, backend, test_double
```

- **Cards and menus.** Show `content` and the `x_jev.options` to the user. Echo the assistant message back
  unchanged and append the user's answer as a normal user message. The answer can be an option number, an option
  text, or `ok`, `yes` or `cancel`. The proxy keeps the pending card server-side for 15 minutes. It finds the card
  again by hashing the conversation prefix, so the client needs no extra state. A click costs no Jev call. Free
  text costs one Jev round.
- **Tool results.** Append a normal `{"role": "tool", "tool_call_id": ..., "content": ...}` message. The proxy
  treats it as an observation, so the next completion can take the next step or stop with `x_jev.outcome = "done"`.
- **Per-request context.** Use `extra_body={"jevtools": {...}}` for per-request settings:
  - `context` overrides `now`, `tz`, `locale` or `user`, and may narrow `shareable` (never widen it: `null` keeps
    the configured list, and fields outside it stay withheld). These are the fields the default
    `request_overrides` in `jevtools.toml` allows; `include_system` and `observations` need the operator to list
    them. Such a field left out of `request_overrides` is a 400 that names it (`jevtools_context_not_allowed`). An
    unknown field (a typo such as `timezone`), a `tz` that is no time zone, a `now` that does not convert to it, and
    `trusted_tools` or `sources` inside `context` are a 400 `jevtools_bad_context`: trust and registries are the
    operator's configuration;
  - a tool in the request may bind a `[context].user` field through `x-jev.default_from: "user.<field>"` only if
    Jev sees that field (it is shareable and not a secret) or the operator lists it in `request_user_fields`;
    otherwise the request is a 400 `jevtools_bad_tool` naming the field, because the call (and with it the value)
    comes back to the client. A listed field is bound into the call but never shown to Jev. A request that sends
    its own `user` reads only that;
  - `sources` sends rows for this request only, for example `{"contacts": [...]}`;
  - `conversation_id` and `pending_id` identify the conversation and a pending card.
- **Fallback LLM.** With `[fallback_llm]` configured, a request jevtools cannot serve (Jev down, a tool that does not
  compile, a request the policy would escalate with no escalator) goes to that LLM instead, and the answer carries
  `x_jev.outcome = "fallback"`. The LLM writes its own arguments and Jev never sees its calls, so the proxy limits
  what it forwards:
  - only read-tier tools are sent to it (`tools = "read"`, the default). A tool that does not compile has no known
    tier and is not sent, and a returned call to any tool that was not sent is dropped and listed in
    `x_jev.dropped_calls`. `tools = "all"` sends every tool and relays the LLM's calls to write and critical tools
    unchecked, on your key; it is an explicit opt-in;
  - the model is always the configured one (`model` is required; the request's `model` is ignored). Of the request's
    parameters only `temperature`, `top_p`, `stop`, `seed`, `presence_penalty`, `frequency_penalty`,
    `tool_choice` (auto, none, required, or a tool that was sent), `parallel_tool_calls` and
    `max_tokens`/`max_completion_tokens` are forwarded (a number that is not finite is dropped). Exactly one token
    limit is sent: the smallest of the request's and the cap `max_tokens` (default 1024), named `max_tokens_param`
    (`"max_tokens"` by default; set `"max_completion_tokens"` for OpenAI's reasoning models, which reject
    `max_tokens`). Everything else (`n`, `logprobs`, `user`, `logit_bias`, `response_format`, provider routing…)
    is dropped;
  - tools with a name outside `^[a-zA-Z0-9_-]{1,64}$` or a schema that is not an object are never sent;
  - an upstream error, or an answer that is not a strict-JSON chat completion, is a 502 `fallback_upstream_error`
    naming only the upstream status (its body is never relayed); a timeout is a 504 `fallback_timeout`. The answer
    is rebuilt from the completion's known fields only.

## 3. R: ellmer (spec §7.3)

ellmer can use the proxy as it is, with its existing tool registration:

```r
chat <- ellmer::chat_openai(base_url = "http://127.0.0.1:8787/v1", model = "jevtools")
chat$register_tool(send_email_tool)     # ellmer::tool(...) as today
chat$chat("Email Anna that I'll be 10 minutes late")
```

ellmer types map to jevtools slot kinds as follows:

| ellmer type | jevtools kind |
|---|---|
| `type_enum` | enum |
| `type_boolean` | flag |
| `type_integer`, `type_number` | quantity |
| `type_string` | inferred from name and format |
| `type_array` | list |
| `type_object` | record |

A native R package using the same protocol is planned (spec §7.3).

## 4. Other clients

Any OpenAI-compatible SDK works the same way: point its base URL at `http://127.0.0.1:8787/v1` and use the model
`jevtools`. With `stream: true`, the proxy sends two server-sent events: one with the whole message, then one with
the finish reason. Errors follow the OpenAI error format. A tool call is never produced on an error path.
