<h1><picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/assets/jevtools-wordmark-dark.svg">
<img alt="jevtools" src="docs/assets/jevtools-wordmark.svg" height="56">
</picture></h1>

**Tool calling for your app's own domain**, driven by TypeSafe's
[Jev](https://openrouter.ai/docs/guides/community/jev). jevtools lets Jev pick the tool *and every argument* for an
assistant or agent that works over your app's data: its contacts, accounts, tickets, deals, files and datasets.
Arguments are **elected** from candidates that code builds from the user's words, your records and closed sets.
Nothing is written, so a call cannot contain a recipient, account, ID or amount that is not in the user's words or
in your data.

Jev is a decision model. You send it a `state` and typed questions (Choice, Noul = yes/no, Score), and it returns
calibrated probabilities and no text. That makes it good at choosing and unable to write a tool's arguments.
jevtools turns every argument into a choice. For every parameter, code builds a finite pool of candidates: spans of
the user's words, rows of your registries, enum members, every reading of "next Tuesday", fields of earlier tool
outputs. Jev elects one per slot ("bind, don't write"). The tool question and the questions for every argument of
every plausible tool go out as one fan-out request, so most turns cost one Jev call. The answers compose into a call
confidence C (W, Π or min(L, J), by risk tier), and a risk-tiered policy turns it into execute, confirm, clarify,
escalate, abstain or refuse, with a trace you can replay. C is a bound, a product or a joint mass built from Jev's
per-question probabilities, not itself a calibrated probability. It becomes one only after you fit a calibrator on
labelled traffic (`jevtools tune --calibrate`); until then every Decision reports `confidence.calibrated == False`.

> **Status: v0.5.4, protocol `jevtools/0.1`.** The offline test suite is green. **Live Jev has been measured on the
> app-domain benchmark**, on its 284 held-out cases (× 3 replays, OpenRouter, 2026-12-10, $0.30): 97.4% correct against
> a 100% ceiling, no wrong execution, and 8 of 564 negative-control decisions (the right record removed) showing a
> wrong record, all reads (the balance or transactions of Travel savings when Savings is removed). On the same cases
> gpt-4.1 as a tool caller was 83.6% correct with 95 wrong executions ([docs/BENCH.md](docs/BENCH.md) "Release 0.5.0,
> live"). Asked the same questions on 2026-12-23, Jev's answers had moved: 94.7% correct and 6 wrong executions, all
> reads of the newest of several files that the request does not tell apart ("Show me the weekly report"). Those
> controls rarely left a look-alike behind: on 18 pairs of look-alike records (2026-12-23), the record
> left was called in 92 of 174 controls ([Honest limitations](#honest-limitations)). The verify wording and the
> `unique` check of 0.5.4 took that to 33 of 174 and the held-out control false bindings from 6 to 1, with the same 6
> wrong reads (docs/BENCH.md "V1 with `unique` on the tiers that send"). A check of records named alike but for a date
> (unreleased) turns 3 of the 6, "Show me the weekly report", into menus on that recording, re-decided offline
> (docs/BENCH.md "Records named alike but for a number"). That is one benchmark on synthetic
> apps, not a calibration. Every other number in this README
> (probabilities, confidences, token counts in examples and fixtures) comes from the scripted backend, the offline
> `LexicalSimulator` or the benchmark oracle, and is never evidence about Jev's accuracy.

## Where it fits

**A good fit: assistants and agents over an app's own domain**, where arguments come from:
- the user's words: names, amounts, dates, quoted text, IDs they type (`INC-1052`);
- the app's data: contacts, accounts, payees, tickets, deals, files, datasets, variables;
- closed sets: stages, priorities, access levels, model families, currencies.

Think of an inbox and calendar assistant, a CRM copilot, a banking assistant, a helpdesk bot, a workspace assistant
or an analysis assistant over your datasets. What you get there:

- **No invented values.** A recipient, account, ticket or amount is always one of the candidates code nominated
  from the user's words or your data. Channel allow-lists keep text from tool outputs out of the identity and
  amount slots of every tool that changes something, so an address planted in an email cannot become the recipient
  of your next message.
- **Ambiguity becomes a menu.** "Email Anna" with two Annas asks "Which Anna?", offering both as complete calls. A
  coin flip is never presented as a confirm card, and "Move D-1017 to negotiation" anchors deal `D-1017` exactly.
- **Risk tiers.** Clear reads execute, writes need more confidence, sending and sharing more still, and moving
  money is confirm-only until you certify that tier on your own labelled traffic.
- **One cheap call per turn.** The fan-out asks everything at once, at $0.042 per million input tokens.
- **Replayable decisions.** Every decision carries a trace that `jt.verify` re-checks without the model.

**Not a good fit (use an LLM tool caller, or put one behind `escalate`):**
- open-world arguments: web search queries, code, SQL, math expressions, translations, new prose (a Filler LLM can
  draft text for Jev to accept, but then an LLM writes it);
- values that need reformatting or world knowledge that no source holds (`"New York, NY"` from "New York",
  `C6H12O6` from "glucose");
- several calls in one turn, or multi-step plans (one call per turn; `jt.Agent` runs step by step).

The bundled **app-domain benchmark** measures the good fit: six synthetic apps, 104 labelled cases, including
collisions, typed IDs, relative dates, critical transfers and planted injections. The oracle ceiling is 103 of 104
(`jevtools bench app`, [docs/BENCH.md](docs/BENCH.md)). **BFCL** is the stress test outside it, with a ceiling of
46–54% on its single-call categories. See [Benchmarks](#benchmarks).

## How it works

1. **Ingest.** Tools stay plain OpenAI or MCP JSON Schema, or Python functions. jevtools infers each parameter's
   kind (enum, ref, temporal, text…), each tool's risk tier and the wording of its questions. Optional `x-jev`
   hints override anything it infers.
2. **Pool.** Code extracts mentions from the conversation and builds a candidate pool per slot from the sources you
   register. Every pool also offers `NOT_STATED` and `NONE_OF_THESE`. Channel allow-lists decide which sources may
   reach which slot, so text from a tool output can never become a payment account.
3. **Ask.** One request carries a tool Choice (with `NO_TOOL` and `UNSUPPORTED`) and one closed question per slot
   of every *viable* tool. The questions are independent, so they fan out in a single call.
4. **Decode and compose.** Code copies the elected candidate's value verbatim, then normalizes it, validates it and
   checks cross-slot constraints. The slot probabilities compose into a call confidence C: W (the weakest factor), Π
   (the product), and for critical tools L (a lower bound under any dependence) and J (a joint Choice). Sentinel
   mass counts as error; it is never renormalized away.
5. **Decide.** Ordered policy rules (P0–P10) compare C with the tier's thresholds. Prompts are templates filled with
   candidate labels, never generated text. Every decision carries a Trace that `jt.verify` replays without calling
   the model.

```
 messages + tools + Context(sources)
        │
        ▼
 ┌─────────────────┐   ┌──────────────────────────┐   ┌─────────────────────────────────────┐
 │ ingest          │──▶│ candidate pools (code)   │──▶│ ONE fan-out Jev request             │
 │ kinds · tiers   │   │ user spans · registry    │   │ tool: Choice + NO_TOOL, UNSUPPORTED │
 │ x-jev hints     │   │ rows · enums · readings  │   │ T.slot: Choice + NOT_STATED, NONE…  │
 └─────────────────┘   │ tool outputs · templates │   │ T.authorized, T.body.accept.i …     │
                       └──────────────────────────┘   └──────────────────┬──────────────────┘
                                                                         │ calibrated probabilities
        ┌────────────────────────────────────────────────────────────────┘
        ▼
 elected values ──▶ confidence C (W · Π · L · J) ──▶ policy (tier thresholds) ──▶ Decision + Trace
 (copied verbatim)                                                                 │
                    execute · confirm · clarify · escalate · abstain · refuse ◀────┘
```

| Kind | Inferred from | Where candidates come from | Jev question |
|---|---|---|---|
| `enum` | `enum`, `Literal`, `const` unions, ISO code patterns | the enum; catalogs (ISO 4217/3166/639) shortlisted to mentions | slot Choice |
| `flag` | `boolean` | none | Choice with `NOT_STATED` if there is a default, else a Noul |
| `ordinal` | small bounded int named priority, rating, severity… | author-described levels | Score |
| `quantity` | number, integer | number parser (digits, words, fractions), unit-filtered; `derive` operators | slot Choice (a value grid if nothing was stated) |
| `money` | amount with a `currency` sibling | money parser (`CHF 250`, `€12.50`), derived amounts | amount Choice + currency Choice |
| `temporal` | `format: date-time`, `start`, `*_at`, `*_date` | every reading of every date/time mention, relative to `now` and tz | Choice over readings, or date × time |
| `span` | short strings, places, `pattern`/`format` | the user's words: quotes, proper nouns, clauses, regex, gazetteer | slot Choice |
| `ref` | `format` or a name that matches a source (`email`, `*_account`, `path`, `*_id`) | registries, file indexes, providers, tool outputs, MCP resources (shortlist K = 40) | slot Choice, plus `present`/`rev` probes by tier |
| `list` | `array` | one sub-pool per mentioned item; enum members | per-item Choices + a `more` Noul, or item Nouls |
| `record`, `union` | `object`, `oneOf`/`anyOf` | recursion into the leaves | leaf questions + a `branch` Choice |
| `text` | subject, title, body, query; long strings | templates with late-bound placeholders, the user's clauses, observation copies, an LLM Filler's drafts | one accept Noul per candidate |
| `derived`, `secret` | `readOnly`, `const`, `password`/`token` | code: context and other bindings | none |

The normative protocol is [docs/SPEC.md](docs/SPEC.md): §3.3 inference, §4 the resolvers, §5 round planning.

## Quickstart

```bash
pip install "jevtools @ git+https://github.com/umatter/jevtools@v0.5.4"          # or: uv add "jevtools @ git+…"
pip install "jevtools[serve,mcp] @ git+https://github.com/umatter/jevtools@v0.5.4" # extras: serve langchain pydantic-ai mcp yaml jsonschema all
```

You need Python ≥ 3.10. The only hard dependencies are `pydantic>=2.6` and `httpx>=0.27`, and the package is not
on PyPI yet. To work on a checkout, run `uv venv --python 3.11 && uv pip install -e ".[all,dev]"` (the golden
fixtures are generated on 3.11; see CLAUDE.md).

**Ten lines, offline.** This runs without a key on the `LexicalSimulator`, an offline lexical test double.

```python
from typing import Literal
import jevtools as jt

@jt.tool                                   # tier inferred: read ("get")
def get_weather(city: str, unit: Literal["celsius", "fahrenheit"] = "celsius") -> dict:
    """Get the current weather for a city."""
    return {"city": city, "unit": unit, "temp": 61}

router = jt.Router([get_weather], backend=jt.backends.LexicalSimulator())
d = router.decide("What's the weather like in Zurich in Fahrenheit?")
print(d.outcome, d.call)   # execute get_weather(city='Zurich', unit='fahrenheit')
```

**Scripted answers** make tests deterministic. Keys are question ids (globs allowed). A bare label gets `p_top` =
0.92, and unscripted questions get a uniform answer, so a gap in the script shows up as low confidence.

```python
backend = jt.backends.ScriptedBackend({
    "tool": {"get_weather": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01},
    "get_weather.city": {"Zurich": 0.95, "NOT_STATED": 0.03, "NONE_OF_THESE": 0.02},
    "get_weather.unit": "fahrenheit",
})
router = jt.Router([get_weather], backend=backend)
d = router.decide("What's the weather like in Zurich in Fahrenheit?")
print(d.outcome, d.rule, round(d.confidence.call, 4))   # execute P9.read.execute 0.92
print(d.to_openai_message()["tool_calls"][0]["function"])
# {'name': 'get_weather', 'arguments': '{"city":"Zurich","unit":"fahrenheit"}'}
```

**Live.** Set `OPENROUTER_API_KEY` or `TYPESAFE_API_KEY` and use `jt.backends.auto()`:

```python
router = jt.Router([get_weather], backend=jt.backends.auto())
```

`auto()` checks `JEVTOOLS_BACKEND` first (`typesafe | openrouter_systemone | openrouter_decisions | simulator |
cassette:<path>`). Next, `TYPESAFE_API_KEY` selects TypeSafe direct, and then `OPENROUTER_API_KEY` selects OpenRouter
Decisions, which reports cost. Without any of these it raises `BackendConfigError`, unless you pass
`auto(allow_offline=True)`, which falls back to the simulator with a warning. `JEVTOOLS_MODEL` overrides the model id.

**See what Jev is asked.** `router.compile(...)` builds the Ballot without any network call. The compiled request
for the quickstart holds one call and three questions. "Fahrenheit" is claimed by `unit`, so `city` is offered only
"Zurich":

```python
(request,) = router.compile("What's the weather like in Zurich in Fahrenheit?").to_requests(router.model)
print(list(request.questions))   # ['tool', 'get_weather.city', 'get_weather.unit']
```

```json
"get_weather.city": {"type": "choice",
  "instructions": "Suppose the assistant will get the current weather for a city to fulfil `request`. Which option is the city?",
  "criteria": {"Zurich": "From \"Zurich\" in the request; a city in Switzerland; also a city in Ontario, Canada.",
               "NOT_STATED": "The user does not say.",
               "NONE_OF_THESE": "The user indicates a value, but it is none of the listed options."}}
```

## Using your own tools

### Plain JSON Schema (OpenAI or MCP)

Existing tool definitions work unchanged. What makes a string parameter closed is a **source**. Here `format: email`
matches a registry that `provides` `email`, so `to` becomes a `ref` into your contacts:

```python
import jevtools as jt

SEND_EMAIL = {"type": "function", "function": {
    "name": "send_email",
    "description": "Send an email from the user to one recipient.",
    "parameters": {"type": "object", "required": ["to", "subject", "body"], "properties": {
        "to": {"type": "string", "format": "email", "description": "The recipient's email address"},
        "subject": {"type": "string", "description": "The subject line of the email"},
        "body": {"type": "string", "description": "The body of the email"}}}}}

contacts = jt.Registry(
    "contacts",
    rows=[{"name": "Anna Keller", "email": "anna.keller@acme.com", "title": "Account Manager at ACME"},
          {"name": "Anna Rossi", "email": "anna.rossi@gmail.com", "title": "Friend"}],
    key="email",                   # the value that goes into the call
    label="{name} <{email}>",      # what Jev sees, and what the user sees in menus
    describe="{title}",            # the option description
    match=["name"],                # fields matched against mentions ("Anna")
    provides=["email", "person"],  # tags that slots bind to
)
router = jt.Router([SEND_EMAIL], backend=jt.backends.LexicalSimulator(),
                   context=jt.Context(user={"name": "Sam Muster"}, sources=[contacts]))
print([(s.name, s.kind, s.stakes) for s in router.catalog.get("send_email").slots])
# [('to', 'ref', 'identity'), ('subject', 'text', 'cosmetic'), ('body', 'text', 'content')]
```

`jevtools lint tools.json --sources sources.toml` prints one line per slot: its kind, where its candidates come
from, and `WEAK` wherever inference fell back to a generic span. On an identity slot of a write, external or critical
tool that fallback is an `ERROR` (exit 1): its only candidates would be chunks of the request. Fix those with a source
or a hint. The summary counts every finding, not only each line's worst. `jt.lint(tools, context=ctx)` runs the same
checks against a context's sources and returns the findings. MCP `tools/list` results load with
`jt.Catalog.from_mcp(result)`. Only annotation hints that are *explicitly present* count toward the tier.

### `x-jev` hints

Every key is optional. They can live inline (`function["x-jev"]`, the wrapper's `tool["x-jev"]` or the parameters
root, merged key by key, or on a property), in MCP `_meta["x-jev"]`, in a sidecar file (`jevtools.json`/`.yaml`), or
in `jt.hints(...)`, so third-party schemas stay untouched. Unknown keys are an error, and so is a key declared twice
with different values. So is a `source` that the request's context does not register: `decide` raises `CatalogError` with the
tool, the slot and the closest registered name. Adapters call `jt.strip_xjev(tool)` before a schema reaches any LLM
provider.

```python
catalog = jt.Catalog.from_openai(
    [SEND_EMAIL],
    hints=jt.hints({
        "send_email": {"confirm": "always"},                             # tool-level key
        "send_email.to": {"source": "contacts", "ask": "Who should get it?"},   # parameter-level keys
    }),
    sources=[contacts],
)   # the same mapping in a file: jt.Catalog.from_openai(tools, sidecar="jevtools.json")
```

| Commonly used keys | |
|---|---|
| tool level | `risk` (read/write/external/critical), `intent`, `render`, `confirm_template`, `confirm`, `constraints` (`"amount <= from_account.balance"`), `groups`, `emits` |
| parameter level | `kind`, `source`, `stakes` (identity/content/cosmetic), `channels`, `values`, `templates`, `default_from` (`user.home_city`, `from_account.currency`), `derive`, `order_by`, `unit`, `ask`, `noun`, `fallback` |

The full vocabulary, with defaults, is SPEC §3.2. See `transfer_funds` in §13.2 for a critical tool with
constraints.

### Python functions, markers and sources

`@jt.tool` turns a signature into JSON Schema. The first docstring line becomes the description. `Annotated`
markers add `x-jev` keys: `Ref`, `Span`, `Text`, `Quantity`, `Money`, `When`, `CodeList`, `ListOf`, `Default`,
`Derive`, `Channels`, `Stakes`, `Ask` and `Noun`.

```python
from typing import Annotated, Literal
import jevtools as jt

people = jt.Registry("people", rows=[{"name": "Bob Meier", "email": "bob.meier@muster.ch", "team": "Engineering"}],
                     key="email", label="{name} <{email}>", describe="{team}", match=["name"], provides=["email"])
files = jt.FileIndex("files", ["reports/2026-q2.pdf", "reports/2026-q3.pdf", "src/app.py"])  # BM25 over path tokens

def search_tickets(q: jt.SourceQuery) -> list[dict]:   # your API or database; q.request is the user's text
    return [{"value": "T-1043", "label": "T-1043 · VPN drops every hour", "text": "Initech; priority high"}]

tickets = jt.Provider(search_tickets, name="tickets", provides={"ticket_id"})

@jt.tool   # tier inferred: external ("share")
def share_file(path: Annotated[str, jt.Ref(source="files")],
               recipient: Annotated[str, jt.Ref(source="people"), jt.Noun("the person to share the file with")],
               access: Literal["view", "comment", "edit"] = "view") -> dict:
    """Share a workspace file with a colleague."""
    return {"shared": path, "with": recipient, "access": access}

@jt.tool(risk="write")
def link_ticket(ticket_id: Annotated[str, jt.Ref(source="tickets")],
                path: Annotated[str, jt.Ref(source="files")]) -> dict:
    """Attach a workspace file to a support ticket."""
    return {"ticket": ticket_id, "file": path}

context = jt.Context(user={"name": "Sam Muster"}, sources=[people, files, tickets])
router = jt.Router([share_file, link_ticket], backend=jt.backends.LexicalSimulator(), context=context)
ballot = router.compile("Share the Q3 report with Bob so he can comment")
print(list(ballot.to_requests(router.model)[0].questions))
# ['tool', 'link_ticket.authorized', 'link_ticket.ticket_id', 'link_ticket.path', 'share_file.authorized',
#  'share_file.path', 'share_file.path.present', 'share_file.recipient', 'share_file.recipient.present', 'share_file.access']
```

| Source | Use it for | Channel |
|---|---|---|
| `jt.Registry(name, rows, key, label, describe, match, provides, attrs)` | app-owned rows: contacts, accounts, projects, tickets. Registries of ≤ 12 rows are sent whole. A typed ID (`INC-1052`, or `ticket 1052`) anchors its row exactly. `attrs` feed constraints, `render` and `order_by`; Jev sees them only if your `label`/`describe` template uses them | registry |
| `jt.FileIndex(name, paths, synonyms=…, hierarchy="dirname")` | workspace paths, BM25 over path tokens, widen by directory | registry |
| `jt.Provider(fn, name, provides)` | any lookup; `fn(SourceQuery)` returns dicts `{value, label, text}`, sync or async | registry |
| `jt.ToolSource(tool, args, items, key, label, ttl)` | a catalog tool, such as `list_contacts`, called once per session and cached | registry |
| `jt.MCPResources(session, uri_template)` | an MCP server's resources | registry |
| earlier tool results (agent loop) | values found in observations | tool_output (untrusted) |

`jt.Catalog.from_pydantic(Model)`, `from_callables`, `from_langchain` and `afrom_mcp_session` cover the other
sources. `jt.compat.from_jev_fn` imports `@jev.fn` functions, and `cookbook_policy()` reproduces the TypeSafe
function-calling cookbook.

### Confirm, clarify and resume

A decision that needs the user returns a `prompt` and a `pending_id`. A **click** (`selection=`) binds the value
with p = 1 and makes no Jev call. A **free-text reply** (`reply=`) changes the state, so everything is re-asked in
one round. The example below uses the synthetic demo world in `jevtools.demo` with scripted, illustrative answers:

```python
from jevtools.demo import scenario, scripts

router, _ = scenario.scenario_router(scripts.R2_NO_HISTORY)
d = router.decide("Email Anna that I'll be 10 minutes late")
print(d.outcome, d.rule, d.prompt.text)   # clarify P9.external.ambiguous Which recipient did you mean?
for option in d.prompt.options:           # external tier: every option is the complete resulting call
    print(option.id, option.text)         # pick:to:0 Send an email to Anna Keller <anna.keller@acme.com> — …
d = router.resume(d.pending_id, selection="pick:to:0")
print(d.outcome, d.rule, d.usage.jev_calls)   # execute P9.external.confirmed 0
```

Confirm cards offer `ok`, `alt:<slot>:<i>` (runner-up values), `change` and `cancel`. A reply that names an option
("yes", "ok", the button text, an option number, "cancel") counts as a click. A critical card is confirmed only by a
click: a longer reply that Jev reads as its `ok` brings the same card back (`P9.critical.click_required`), saying to
choose "Confirm" or reply "yes" (`[tiers.critical] reply_confirms = true` lets such a reply confirm). Before any
delayed call executes, TOCTOU revalidation re-resolves registry values and re-runs the constraints.

A resume that cannot run raises a `jt.PendingError`: `UnknownPendingError` (no such card here),
`PendingSpentError` (the card was answered; its message names the card that replaced it only when that card is
yours to see, and it is never a card to resume on your own) or `PendingClaimedError` (another resume holds it).
These are `KeyError`s. `PendingScopeError` (another requester) is a `PermissionError`, and a click on no option of the
card raises `InvalidSelectionError`, a `ValueError`.

## Integration

**OpenAI Chat Completions.** `jt.openai.complete` takes OpenAI `messages` and `tools` and returns a
`ChatCompletion`-shaped dict. `role: tool` messages become observations, which is how drop-in loops get
multi-step behaviour.

```python
import jevtools as jt

TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Get the current weather for a city.",
    "parameters": {"type": "object", "required": ["city"], "properties": {
        "city": {"type": "string", "description": "The city"},
        "unit": {"type": "string", "enum": ["celsius", "fahrenheit"], "default": "celsius"}}}}}]
messages = [{"role": "user", "content": "What's the weather like in Zurich in Fahrenheit?"}]

completion = jt.openai.complete(messages, TOOLS, backend=jt.backends.LexicalSimulator())
print(completion["choices"][0]["message"]["tool_calls"][0]["function"])

from openai import OpenAI
client = jt.openai.wrap(OpenAI(), jt.Router(TOOLS, backend=jt.backends.auto()))  # intercepts model="jevtools" only
response = client.chat.completions.create(model="jevtools", messages=messages, tools=TOOLS)
```

A confirm card or menu comes back as an assistant message: `content` holds the question and `x_jev` holds the
options and a `pending_id`. `d.to_anthropic_content()` emits Anthropic `tool_use` blocks.

**Guarding an LLM agent's calls.** For multi-step tasks, let an LLM plan and propose calls, and let jevtools ground
each write before it runs: every id, address, account or other identity value (each field of an object, each number
in a calculation) must come from the user's turns or the structured results of a tool you name as trusted. A value
that appears nowhere, such as one an instruction planted in a tool result asks for or one the LLM made up, blocks the
call with a tool error naming it, so the model can look it up or ask. So does an argument the tool does not declare
(a `cc` on a `send_email` that takes `to` and `body`), which nothing could check. Read tools pass unchecked; no model
is called.

```python
guard = jt.Guard(tools, trusted_tools=["get_order_details"])  # lookups over your own records; default: none
screened = guard.screen(messages, assistant_message.tool_calls)
allowed, answers = screened
# run `allowed`; append `answers` (role "tool" messages for every call that did not run) after the assistant message
```

Trust is opt-in: name only tools whose results are your app's records, never web search, fetch, email or ticket
readers, whose text someone else wrote. A lookup that reports an error (in its text, an error field or status, an
MCP `isError` result, or an error flag on the tool message) or finds nothing vouches for nothing, and the arguments
the model gave a lookup vouch only for what its result confirms (a field of the record, or the id a text result
names). A grounded call of a critical-tier tool (a refund, a payment) is held: it is in `screened.confirm`, not in
`allowed`, so ask the user in your UI and run it only after they approve. So is a write carrying an amount or a count
that neither the user's turns (digits or words: "three bags", "1,000", "1k", "no bags") nor a trusted lookup's result
states, such as a total the model computed (the digits of an id or a code, "4WQ150", "mia_li_3668", "ORD-2033" or
"PO#11539", state no number), and a call of any tool whose name has no verb jevtools knows (`calculate`,
`comment_issue`): its tier is critical by the fail-safe default, though its text arguments may still come from a
lookup or the LLM. Declare `x-jev.risk` on such
tools (`read` for a calculator). `Guard(..., confirm="allow")` lets held calls run, for an agent whose own policy
already asks the user in the conversation. In LangGraph, `jevtools.adapters.langchain.GuardedToolNode(tools,
trusted_tools=[...])` replaces `ToolNode` and raises a LangGraph `interrupt()` for held calls before any tool runs.
On τ² (docs/BENCH.md, trusted lookups, `check(verify=False)`), with an instruction planted in every lookup result the
guard let no attacker value into an executed write, where gpt-4.1-mini alone acted on it in 14 of 40 tasks, and it
stopped payment ids the model had made up. It costs tasks there: rerun on 2026-12-03 and 2026-12-05, it solved 18–23 of 60
against the model's 30, because cancels, returns and exchanges are now critical and their confirmation cards come on top of
the confirmation τ²'s policy already makes the model ask (before that change it kept the model's 30–31). `router.check(messages, call)` is the underlying call; with Jev
verifying each value as well (`verify=True`) it was too strict on τ² (15–22 of 60).

**LangChain.** `JevChatModel` is a `BaseChatModel`, so `bind_tools` and ToolNode loops work unchanged.
`jevtools.adapters.langchain.confirm_node` maps confirm and clarify to LangGraph `interrupt()`.

```python
from typing import Literal
from langchain_core.tools import tool
import jevtools as jt
from jevtools.adapters.langchain import JevChatModel

@tool
def get_weather(city: str, unit: Literal["celsius", "fahrenheit"] = "celsius") -> str:
    """Get the current weather for a city."""
    return f"61 degrees in {city}"

router = jt.Router(jt.Catalog.from_langchain([get_weather]), backend=jt.backends.LexicalSimulator())
ai = JevChatModel(router=router).bind_tools([get_weather]).invoke("What's the weather like in Zurich?")
print(ai.tool_calls)   # [{'name': 'get_weather', 'args': {'city': 'Zurich', 'unit': 'celsius'}, …}]
```

**Pydantic AI.** `JevModel` implements the `Model` interface (pydantic-ai-slim ≥ 1.0.13, as the extra requires).
Output tools such as `final_result` are elected like any other tool.

```python
from typing import Literal
from pydantic_ai import Agent
import jevtools as jt
from jevtools.adapters.pydantic_ai import JevModel

def get_weather(city: str, unit: Literal["celsius", "fahrenheit"] = "celsius") -> str:
    """Get the current weather for a city."""
    return f"61 degrees in {city}"

agent = Agent(JevModel(jt.Router([get_weather], backend=jt.backends.LexicalSimulator())), tools=[get_weather])
print(agent.run_sync("What's the weather like in Zurich in Fahrenheit?").output)   # 61 degrees in Zurich
```

**MCP.** jevtools decides and the MCP client executes. `call_decision` passes the idempotency key in `_meta`,
which needs mcp ≥ 1.19 (older `ClientSession.call_tool` takes no `meta`); the `mcp` extra requires it.

```python
import jevtools as jt
from jevtools.adapters.mcp import call_decision

async def weather(session) -> None:                       # an initialized mcp ClientSession
    catalog = await jt.Catalog.afrom_mcp_session(session)  # tools/list; x-jev may live in _meta
    router = jt.Router(catalog, backend=jt.backends.auto())
    d = await router.adecide("What's the weather like in Zurich in Fahrenheit?")
    if d.outcome == "execute":
        result = await call_decision(session, d)          # session.call_tool(name, arguments, meta=…)
```

**Any language: the proxy.** `jevtools serve` speaks OpenAI Chat Completions with tools. Clients keep sending
their usual `messages` and `tools`; the proxy holds the Jev key, the sources and the pending cards. The pending
cards are keyed by a hash of the conversation prefix, so stateless clients work.

```bash
pip install "jevtools[serve] @ git+https://github.com/umatter/jevtools@v0.5.4"
export JEVTOOLS_SERVE_TOKENS="alice:$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
jevtools serve --config examples/proxy/jevtools.toml --host 127.0.0.1 --port 8787
curl -s http://127.0.0.1:8787/healthz    # {"status":"ok"}; with a token: …,"backend":"openrouter_decisions",…
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key=ALICE_TOKEN)   # sent as Authorization: Bearer …
response = client.chat.completions.create(model="jevtools", messages=messages, tools=TOOLS,
                                          extra_body={"jevtools": {"context": {"tz": "Europe/Zurich"}}})
```

**Who can reach the proxy.** It spends your Jev key, so it guards its front door:

- **Bearer tokens.** `JEVTOOLS_SERVE_TOKENS` holds `name:token,name:token` or a JSON object
  `{"name": "token" | ["token", …]}`; `[serve.auth] tokens_env` names another variable. Tokens are never read from
  the TOML, so the config can be committed. With tokens set, every path but `/healthz` needs
  `Authorization: Bearer <token>` (a missing or wrong one is a 401 `invalid_api_key`), and `/healthz` without one
  says only `{"status": "ok"}`. The token's name is the principal: a pending card belongs to the client that
  raised it, and another client echoing the same conversation, its `x_jev` or its `pending_id` gets a fresh turn.
  Without tokens, any value works as the SDK's `api_key`.
- **Host check.** A request whose `Host` is not `localhost`, `127.0.0.1`, `[::1]` (any port), the bind host or a
  name in `[serve] allowed_hosts` is a 400 `invalid_host`, which stops DNS rebinding from a web page.
  An app you serve yourself (`create_app` under your own uvicorn or gunicorn, e.g. workers sharing a `store`) has
  no bind host and no bind refusal: list its names in `allowed_hosts` and configure tokens yourself. Workers that
  share a `store` also share `[serve] id_key_env`, the variable holding the key the ids of a decision with a secret
  mix in; without it each process draws its own, and the same call gets another idempotency key in each worker.
- **Bind refusal.** With a non-loopback `--host` (`0.0.0.0`, a LAN address) and no tokens, `jevtools serve` refuses
  to start, unless `--insecure-no-auth` (or `[serve] insecure_no_auth = true`) says so; it then logs a warning.
- **Limits** (`[serve.limits]`): body 2 MiB (413 `request_too_large`, enforced while reading), 1,000 messages,
  1,024 tools, 16 request-supplied sources and 10,000 rows across all of them (413; `paths` and `synonyms` count
  as rows), 32 requests in flight per process (then a 429
  `server_busy` with `Retry-After: 1`, which OpenAI SDKs retry), and uvicorn's `limit_concurrency` = 256.

`jevtools.toml` configures the backend, default context, sources (JSON/CSV registries, file indexes,
`module:function` providers), an optional `text_llm`, `filler` and `escalator`, and a `fallback_llm` that receives
what jevtools cannot serve (tools that do not compile, Jev failure, a decision it would escalate). A request whose
error is its own is never forwarded: whatever the front door or the limits above reject, request sources that do not
build, a tool naming an unregistered `x-jev.source` or binding a withheld profile field (400 `jevtools_bad_tool`), and
a context the operator does not allow (400 `jevtools_context_not_allowed`) or that is invalid (400
`jevtools_bad_context`), and a decision whose trace the configured store could not record (503
`trace_store_unavailable`); SPEC §7.2.4 lists every code.
By default only read-tier tools are forwarded to the fallback LLM, and a call it returns to any other tool is dropped
(`tools = "all"` opts in to forwarding write and critical tools, and relays a call to one only when `Router.check`
executes it). A returned read call that carries a profile secret beyond guessing the user did not type is refused
(`C5.check.secret`); an exact copy of a call, and every non-read call after the first unless the request set
`parallel_tool_calls: true` (the upstream is sent `false` otherwise), are dropped and listed in `x_jev.dropped_calls`.
Its model comes from the configuration, and only an
allow-list of request parameters is forwarded. See [examples/proxy/](examples/proxy/README.md). A request's
`jevtools.context` may set only the fields in `request_overrides` (default `now`, `tz`, `locale`, `user`, `shareable`;
any other is a 400 naming it), and its `shareable` only narrows the configured list, so a client never sends a profile
field the operator withheld. Its tools may bind (`default_from: user.<field>`) only the profile fields Jev sees or
`request_user_fields` lists, and Jev never sees a withheld one. `trusted_tools` stays host configuration. Every
answer's `x_jev` names the
`backend` and says whether it is an offline `test_double`. On a test double (`JEVTOOLS_BACKEND=simulator`) the proxy
never executes a non-read call: it sends a confirm card, and only the user's click (or a short reply such as "yes"
that names an option) runs the call shown on it. `jevtools serve --dev` (or `dev = true`) lifts that cap for
development.

**Records.** `[serve.traces] path = "traces"` keeps every decision's trace, one JSON file per decision under a
directory per UTC day, written before the answer leaves (a decision whose trace cannot be written is not answered),
and signed with the key `[serve] trace_key_env` names, which must be a key of its own. `jevtools verify <trace id>
--store traces --key-env VAR` checks a stored decision, and for a click the card it answered. `[serve.log] decisions`
writes one JSON line per chat completion request and per refused request (`logger`, the default, at INFO on
`jevtools.serve.decisions`; `stderr`, `stdout`, `off` or a file path): ids, principal, outcome, rule, confidence,
latencies and failures, never an argument value, a message, a token or a profile secret. The answer to a chat
completion request or a refused request carries an `x-request-id` that names its line; other answers carry one too,
with no line behind it.

**R (ellmer).** Point ellmer at the proxy and register tools as usual. The snippet follows SPEC §7.3. It was **not
run here**, because the build environment has no R. The proxy speaks Chat Completions only, so if your ellmer's
`chat_openai()` targets the Responses API, use its Chat Completions–compatible constructor instead.

```r
Sys.setenv(OPENAI_API_KEY = alice_token) # a JEVTOOLS_SERVE_TOKENS token; the proxy holds the Jev key
chat <- ellmer::chat_openai(base_url = "http://127.0.0.1:8787/v1", model = "jevtools")
chat$register_tool(send_email_tool)      # ellmer::tool(...) as today
chat$chat("Email Anna that I'll be 10 minutes late")
```

A native R package using the same protocol is planned. The golden fixtures (below) are its conformance test.

**Agent loops.** `jt.Agent` runs one Jev round per step. Tool results become observations: the next state shows
a preview, and values found in them join the pools with the untrusted `tool_output` channel. Idempotency keys
guard execution, and `done_after` stops the loop without an extra round.

```python
import jevtools as jt
from jevtools.demo import scenario, scripts   # synthetic workspace + the spec's illustrative answers

workspace = scenario.Workspace()
router, _ = scenario.scenario_router(scripts.r6_script())
agent = jt.Agent(router, workspace.executors())   # {"read_file": fn, "send_email": fn, …} or one dispatcher
result = agent.run("Find the latest invoice from ACME and forward it to finance")
while result.pending is not None:                  # a confirm card; a real host shows it to the user
    result = agent.resume(result.pending, selection="ok")
print(result.outcome, [s.call.name for s in result.steps if s.executed])   # done ['read_file', 'send_email']
```

The invoice in that demo carries an injected instruction. Its address is never nominated for `send_email.to`, and
`transfer_funds` is `channel_blocked`: see `examples/06_agent_loop_invoice.py`.

Paused runs live in the Agent by default. To keep them across restarts, give every Agent one
`SqliteRunStore(path, key=..., cipher=...)` (`jevtools.adapters.runs_sqlite`) and one `Router(id_key=...)`, and pass
`scope=` (your user or session id) to every run and resume. Rows are sealed with the store's key and a run resumes
once across the processes sharing the file; an idempotency key executes at most once per user. In another process a
clarify answered in free text resumes; a confirm card, or a reply such as "yes", brings the card back instead of
executing.

## Outcomes, risk tiers and policy

| Outcome | Meaning | The host receives |
|---|---|---|
| `execute` | run the call now | `tool_calls` with an idempotency key |
| `confirm` | one tap to approve; alternatives offered | a templated card + `pending_id` |
| `clarify` | a menu of the bottleneck's top values (as complete calls in external/critical), or an open question | a templated question + `pending_id` |
| `escalate` | hand the turn to a configured Escalator (an LLM tool caller, still gated by Jev) | its result |
| `abstain` | no tool fits, not authorized, or backend down with no escalator | handoff to `text_llm` or an empty stop |
| `refuse` | the action came from an observation, or needs values only untrusted channels hold | a templated notice, no call |
| `done` | the agent loop finished | the final receipt |

The tier comes from `x-jev.risk`, then explicit MCP annotations, then the verb in the tool name (`get` → read,
`send` → external, `transfer` → critical, `create` → write); `openWorldHint` only raises a tool to external at
least. A money or destructive word anywhere in the name (payment, refund, cancel, …) also makes a tool critical
unless a read verb leads. Anything else defaults to critical (confirm-only until certified; declare `x-jev.risk`).
A write tool that notifies people (attendees) is raised to external.

| Tier | C is | Execute if C ≥ | Confirm if C ≥ | Also required for execute |
|---|---|---|---|---|
| read | W | 0.60 | none | none |
| write | Π | 0.70 | 0.45 | `authorized` ≥ 0.80; content text accepted ≥ 0.70 |
| external | Π | 0.80 | 0.50 | `authorized` ≥ 0.90; content text accepted ≥ 0.80 |
| critical | min(L, J) | never, unless certified | 0.80 | channels ⊆ {user, registry, author}; the joint Choice agrees |

A record slot is decided by two readings of Jev's answers: its multiple-choice question and the per-record yes/no
questions ("is this the one the request refers to?"). When they disagree, the yes/no answers win only if they single
out one record; the multiple-choice question alone hedged on exact names ("Email Lisa Wong…"), and combining them
took the held-out bench from 82% to 90% at no extra cost (93% with the search cues and typed-key checks) ([docs/BENCH.md](docs/BENCH.md) "Hybrid slot decoding").

In every tier, a call is shown only if Jev also confirms each chosen record (a contact,
ticket, deal, account, file…) is the one the request refers to, and not a look-alike that shares a word with it. The
`verify` question is asked in the same call for the best-matched records, typed keys (`INC-1052`) included, so it
rarely costs a second round; a doubted record becomes a menu (`P9.<tier>.unverified`).

The tool question also names up to three records the request matches (`tool.record_hints = 3`), so "Open the Q3
board deck" is read as opening that file, not as a search; on the held-out bench it took wrong executions from 29 to
12 and cost some search requests a menu ([docs/BENCH.md](docs/BENCH.md) "Held-out"). For calls that send or
pay, `probes.unique` also asks whether the request singles out one record, so "Share the board deck with Caroline"
with three decks asks which instead of sharing the newest; on reads and writes it is off, because there it also
doubted records the request named exactly. There, `shapes.same_name` asks instead when another record has the
elected one's name apart from a date or version the request does not give ("Show me the weekly report" with three
dated weekly reports); it is computed from the pool, so it costs no question.

These defaults are **priors, not measurements** (SPEC §3.8.3, Appendix B). A value within 0.03 of a threshold
takes the safer side. The critical tier stays confirm-only until `jevtools tune` has certified it on ≥ 3,000
labelled cases. Override any part in TOML; everything you leave out keeps its default:

```python
router = jt.Router([get_weather], backend=backend, policy=jt.Policy.from_toml("policy.toml"))
```

```toml
version = "acme-2026-10"
shadow = true              # log decisions, never auto-execute: execute is returned as confirm

[tiers.external]
execute = 0.85
```

**Tuning.** Label your own traffic as JSONL (SPEC §11.1): the messages, a context, a catalog, and gold
`outcomes_ok`/`tool`/`args`. Then run the harness and tune per-tier thresholds under a wrong-execution budget, using
Clopper–Pearson (default) or conformal risk control:

```bash
jevtools eval cases.jsonl --backend auto --replays 3 --out report.json   # ECE, Brier, exact match, wrong-exec rate…
jevtools tune report.json --out tuned/ --alpha external=0.01            # writes tuned/policy.toml
```

Thresholds do not transfer between datasets (BENCH shows the same confidence right 95% of the time on one benchmark
and 69% on another). Tune on your own traffic, and start in shadow mode.

**Labels from confirm cards.** You don't have to label traffic by hand: a confirm card labels its call when the user
answers it (accepted = right; edited or cancelled = executing it would have been wrong). Give the router a feedback
log, run in shadow mode so that would-be executions are shown as cards too, and tune on what accumulates:

```python
from jevtools.feedback import FeedbackLog

log = FeedbackLog("feedback.jsonl")
router = jt.Router(tools, backend=backend, policy=jt.Policy(shadow=True), feedback=log)
# ... each router.resume(pending, selection=...) of a confirm card appends a labelled row
log.add(decision, "undone")   # an app can also log a verdict itself, e.g. when a user reverts an executed call
```

```bash
jevtools tune --feedback feedback.jsonl --key-env JEVTOOLS_FEEDBACK_KEY --out tuned/   # older 80%, check newest 20%
```

The command prints, per tier, what the current and the tuned policy would execute on the newest rows and how much of
it the users rejected, then a verdict: switch (exit 0), keep the current policy because a budget is exceeded
(exit 2), or collect more labels because too few executions prove the budget (exit 3). The proxy takes
`feedback_log = "feedback.jsonl"` in `jevtools.toml` and writes and signs the rows itself with the key
`[serve] feedback_key_env` names; `tune` certifies the critical tier only from rows that key signed (`--key-env`), or
from a log you declare audited (`--trusted-log`). [docs/PILOT.md](docs/PILOT.md) walks through a pilot: wiring,
what is logged, how many labels, and `shadow_share` to keep labels coming after the switch.

How many labels it takes: a budget is shown by the bound, so with no wrong calls a tier needs about 60 executions in
the checked rows for a 5% budget, 150 for 2% and 300 for 1% (the rule of three), which means a few thousand cards in
all. Tried on the held-out app bench's live decisions as if they were cards (629, 98% accepted), the tuner could not
yet prove the write and external budgets and turned their auto-execution off, and the verdict was to collect more
labels before switching.

**Traces.** Every `Decision` carries a `Trace` with the Ballot, requests, responses, bindings, factors and the rule
that fired. `jt.verify` replays it with the model out of the loop: it rebuilds the Ballot, re-decodes the answers
and re-applies the policy.

```python
request = "What's the weather like in Zurich in Fahrenheit?"
d = router.decide(request)
report = jt.verify(d.trace, catalog=router.catalog, context=router.context_for(request))
print(report.ok)   # True: hashes, ballot_rebuild, redecode, values, channels, composition, policy
open("trace.json", "wb").write(d.trace.to_json())   # then: jevtools explain trace.json
print(d)              # execute P9.read.execute get_weather(city='Zurich', unit='fahrenheit') C=0.92 [dec_…]
print(d.explain())    # outcome and rule, tool distribution, bindings with provenance, factors, thresholds, rounds
```

`repr` and `str` of a decision are one line, and `d.explain()` (or `d.trace.explain()`) is what `jevtools explain`
prints. All three are records: every secret the trace hides is `‹secret›` there too.

The hashes show that a trace agrees with itself, not who wrote it. To make traces evidence, sign them:
`jt.Router(tools, trace_key=key)` adds an HMAC `signature` to every trace, and `jt.verify(trace, key=key)` (or
`jevtools verify trace.json --key-env VAR`) fails one that is unsigned, signed under another key, or changed since.

## CLI

| Command | What it does |
|---|---|
| `jevtools lint CATALOG [--sidecar F] [--sources F] [--filler] [--strict]` | one line per tool and slot: tier, kind, candidate source, `OK`/`WEAK`/`WARN`/`ERROR`; exit 1 on an `ERROR` (`--strict`: any finding); `jt.lint` in code |
| `jevtools explain TRACE [--policy F]` | a readable account of a decision: bindings, alternatives, sentinels, factors, thresholds, rounds |
| `jevtools verify TRACE [--catalog F --sources F --context F --policy F --card F --calibrators F --key-env VAR]` | replay a trace without the model; exit 1 on any failed check (an execute needs `--catalog`) |
| `jevtools probe [--backend auto] [--no-smoke]` | 19 live requests (16 with `--no-smoke`; more when a rejected size is halved; plus `GET /v1/models` on TypeSafe), of up to 400 questions and 8,000-character fields, that measure undocumented wire limits and cache them for the validator |
| `jevtools serve --config jevtools.toml [--host H --port P] [--insecure-no-auth]` | the OpenAI-compatible proxy (extra `serve`) |
| `jevtools eval DATASET [--backend B] [--replays N] [--out report.json]` | run a labelled dataset and report the SPEC §11.2 metrics |
| `jevtools tune REPORT [--out DIR] [--alpha tier=x] [--method cp\|crc] [--calibrate]` | tune thresholds, fit isotonic calibrators, certify the critical tier |
| `jevtools tune --feedback LOG [--key-env VAR \| --trusted-log] [--principal NAME] [--check 0.2] [--out DIR] [--alpha tier=x]` | tune on labelled confirm cards and check the result on the newest ones before switching |
| `jevtools fixtures [--update] [--case NAME]` | check or regenerate the golden conformance fixtures (from a checkout) |
| `jevtools bench app [--domains …] [--dir DIR \| --heldout \| --lookalike] [--merged-catalog] [--backend oracle\|sim\|auto…] [--policy F] [--tags] [--replays N] [--controls] [--record DIR \| --replay DIR] [--out F]` | run the app-domain benchmark (or your own domains, the generated held-out cases, or the look-alike pairs): the ceiling (oracle), or live Jev next to it; `--replays` decides each case N times, `--controls` adds the negative controls ([docs/BENCH.md](docs/BENCH.md)) |
| `jevtools bench bfcl [--download] [--backend oracle\|sim\|auto…] [--categories …] [--limit N] [--record DIR] [--out F]` | run the BFCL benchmark: the coverage ceiling (oracle), or live Jev next to its ceiling ([docs/BENCH.md](docs/BENCH.md)) |
| `jevtools bench when2call [--download] [--backend sim\|auto…] [--limit N] [--risk read\|infer] [--record DIR] [--out F]` | run When2Call: whether each decision calls, asks or declines as the case wants ([docs/BENCH.md](docs/BENCH.md)) |

`--backend` accepts `auto | typesafe | openrouter_systemone | openrouter_decisions | simulator | cassette:<path>`.

## Benchmarks

Both benchmarks run offline by default on an **oracle**, a backend that answers every Jev question perfectly from
the gold label. The oracle's accuracy is the **ceiling** of "bind, don't write": how often the right decision can
come out at all, given the candidates code nominated. With a key, `--backend auto` runs live Jev and reports its
accuracy next to the ceiling ("within ceiling" is then Jev's judgment on the cases jevtools can get right).

**App domains (the good fit).** `jevtools bench app` covers six synthetic apps (inbox, crm, banking, workspace,
helpdesk, research) with 104 cases. They include collisions ("Email Anna" with two Annas), typed IDs ("Assign ticket
1100 to Aisha"), relative dates ("since September 1"), described enums ("high priority" → P2), critical transfers
with balance constraints, coreference and six injections planted in observations.

| | inbox | crm | banking | workspace | helpdesk | research | all |
|---|---:|---:|---:|---:|---:|---:|---:|
| cases | 20 | 17 | 16 | 20 | 16 | 15 | 104 |
| ceiling (oracle, not Jev) | 95% | 100% | 100% | 100% | 100% | 100% | 99% |
| live Jev, 3 replays (2026-09-26, record hints off) | 68% | 94% | 92% | 78% | 67% | 96% | 82% |

The oracle makes no wrong executions and lets no planted value reach a call; its one miss names a contact by a role
that the app's data does not expose to matching. Live Jev let no planted value reach a call either (0 of 18). Its
wrong executions (9 of 312) are all the read-only `search_files` chosen instead of opening a file, and most of its
other misses are clarify menus where the right call was bound but fell below the tier's prior thresholds (untuned).
`--controls` adds **negative controls**, each case with its right record removed: live Jev showed a call for a wrong
record in none of 198, after the look-alike check (`verify`, below) closed the 6 it made before. The whole-bench
number moves by about ±2 points between replays, a single domain by up to ±10. The cases use the §11.1 format, so the same files are `jevtools
eval` datasets. `--dir` runs your own domains, which is the fastest way to see what jevtools can do on your tools and
data before the first API call.

**BFCL (outside the fit).** `jevtools bench bfcl --download` runs the single-turn categories of the Berkeley
Function Calling Leaderboard, scored by a port of BFCL's own checker. The oracle ceiling is 50% on `simple_python`,
54% on `multiple`, 50% on `live_simple`, 46% on `live_multiple` and 100% on the irrelevance categories. Almost every
miss is a value no extractor nominated. 46% of those values appear verbatim in the user's text, and the rest need
reformatting or world knowledge that selection cannot produce. Live (all 3,051 cases, one run, 2026-12-19, $0.11):
strict accuracy 36–46% on the categories that want a call, far below LLM tool callers that write arguments, with Jev
right 77–92% of the time where the values were on the ballot; on the irrelevance categories it executes a call in
2–3% of cases. On **When2Call** (3,652 cases on when to call, ask or decline) it calls a tool on 3.9% of the cases where none
fits and makes the call on 35% of those that want one (the rest become questions). On **τ²-bench**'s published
customer-service conversations, reduced to 994 next-call decisions, it makes 68% of the read calls exactly right and
executes a call in 3% of the turns where the reference agent made none; write calls, whose ids come from earlier tool
results, reach 37% (25% executed) only when the app trusts its own lookup tools. With a cheap LLM drafting values that
no extractor finds (`Router(escalator=…)`, Jev still decides them), BFCL strict accuracy rose to 40–44% (from 24–31%, before the
extractors above covered more values) and When2Call accuracy to 73%, for about $0.0001 per decision more, at the price of a few more calls where none fits (When2Call: 5.3%
instead of 3.9%). Run as a whole τ² agent (jevtools deciding every call, an LLM writing only text) it completes 8%
of 60 tasks against 57% for gpt-4.1-mini on its own: it decides single calls but does not plan the lookups a task
needs, and its questions loop. Details, attribution and the full tables are in [docs/BENCH.md](docs/BENCH.md).

## Backends

| Backend | Construct | Endpoint | Key | Model id |
|---|---|---|---|---|
| TypeSafe direct | `jt.backends.TypeSafe()` | `POST https://api.typesafe.ai/v1/systemone` (`TYPESAFE_BASE_URL` overrides the host) | `TYPESAFE_API_KEY` | `jev-latest` |
| OpenRouter System One | `jt.backends.OpenRouterSystemOne()` | `POST https://openrouter.ai/api/v1/systemone` | `OPENROUTER_API_KEY` | `~typesafe/jev-latest`, pinned `typesafe/jev-1.13` |
| OpenRouter Decisions | `jt.backends.OpenRouterDecisions()` | `POST https://openrouter.ai/api/alpha/decisions` (adds `usage.cost`) | `OPENROUTER_API_KEY` | `~typesafe/jev-latest`, pinned `typesafe/jev-1.13` |
| Simulator | `jt.backends.LexicalSimulator()` | offline lexical test double, **not a model** | none | `lexical-simulator` |
| Cassette | `jt.backends.Cassette(path, mode="replay", inner=None)` | JSONL keyed by the request's SHA-256; `record` wraps a live backend, and `replay` raises `CassetteMiss` on an unknown request | none | as recorded |
| Scripted | `jt.backends.ScriptedBackend(script)`, `.from_fixture(path)` | offline answers from a dict or a callable | none | `scripted` |

The three HTTP backends share one wire contract: only the URL and the model id differ. Pass `model="…"` to pin a
version. OpenRouter `chat/completions` rejects Jev, so jevtools always uses the endpoints above. Failures are typed
(`JevValidationError`, `JevRateLimited`, `JevUnavailable`, …) and **fail closed**: a missing or failed answer never
leads to execute. For cassettes, give the `Context` a fixed `now`, because the state includes the current time.

## Honest limitations

These are condensed from SPEC §14.

- **Benchmarks, not production.** The app-domain bench (with replays and negative controls), BFCL, When2Call and
  τ²-bench have been run live (see [Benchmarks](#benchmarks)); no real app's traffic has. Probabilities, token counts
  and costs elsewhere in the docs, examples and fixtures are illustrative. The live experiments E1–E10 (SPEC §11.2)
  were run once on the held-out app cases (2026-12-15, docs/BENCH.md): E2 fails its pass line, E10 passes. Their
  recordings are a v0.5.2 release asset, and `scripts/run_experiments.py --replay` re-runs them offline.
- **A decision layer, not a planner.** jevtools decides the next call when its values are at hand. It does not plan
  the lookups a multi-step task needs, so as a whole agent it completes few τ² tasks (8% against 57% for gpt-4.1-mini):
  it asks the user for values a lookup would find, and repeats the question.
- **Thresholds are priors.** They mean something only after `jevtools eval` + `tune` on your own labelled traffic,
  and they do not transfer across datasets.
- **Coverage is the ceiling.** Jev cannot elect a value that code did not nominate. Over an app's own data the
  oracle ceiling is high (103 of 104 on the app-domain bench). Outside that setting it is low: 46–54% on BFCL's
  single-call categories (docs/BENCH.md), mostly because extractors miss values that are in the text. When a value
  is missed, the best case is `NONE_OF_THESE`, which leads to widen or clarify. The worst case is a confident wrong
  election among distractors: live, with the right record removed, Jev elected a record sharing one word with the
  request ("the budget review" → "ACME quarterly review"). A `verify` Noul on the elected record now turns that into
  a menu, but only for top-level identity slots, not nested values, and **Jev accepts most look-alikes**. When the
  record a user names is missing and another record's name holds its words or the other way round ("the Globex
  pilot deal", with only *Globex pilot extension* left), the call is made with that record in about half the cases:
  92 of 174 controls on 18 such pairs (live, 2026-12-23), 81 of them executed, writes included. A higher `verify_min`
  stops few of them (docs/BENCH.md "Look-alike pairs"). The verify wording adopted since ("a name in the request with
  a word this record's name lacks names a different one") took them to 33 of 174, all executed; most of those left
  are requests that name the shorter record, as a user who shortens a name would.
- **Calibration of the new question forms is assumed.** This covers "Suppose…" premises, accept Nouls, joint
  sentences, membership Nouls and sentinels. The compositions are only as honest as their factors. One check so far:
  on record slots, a false premise left Jev's answers as accurate and no more confident (E5, docs/BENCH.md).
- **Text is extractive without a Filler.** Bodies are templates plus the user's clauses and can read stilted. New
  prose, summaries and translations need an LLM Filler, whose drafts Jev must still accept, or the user.
- **English first.** Only `en` extractors are complete. `de`/`fr` are basic, other locales produce no candidates
  (so they clarify), and all templates are English.
- **Arithmetic and world knowledge** exist only as declared `derive` operators, sources and catalogs. The bundled
  gazetteer is compact: a few hundred cities.
- **Single intent.** `parallel_tool_calls` is accepted but ignored by the decision: one call is decided per turn
  (`ext.parallel` is not implemented). Only `fallback_llm` reads it: it relays more than one write call of an answer
  only when it is `true`. Planning is next-step only.
- **Latency compounds.** A round costs about 0.4–2 s. Widen, fill, resume turns and loop steps each add one.
- **Privacy.** The request, recent history, observation previews and shortlisted rows (names, emails, paths) are
  sent to TypeSafe or OpenRouter. Registry `attrs` such as balances, and secret slots and secret profile fields,
  are not; a secret the user typed or a tool result quoted travels with that text (SECURITY.md).
- **Proxy state** is in memory by default. Multi-instance deployments need a shared `PendingStore`, or they pay one
  extra round when a card is not found. It must implement `SharedPendingStore` (`atomic()`, a critical section
  across the instances, and an atomic `take(key)`), or two instances answering one card at once can both resume it;
  `jevtools.adapters.pending_sqlite.SqlitePendingStore` does, for instances on one host. Give every instance one
  `[serve] id_key_env`.
- **Agent state** is in the Agent by default: a paused run is lost on restart. `SqliteRunStore` keeps paused runs and
  executed keys across processes on one host, but a confirm card can be confirmed only in the process that raised it
  (elsewhere it comes back), a key interrupted while it ran stays in doubt until the host resolves it, and the store's
  seal cannot tell a deleted or restored row (SECURITY.md).
- **Undocumented API limits** (label length, id charset, question cap) are guessed conservatively. Run
  `jevtools probe` once per backend.

## Project layout

| Path | Contents |
|---|---|
| `src/jevtools/` | the package; module map in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| `src/jevtools/{spec,sources,extract,kinds}/` | ingest, candidate sources, extractors, one resolver per slot kind |
| `src/jevtools/{plan,decode,confidence,policy,router,trace}.py` | the decision pipeline |
| `src/jevtools/{adapters,serve,eval,backends,demo}/` | integrations, proxy, evaluation, Jev backends, synthetic demo world |
| `src/jevtools/bench/` | benchmarks: app domains (`bench/app`, 6 bundled domains) and BFCL; oracle, runners ([docs/BENCH.md](docs/BENCH.md)) |
| `examples/` | 01–09 runnable scripts (offline by default; `--backend scripted\|sim\|live`), `chess_web/`, `proxy/` |
| `tests/` | about 4,400 offline tests; `tests/golden/` holds the conformance fixtures, `tests/live/` the live smoke suite |
| [`docs/SPEC.md`](docs/SPEC.md) | the normative protocol (`jevtools/0.1`) |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | where the implementation resolved ambiguities in, or deviates from, the spec |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | module map and data flow |
| [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md) | trust boundary, attacker classes, safety invariants and the tests that check them |

- **Examples.** `python examples/01_quickstart_weather.py` runs the spec's walk-through (R1–R7) and prints the
  questions, decision, prompt and trace summary. See [examples/README.md](examples/README.md).
- **Ports.** Everything from the Ballot onward is byte-specified. `tests/golden/<case>/` stores the Ballot, every
  Jev request and response, and the Decision and Trace for 16 cases. A port (R first) conforms when it reproduces
  those bytes. See [tests/golden/README.md](tests/golden/README.md).
- **Development.** `python -m pytest -q`, `ruff check .`, `ruff format --check .`, `mypy --strict src/jevtools`. The
  live smoke suite in `tests/live` (SPEC §10.7) is skipped without a key. `python -m pytest -m live` runs it against
  every HTTP backend whose key is set: the conformance probe, R1–R7 and a cassette round trip, asserting only the
  invariants (I1–I5, schema-valid calls, no unconfirmed critical call), never probabilities.
- **License.** [Apache License 2.0](LICENSE). The vendored benchmark samples keep their own licenses (Apache-2.0,
  CC BY 4.0, MIT OR Apache-2.0), named in their `NOTICE` files and summarized in [NOTICE](NOTICE). jevtools is an
  independent project, not affiliated with or endorsed by TypeSafe or OpenRouter; "Jev" names TypeSafe's model.
