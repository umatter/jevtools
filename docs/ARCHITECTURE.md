# Architecture

This document is a map of the `jevtools` package. The protocol itself is specified in [SPEC.md](SPEC.md), and the
places where the implementation settles an ambiguity or departs from the spec are listed in
[DECISIONS.md](DECISIONS.md). Who jevtools trusts, the attackers it stops and the tests that check each invariant
are in [THREAT_MODEL.md](THREAT_MODEL.md). Section numbers (§) refer to the spec.

## Data flow

One call to `Router.decide(messages)` runs the pipeline below (§2). Stages 1–4 are code only. Stage 5 is the only
one that talks to Jev. Everything from the Ballot onward is byte-specified, and the golden fixtures in
`tests/golden/` pin it (§10.2).

```
messages + tools + Context
  │
  ├─ ingest ─────── spec/ingest.py, spec/catalog.py, spec/infer.py, spec/sidecar.py      → Catalog (ToolSpec, SlotSpec)
  ├─ extract ────── extract/base.py run_extractors (claiming), extract/*                 → Mentions
  ├─ pool ───────── kinds/<kind>.py Resolver.pool, sources/*                             → Pool per (tool, slot)
  ├─ plan ───────── plan.py compile_round: viability → speculation → questions →
  │                 budget → split; validate.py preflight                                → Ballot
  ├─ ask ────────── Ballot.to_requests(model) → backends/* (parallel calls = one round)  → DecisionResponse[]
  ├─ decode ─────── decode.py collect_answers, decode_answers: Resolver.decode,
  │                 constrained MAP, late binding, schema check                          → Decoded (ToolDecode)
  ├─ compose ────── confidence.py: factors → W, Π, L, J → tier prior → calibrator → cap  → Confidence
  ├─ decide ─────── policy.py evaluate: rules P0–P10 (+ internal WIDEN / FILL rounds)    → PolicyResult
  ├─ emit ───────── prompts.py (cards, menus), decision.py (Decision, Pending,
  │                 to_openai_message, to_anthropic_content), adapters/*                 → Decision
  └─ record ─────── trace.py build_trace; verify replays with the model out of the loop  → Trace
                    explain.py renders it (Trace.explain, Decision.explain, jevtools explain)
```

| Stage | What happens | Main code | Spec |
|---|---|---|---|
| ingest | Any tool source (OpenAI dicts, MCP `tools/list`, callables, pydantic models, LangChain tools) is normalized to a `RawTool`. Its `x-jev` layers are merged (inline > MCP `_meta` > sidecar/`jt.hints` > `Annotated` markers) and compiled into a `Catalog`. Inference assigns each slot a kind, stakes, channels and wording, and each tool a risk tier. | `spec/ingest.py`, `spec/catalog.py`, `spec/infer.py`, `spec/xjev.py`, `spec/sidecar.py`, `spec/markers.py` | §3.2, §3.3, §7.1 |
| extract | Code-only extractors find mentions in the request, history and observations: numbers, money, temporal readings, emails, places, quotes, anchors into registries and cue words. Span claiming stops two slots from reading the same words. | `extract/base.py`, `extract/*.py`, `extract/locales/` | §4.2.1 |
| pool | Each slot's resolver builds a `Pool` of `Candidate`s (label, value, text, channel, provenance) from mentions and `sources/`. It adds the sentinels, filters by the channel allow-list (I2) and shortlists to K. | `kinds/<kind>.py`, `candidates.py`, `sources/*` | §3.4, §4, §4.4 |
| plan | Each tool is checked for viability, and viable tools are speculated. The planner emits questions in the plan order of §3.5.5 (`tool`; then per tool `authorized`, `joint`, each slot's families, `done_after`), applies the token and question budget, and splits the questions into parallel calls. The strict validator rejects any Ballot that breaks a limit. | `plan.py`, `ballot.py`, `templates.py`, `qid.py`, `budget.py`, `validate.py` | §3.5, §5 |
| ask | `Ballot.to_requests(model)` produces the wire requests, and the backend answers them. On a 422, the offending question family is dropped and the call re-sent once. Any other failure fails closed (P0). | `router.py` (`_ask`, `_isolate`), `backends/*`, `wire.py` | §5.6, §8 |
| decode | Answers become per-slot value distributions: sentinels, pooling of `NOT_STATED` into defaults, and family-specific rules in each resolver. The call is chosen by constrained MAP over cross-slot constraints. Late-bound placeholders (`⟨recipient's first name⟩`, `from_account.currency`) are filled, the result is validated against the schema, and the call MAP is computed across tools. | `decode.py`, `kinds/*` (`decode`), `kinds/late.py`, `kinds/normalize.py`, `spec/constraints.py`, `spec/schema.py` | §3.6, §3.7.4 |
| compose | Factors combine into W, Π, L and J. The tier's prior composition is applied, then the isotonic calibrator when one is fitted, then the coherence cap `C ≤ W`. | `confidence.py` | §3.7 |
| decide | Ordered rules P0–P10 run with tier thresholds, gates, hysteresis and caps. `widen` and `fill` are internal actions: the router runs another round and evaluates again. A call about to be shown is gated by the `verify` Nouls on its elected records (asked in round 1 for the best-anchored ones, else in one follow-up round); a doubted record becomes a menu (`P9.<tier>.unverified`). | `policy.py`, `router.py` (`_policy_loop`, `_widen`, `_fill`), `kinds/widen.py`, `fallback.py` | §3.8, §4.6, §4.7 |
| emit | Prompts are templates filled with candidate labels: confirm cards, clarify menus, grid menus, open questions and refuse notices. The `Decision` carries the call, confidence, bottleneck, slots, prompt and `Pending`, and adapters translate it to other ecosystems' formats. | `prompts.py`, `decision.py`, `adapters/*`, `serve/app.py` | §3.8.4, §3.10, §7.2 |
| record | The `Trace` holds hashes, rounds with request and response bodies, bindings, factors, the composition and the rule that fired. With a trace store it is stored before the decision commits anything (the `_Store` effect; a failed put raises `TraceStoreError`). `jt.verify` rebuilds the Ballot, re-decodes and re-applies the policy offline. `Trace.explain()` and `Decision.explain()` render the account `jevtools explain` prints, redacted like the trace; `jevtools explain --store` renders a trace read back from a store the same way. | `trace.py`, `canonical.py`, `trace_store.py`, `explain.py` | §3.1, §3.9, §9.1 |

**Router mechanics.** The round loop is written once, as a generator that yields effects (ask Jev, fill, escalate,
text LLM, store the trace). `decide` drives it synchronously, with split calls in a thread pool; `adecide` drives it with
`asyncio.gather`. `resume` either binds a click with no Jev call, or compiles one resume round for a free-text
reply; a reply Jev reads as a critical card's `ok` confirms nothing, and the card comes back
(`policy.require_click`, `P9.critical.click_required`). Before a delayed call executes, it is revalidated against
fresh sources (TOCTOU, §3.8.5).

**Agent loop.** `loop.Agent` calls the router in loop mode once per step (§6). It executes calls through host
executors with idempotency keys and ingests each result as an `Observation`: a preview goes into the state and the
parsed values go into the pools with the `tool_output` channel. Entities are remembered in an `EntityStore`. The
loop stops on `done`/`done_after`, a budget cap, repeat detection or lack of progress. A run paused on a card waits in
the Agent's run store (`jevtools.runs`); a durable store, shared across processes, keeps it sealed and bound to its
principal, and its ledger claims each idempotency key before the executor runs; `adapters/runs_sqlite.py` is the
reference durable store (one SQLite file shared by the processes of a host).

**Extension point.** Kind-specific logic lives in resolvers (`kinds/base.py`: `Resolver.pool`, `questions` and
`decode`, plus the optional `widen`, `verify` and `clarify_values` hooks). `register_resolver(kind, resolver)` replaces or
adds one. `plan.py`, `decode.py` and `router.py` go through this interface only.

## Module map

```
src/jevtools/
  __init__.py            public API (`import jevtools as jt`, §9)
  _version.py            __version__ = "0.1.0", SPEC_VERSION = "jevtools/0.1"
  _compat.py             Python 3.10 shims (StrEnum, TOML via tomli)
  errors.py              JevtoolsError, CatalogError, BallotError, ConstraintError; the typed families that keep the
                         builtin they replace (PendingError and its KeyErrors, UsageError, ConfigError,
                         UnknownToolError, AsyncContextError); TraceStoreError (a RuntimeError: the store failed, no
                         decision returned); RunStoreError, RunRecordError, ExecutionInDoubt (RuntimeErrors: an agent
                         run store failed, a row does not verify, a key may have run) and RunAdmissionError (a
                         PendingScopeError); propagates_from_backend (False for those: P0)
  wire.py                Jev wire models: DecisionRequest/Response, Choice/Noul/Score questions and answers, Usage
  canonical.py           canonical JSON, sha256_of, NFC, round4 (§3.1)
  context.py             Context, Turn, Observation, Clock; build_state: the Jev `state` (§3.5.1, §6.2)
  candidates.py          Channel, Candidate, Pool, sentinels, labels, canonical option order (§3.4)
  templates.py           normative question templates and sentinel texts (§3.5.4)
  qid.py                 question ids: grammar, sanitizing, opaque mode (§3.5.2)
  ballot.py              Ballot, BallotQuestion, BallotOption; Ballot.to_requests (§3.5.7)
  budget.py              TokenEstimator with a running correction factor (§5.5)
  validate.py            Limits, preflight validator, probed-limits cache (§3.5.6)
  plan.py                compile_round: viability, speculation, fan-out, joint questions, budget, split (§5)
  decode.py              collect_answers, decode_answers, constrained MAP, late binding, call MAP (§3.6)
  confidence.py          Factors, compose (W, Π, L, J), tier prior, IsotonicCalibrator, call_map (§3.7)
  policy.py              Tier, Outcome, Policy (Appendix B, from_toml), evaluate: rules P0–P10 (§3.8)
  prompts.py             confirm cards, clarify/grid/yes-no/tool menus, open questions, natural call rendering (§3.8.4)
  decision.py            Decision, ToolCall, Prompt, Pending, Confidence, SlotReport; emitted formats (§3.10)
  trace.py               Trace, build_trace, sign_trace (optional HMAC), verify → VerifyReport (§3.9)
  explain.py             the explain renderer (leaf module): RULE_TEXT, explain_trace, explain_decision
  trace_store.py         TraceStore/ReadableTraceStore protocols; DirectoryTraceStore (one JSON file per trace under a
                         UTC day, atomic, owner-only); card_chain: the cards a stored click answered (§3.9, §9.1)
  redact.py              which slots and profile values are secret; Redactor: the outward view every sent or recorded
                         text goes through (SECRET_MARKER for each profile secret), the requester view (only a
                         secret beyond guessing hidden), restore of a marker an LLM copied; secret_tag: id HMAC
  marks.py               what a pending store keeps beside its cards (consumption, call, sequence, spent, claim
                         marks); store_lock (per-store lock + the store's atomic()); SharedCards: a Router's spent
                         ids, resume claims and call cards in its pending_store, shared across processes
  router.py              Router: decide/adecide, resume/aresume, compile; the round loop and internal rounds (§9.1);
                         scope= (the requester beyond the context) mixed into ids and call marks, recorded as a
                         keyed tag in a card's handle; a resume under another scope: PendingScopeError
  loop.py                Agent, LoopBudget, LoopResult, EntityStore, PausedRun, ingest_observation (§6)
  runs.py                RunStore protocol (paused runs, the execution ledger), InMemoryRunStore (the default;
                         tombstones claimed ids and their sibling cards, as a durable store does, for at least
                         PENDING_TTL), the
                         sealed-record codec durable stores share: seal_record/open_record (HMAC before parsing),
                         run_document (fidelity check)/run_from_document (decode invariants), principal, owner and
                         call tags
  fallback.py            Filler, Escalator, TextLLM protocols + OpenAI-compatible reference implementations (§4.7)
  feedback.py            FeedbackLog: users' verdicts on confirm cards as labelled rows, signed with a key; check_policy
  guard.py               Guard: ground an LLM agent's proposed calls (Router.check, no model call); screen()
  compat.py              cookbook_policy, from_jev_fn: migration from existing Jev usage (§7.4)
  probe.py               conformance probe: measure undocumented wire limits (§8.7, E1)
  linting.py             jt.lint → LintReport (lines, findings, counts): the catalog checks of §7.5
  cli.py                 `jevtools lint | explain | verify | probe | serve | eval | tune | fixtures`
  spec/
    xjev.py              the x-jev vocabulary as strict models (§3.2)
    ingest.py            any tool source → RawTool (§7.1)
    catalog.py           Catalog (from_openai/from_mcp/from_callables/from_pydantic/from_langchain), strip_xjev
    models.py            ToolSpec, SlotSpec
    infer.py             slot kind (§3.3.1) and risk tier (§3.3.2) inference
    sidecar.py           jevtools.json/.yaml sidecars and jt.hints
    markers.py           Annotated markers: Ref, Span, Text, Quantity, Money, When, CodeList, ListOf, Default, …
    decorators.py        @jt.tool
    schema.py            dependency-free JSON Schema validator
    constraints.py       cross-slot constraints and registered @checks
  extract/
    base.py              Mention, Mentions, span claiming, run_extractors (§4.2.1)
    tokens.py            shared tokenization
    numbers.py money.py temporal.py patterns.py places.py text.py cues.py coref.py   one extractor family each
    catalogs.py          packaged data: ISO 4217/3166/639, compact city gazetteer, template packs (data/)
    locales/             en (complete), de, fr (basic) lexicons
  kinds/
    base.py              Resolver protocol, ResolveContext, SlotResult, register_resolver, shared Choice machinery
    common.py            shared code of the Choice-based resolvers
    enum.py flag.py ordinal.py quantity.py money.py temporal.py span.py ref.py listing.py record.py text.py derived.py
                         one resolver per kind (§4.2); ref.py also covers superlatives (§4.2.8)
    widen.py             coverage rounds: buckets, groups, hierarchy (§4.6)
    late.py              late-binding recipes (§5.4)
    normalize.py         versioned normalizers (§4.3)
  sources/
    base.py              Source protocol, SourceQuery (§4.4)
    registry.py          Registry: app-owned rows
    files.py             FileIndex: workspace paths, BM25, directory hierarchy
    provider.py          Provider: a host callable
    toolsource.py        ToolSource: a catalog tool called once per session and cached
    mcp.py               MCPResources: an MCP server's resources
    retrieval.py         fuzzy anchor matching, trigram similarity, BM25 (pure Python)
    specs.py             sources described as data (jevtools.toml, eval datasets, CLI)
  backends/
    base.py              Backend protocol (model, name, decide, adecide) (§8.1)
    http.py              HTTPBackend: TypeSafe(), OpenRouterSystemOne(), OpenRouterDecisions() (§8.2)
    auto.py              auto(allow_offline=False) (§8.3)
    errors.py            typed backend errors (§8.4); BackendFault wraps any other exception a backend raises
    scripted.py          ScriptedBackend (+ from_fixture) (§8.5)
    simulator.py         LexicalSimulator: offline lexical test double, not a model (§8.6)
    cassette.py          Cassette record/replay (§8.7)
  adapters/
    openai.py            complete/acomplete, wrap, error mapping (§7.2.1, §7.2.2)
    anthropic.py         tool_use emitter, Anthropic tool ingest (§3.10)
    langchain.py         JevChatModel, confirm_node (§7.2.3)
    pydantic_ai.py       JevModel, requester_prompt/option_reply (§7.2.5)
    mcp.py               call_decision, result → observation (§7.1)
    pending.py           PendingStore protocol, InMemoryPendingStore, prefix-hash matching (§7.2.4); both keys
                         (pending_key, prefix_key) carry the requester's pending_scope (passed to the router as
                         scope= when it says more than the context); a reply claims its card
                         (per-store lock, optional atomic take) and consumes it under every key before resuming;
                         cards of one call linked by call_key (HMAC under id_key); SharedPendingStore: atomic()
    pending_sqlite.py    SqlitePendingStore: the reference shared store (one SQLite file, several processes)
    runs_sqlite.py       SqliteRunStore: paused runs, sibling-card claims and the execution ledger in one SQLite file
                         (sealed rows verified before they are read; cipher= or plaintext=True; creates its file
                         owner-only)
    _router.py           per-request router derivation; context overrides (shareable only narrows; allow-list)
    _requester.py        a card as its requester sees it, kept in process memory (never in a message, which is a
                         record) for confirm_node (no text the record hides: an interrupt is persisted) and
                         requester_prompt
  serve/
    app.py               create_app: the OpenAI-compatible proxy (§7.2.4); test doubles capped at confirm unless dev;
                         FrontDoor middleware (Host allow-list, bearer tokens whose name scopes pending cards, the
                         x-request-id and one decision-log line per request), limits
    config.py            ServeConfig from jevtools.toml; [serve] allowed_hosts, [serve.auth] tokens_env, [serve.limits];
                         request_overrides (context fields a request may set), request_user_fields (withheld profile
                         fields a request's tools may bind); trace_key_env, [serve.log], [serve.traces]
    records.py           the decision log (LogEntry, DecisionLog: sinks, writer thread, scrubbed client strings) and
                         ServedTraceStore (which traces a request stored)
    fallback.py          what fallback_llm gets (read-tier tools, allowed parameters); its other calls need Router.check
  eval/
    dataset.py           EvalCase JSONL (§11.1)
    harness.py report.py metrics.py stats.py   run cases, score decisions, ECE/Brier/risk-coverage, exact statistics
    tuning.py            threshold tuning (Clopper–Pearson, CRC), calibrators, certification (§11.3, §11.4)
    experiments.py       live experiments E1–E10 (§11.2)
  demo/
    scenario.py          the §13 world: synthetic contacts, accounts, 3,000 paths, six tools, fake Workspace
    scripts.py           the §13.3 answer scripts (illustrative numbers)
  bench/                 benchmarks (docs/BENCH.md)
    oracle.py            OracleBackend: perfect answers from a gold label (GoldView: BfclGold, EvalGold); coverage
    bfcl.py              BFCL data loading and download, schema conversion, port of BFCL's AST checker
    run.py               run_bfcl/run_case: ceiling, proposal and strict scores, attribution, report
    app/                 app-domain benchmark: runner.py (run_app/run_domains, AppReport), _generate.py (data)
      domains/<name>/    catalog.json, context.json, data/, cases.jsonl (§11.1) for six synthetic apps
```

## Tests and fixtures

- `tests/unit`, `tests/backends`, `tests/policy`, `tests/scenario`, `tests/loop`, `tests/adapters`, `tests/serve`,
  `tests/eval` and `tests/docs` hold the offline tests. They never use the network. `tests/docs` checks README and
  docs claims against the code (install commands, the probe's request count, the confidence headline).
- `tests/live` holds the live smoke suite of §10.7, marked `live` and skipped without a key: per HTTP backend whose
  key is set, the conformance probe, R1–R7 in turn mode, R6 as a loop and a cassette record/replay round trip. It
  asserts invariants only. Run it with `python -m pytest -m live`.
- `tests/property` holds Hypothesis property tests of the safety invariants (docs/THREAT_MODEL.md §4). They drive
  the public entry points with generated catalogs, conversations carrying attacker values, and an adversarial Jev
  (`strategies.AdversarialBackend`: any answer, sentinel mass, malformed shapes, backend errors). The `default`
  profile is derandomized (CI, one job per file); `HYPOTHESIS_PROFILE=explore` draws 1500 fresh examples per test.
- `tests/examples` runs every example in scripted and simulator mode. These tests are marked `fast`.
- `tests/bench` runs the BFCL checker port, the oracle, the runner and the `bench` command over a small vendored
  BFCL sample (`tests/bench/data`, Apache-2.0, see its NOTICE), and the app-domain benchmark over its bundled
  domains (the oracle ceiling, the generator check and `jevtools bench app`).
- `tests/golden/<case>/` holds the conformance fixtures of §10.2. `jevtools fixtures [--update]` checks or
  regenerates them, and a port must reproduce their bytes. See `tests/golden/README.md`.
- Scripted and simulated answers exercise the plumbing and the policy branches. They are never evidence about Jev's
  accuracy.
