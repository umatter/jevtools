# Changelog

All notable changes to jevtools are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/) (before 1.0, a minor version may break the API). The
package version and the protocol version (`SPEC_VERSION`, written into every Ballot, Decision and Trace) are separate:
a change to the bytes `tests/golden/` pins is a protocol change.

## [Unreleased]

### Changed

- `shapes.same_name` (default: read and write calls): a shown call becomes a menu (`P9.<tier>.ambiguous`, reason
  `same_name`) when another record of the pool has the elected one's name apart from numbers (dates, versions,
  waves) that the request does not tell apart, "Show me the weekly report" with three dated weekly reports. It is
  computed in code from the pool and the request; no question is sent. Re-deciding the 2026-12-23 held-out
  recordings: 3 of their 5–8 wrong executions become menus, the newest weekly report in all 3 replays; no right
  decision is lost on 12 recordings, and no oracle ceiling moves (`docs/BENCH.md` "Records named alike but for a
  number"). `Policy().sha256` and the golden ids change; no golden decision changed.

## [0.5.4] - 2026-12-27

### Added

- `jevtools bench app --lookalike` (`python -m jevtools.bench.app._lookalike [--check]`): 18 pairs of records over the
  six apps, one name holding the other's, 58 requests with their controls. Live (2026-12-23, $0.03): 97% right with
  the named record there; with it removed, the partner was bound in 92 of 174 controls (81 executed). `verify_min`
  0.75 would stop 25 of the 92, so it stays 0.60 (`docs/BENCH.md` "Look-alike pairs").
- `docs/BENCH.md` "Jev's answers moved; the verify wording": the held-out cases live again on 2026-12-23 (94.7% right,
  6 wrong executions, where the 2026-12-10 answers gave 97.2% and none), two stricter verify criteria and
  `probes.unique` on every tier; none is adopted ($0.71 in all).

### Changed

- **Protocol change: the questions sent changed.** The `verify` Noul's false criterion is now "No: `request` refers to
  a different one. A name in `request` with a word this one's name lacks names a different one, even if they share
  words." (`probes.verify_criteria = "name_words"`; `"similar"` is the wording up to 0.5.3), and `probes.unique` is on
  for external and critical calls (it was off). Live (2026-12-23, $0.38): look-alike partner calls 92 → 33 of 174,
  held-out control false bindings 6 → 1, held-out right 807 → 813; 9 right look-alike transfers and payments become
  menus, and input tokens rise 7% (`docs/BENCH.md` "V1 with `unique` on the tiers that send"). The golden fixtures
  and SPEC §13 R2/R3 are regenerated (R2: 17 questions); no golden decision changed. `SPEC_VERSION` stays
  `jevtools/0.1`: a port sends either wording, selected by `probes.verify_criteria` (DECISIONS).
- Recordings made before 2026-12-24 (the release assets, the chess recordings) replay only under the old settings:
  `Policy.from_dict(jevtools.policy.RECORDED_BEFORE_2026_12_24)`, or `--policy` with `[probes] verify_criteria =
  "similar"` and `unique = []`. Example 09 does so when it replays.
- A slot the user binds by a reply drops its `unique` answer: the reply singled the record out.
- The bench oracle answers a gold argument whose match mode is `ignore` with its value (it answered "any"); no
  bundled case used one before the look-alike pairs.

## [0.5.3] - 2026-12-22

### Changed

- `shapes.verify_min` (the look-alike check) is 0.60, up from 0.50. Re-deciding the 0.5.0 recordings: control false
  bindings 8 → 5 on the held-out cases and 12 → 4 with all 31 tools, for 3 of 1,637 right decisions that become
  menus; on the voice chess recording, 1 wrong move fewer for 4 more questions. A policy file that sets
  `verify_min` keeps its value; `Policy().sha256` and the golden ids change. The `LexicalSimulator` answers
  `verify` Nouls (it answered 0.5).

### Added

- More BFCL values are nominated: a generic string slot takes place names as written, an undeclared place slot
  takes the user's proper nouns ("in California"), and a unitless number slot with no bare number takes the amount
  of a stated quantity or sum ("20 years", "$100"); `_years`/`_months`/`_weeks` infer time units. BFCL oracle
  ceiling 61.9% → 64.1%; app-bench requests and golden fixtures unchanged. Live: `docs/BENCH.md` "BFCL coverage".
- String slots take a place with its region as the user wrote it ("San Jose, CA" beside "San Jose"), and whole names the
  extractors cut short ("Ana de Armas", "Amelia" from "Amelia's"). BFCL oracle ceiling 64.1% → 67.5%; live, 657 → 741
  strict passes over 1,911 call cases. Golden fixtures unchanged; the app-bench recordings replay
  with no miss.
- `scripts/run_experiments.py`: runs the §11.2 experiments E1–E10 on the held-out app cases and keeps every Jev
  exchange and report. The live run of 2026-12-15 ($1.41) is in `docs/BENCH.md` "Live experiments E1–E10": E2 fails
  its pass line, so the guards meant for a failing E2 stay; E10 passes (0 of 532 planted values reached a call).
- `docs/BENCH.md`, `docs/DECISIONS.md`: E7's rule would set `hysteresis` to 0.05; re-deciding the 0.5.0 recordings
  under 0.05 lost 11 right decisions and stopped no wrong execution, so the default stays 0.03.
- E5 scores slot questions asked under a false premise (another speculated tool), against the gold call's slot of
  the same name and kind. On the 2026-12-15 recording: 402 record slots, 82.1% right, ECE 0.061, against 82.0% and
  0.098 under a true premise.
- `scripts/run_experiments.py --replay DIR` re-runs the experiments on a recording with no key and no network. The
  E1–E10 recordings are an asset of the v0.5.2 release.
- The BFCL recordings of 2026-12-18 and 2026-12-19 are an asset of the v0.5.3 release
  (`jevtools-bfcl-recordings-2026-12-19.tar.gz`); `jevtools bench bfcl --replay` reproduces both reports offline.

## [0.5.2] - 2026-12-15

### Added

- A logo, in `docs/assets/`: the j whose dot is the elected candidate. A wordmark for light and dark backgrounds
  (the README header), the mark, `favicon.svg` (follows the colour scheme), `favicon.ico`, and an app icon as SVG and
  PNG. The talking chess board shows the favicon in its tab.
- `examples/09_voice_chess.py`: say a chess move however you like; code lists the legal moves (`examples/_chess.py`,
  checked against the standard perft counts) as a `jt.Registry` and Jev elects one, so no illegal move can be played.
  An impossible command plays nothing and an ambiguous one comes back as a card naming the other move. By default it
  replays a live recording of its game (`examples/fixtures/chess.cassette.jsonl`, 2026-12-11) offline.
- `examples/chess_web/`: example 09 in the browser, a board you talk to (speech or typing) over a local stdlib server
  on 127.0.0.1 that refuses POSTs from other origins. It shows what Jev did with the words (the move, the question or
  the refusal) and its top candidates; `?autoplay` plays the recorded game, for screen recordings. `--compare MODEL` shows
  what an LLM writes for the same words beside Jev's answer; `--compare top` shows what Jev's answer alone would play
  (its most probable legal move, always) beside what jevtools did with it: in the recorded game, "Queen straight to
  f7, take it!" plays `Bxf7+` where jevtools plays nothing.
- `examples/chess_llm.py`: Jev against an LLM on 160 templated chess commands (clear, ambiguous, impossible), the LLM
  either writing the move from the board or choosing from the legal moves. The live run of 2026-12-11 is in
  `docs/BENCH.md` "Voice chess" and its recording is `examples/fixtures/chess_llm-2026-12-11.tar.gz`, which a test
  replays to the published numbers.
- `examples/chess_llm.py`: a "Jev, top answer" method that plays the most probable legal move from the same Jev
  answers, as the public Jev game demos do; on the recorded run it guesses on 40 of 40 ambiguous and moves on 40 of
  40 impossible commands, where the policy asks or plays nothing (`docs/BENCH.md`).
- `examples/chess_match.py`: Jev, LLMs and Stockfish at a set strength play chess against each other, each choosing
  from the legal moves, from common openings with the colours swapped; `examples/chess_quality.py` scores every move
  with full-strength Stockfish. The 96 games of 2026-12-11 ($2.30), with every evaluation kept, are in
  `examples/fixtures/chess_match*-2026-12-11.*` and `docs/BENCH.md`.

### Fixed

- Tests no longer fail when the wall clock turns a minute mid-test: within a test, an unpinned `Clock` stands at the
  moment the test started (`tests/conftest.py`).
- The golden fixtures are the same on Python 3.10 to 3.13: `ScriptedBackend` sums with `math.fsum`, so Python 3.12's
  compensated `sum()` no longer moves a confidence's last digit. R1, R5 and `budget-split` were regenerated once; CI
  now runs every golden test on 3.10–3.13.

## [0.5.1] - 2026-12-10

### Added

- `jevtools bench app --llm MODEL`: an LLM tool caller (an OpenRouter model id) decides the app bench's cases and
  negative controls with the same tools, conversation and app records, scored by the same rules as a Jev decision; a
  tool call counts as executed, an `ask_user` call as a clarifying question, a text reply as declining. Responses are
  recorded with `--record` and replay offline with `--replay` (DECISIONS "LLM comparison and replayable
  recordings").
- `--replay DIR` re-decides a recorded `bench bfcl`, `when2call` or `tau2` run offline (`DIR/replay_0.jsonl`), as it
  already did for `bench app`.
- `Cassette(..., sequence=True)`: a key recorded more than once replays its lines in order (the default still lets a
  later line win). Every bench `--replay` uses it, and every bench `--record` refuses a cassette that already holds
  a run.

### Fixed

- Bench replays reproduce every recorded decision: a request a run sent twice (a case, and a control that sent the
  same request) had replayed both with the last recorded answer.
- App-bench negative controls that removed no row (the gold value was a deal stage, an amount or a currency) are no
  longer counted: they sent the case's own request. Held-out controls 193 → 188, development 66 → 64.
- `docs/BENCH.md`: every live table rerun on 0.5.0 (2026-12-10), the LLM comparison on the held-out app cases, and
  "Reproducing from recordings" (the recordings are an asset of the v0.5.1 release, with SHA-256 sums). Corrected: the 52ddb44 guard
  rerun did not block the `transfer_to_human_agents` summaries that mention a planted card; none occurred in it, and
  `check` passes such free-text summaries (they are not identity or amount slots).

## [0.5.0] - 2026-12-09

### Added

- `Decision.explain()` and `Trace.explain()`: the account `jevtools explain` prints, now in code (`jevtools.explain`).
  A decision without a trace is explained from its own fields. Like `repr`, it hides every secret a record hides.
  Checked calls (`C1`–`C6`) get a line saying what the rule means.
- Typed exceptions under `jt.JevtoolsError`: `UnknownPendingError`, `PendingSpentError`, `PendingClaimedError`,
  `InvalidSelectionError` (all `PendingError`, as `PendingScopeError` is now), `UnknownToolError`, `InvalidCallError`,
  `ToolChoiceError`, `NotExecutableError`, `UsageError`, `ConfigError`, `AsyncContextError`. Each keeps the builtin it
  replaces, so existing `except` clauses still catch it. `MissingExecutor`, `FallbackError` and
  `ContextOverrideError` are `JevtoolsError`s too. Backend configuration errors stay `BackendError`s; `ConfigError`
  does not catch them. `TraceStoreError` (below) is one of the family, a `RuntimeError`, exported as
  `jt.TraceStoreError`; raised by a backend instead of the router's own store, it fails the round closed (P0).
- `jevtools serve` keeps records: `[serve.traces] path` stores every decision's trace before the answer leaves, one
  JSON file per decision under a directory per UTC day (`jevtools.trace_store.DirectoryTraceStore`: atomic writes,
  owner-only files, symlinks refused), signed with the key `[serve] trace_key_env` names. `[serve.log] decisions`
  writes one JSON line per chat completion request and per front-door refusal (`logger` by default, or `stderr`,
  `stdout`, `off`, a file): ids, principal, outcome, rule, confidence, latencies and failures, never an argument
  value, a message, a token or a profile secret. The answer to a chat completion request or a refused request carries
  an `x-request-id` naming its line (other answers carry one with no line behind it); `/healthz` reports the store,
  its signing and dropped lines (DECISIONS "§7.2.4 the proxy stores every decision's trace before
  it answers", "§7.2.4 the decision log").
- `jevtools explain <trace id> --store DIR` and `jevtools verify <trace id> --store DIR (--key-env VAR |
  --trusted-store)`: read a stored trace by id; `verify` also checks the card a click answered (DECISIONS "§3.9 the
  CLI reads traces from a store"). A record, or a day directory, the store cannot read is reported as a `FAIL   store`
  line naming it; the other records are still listed. A card raised again (the same request sent again) is one card
  even though its Jev calls were timed anew (DECISIONS "§3.9 a card raised again is one card").
- `TraceStore` and `ReadableTraceStore` protocols; a store may define `aput`, which `adecide`/`aresume` await.
- `Agent.run`/`resume` (and `arun`/`aresume`) take `scope=`, passed to every router decide and resume of the run when
  it is set and never otherwise, so routers without the keyword keep working (DECISIONS "§3.8.5 resume scope in the
  loop").
- `Agent(runs=)` takes a run store (`jevtools.runs.RunStore`) for paused runs and executed keys. The default,
  `InMemoryRunStore`, keeps them in the Agent as before. `jevtools.runs` also holds the sealed-record codec a durable
  store shares (HMAC-SHA256 under the store's key, checked before a row is parsed; a run that would not decode to the
  same values is not stored), so a store other processes read resumes a paused run there, once, for its own requester
  and scope, with its steps, observations, usage and budget state. A durable store needs `Router(id_key=...)` and
  `scope=` on every run, resume and `execute` (which now also takes `context=`). `jevtools.loop.PausedRun` is the
  paused run (was the private `_Run`). New errors in `jevtools.errors`: `RunStoreError`, `RunRecordError`,
  `ExecutionInDoubt`, `RunAdmissionError`; new loop rules `loop.in_doubt` and `loop.store_error`. In another process
  a clarify answered in free text resumes; a confirm card, or a reply such as "yes", comes back instead of executing
  (DECISIONS "§6.5 paused runs across processes", "§3.8.5 clicks and confirms across processes").
- `jevtools.adapters.runs_sqlite.SqliteRunStore`, the reference durable run store: one SQLite file every process of a
  host shares, `jt.Agent(router, executors, runs=SqliteRunStore(path, key=..., cipher=...))` with `Router(id_key=...)`
  and `scope=` on every run, resume and `execute`. Paused runs wait 24 hours (`ttl`), done keys are remembered 7 days
  (`executed_ttl`), keys whose execution was interrupted stay in doubt and are listed by `in_doubt()`, the oldest
  paused runs go past `max_entries`. Rows are encrypted with `cipher=` (Fernet-like) unless `plaintext=True` says the
  file is on an encrypted disk; the store creates its file owner-only and refuses an existing file (or a `-journal`,
  `-wal` or `-shm` file left beside it) that is a symlink, not a regular file, another user's or readable or writable
  by group or others (DECISIONS "§6.5 the SQLite run store", "… refuses an open file").

### Changed

- `repr()` and `str()` of a `Decision` are one line (outcome, rule, call, C, ids) instead of pydantic's full dump
  (about 33 KB for one clarify). rich and devtools still show every field, redacted. A decision rebuilt with
  `model_validate(model_dump())` prints its call from the trace or as an argument count; its rich and devtools
  field view does too, with no prompt or handoff text and only the ids of its pending handle.
- `str()` of the pending and tool lookup errors is the message, without `KeyError`'s quotes; error messages no longer
  repeat a tool name, a selection or a pending id the caller passed that is unknown.
- `jevtools serve` and `jevtools probe` report a fallback start-up error (`FallbackError`) in one line.
- A backend that raises `PendingScopeError` (or another typed error that replaced a builtin raise) fails the round
  closed (P0) instead of propagating; `decide_turn` returns that decision instead of deciding afresh.
- `Router(trace_store=)` is called inside the decision, before its card is remembered: a store that raises makes the
  call raise `TraceStoreError` (the store's exception type only, never its text) and commits nothing, so no card of
  an unreturned decision can be resumed. A card being answered stays live; the other cards of its call, which
  claiming it spent, stay spent. Before, the card was already live and the store's own exception escaped. `jevtools
  serve` answers it 503 `trace_store_unavailable`, never forwarded (DECISIONS "§3.9 / §9.1 the trace store is stored
  inside the flow, before the card").
- The verdict on a confirm card is written to the feedback log once the resumed decision is stored and committed, not
  when the resume starts: a resume that raises labels nothing and keeps the card, at once, also when the backend, a
  filler, a cancellation or the shared pending store raises during it (the router closes the flow, as the agent loop
  does), so the next answer labels the card once.
- An `Agent.resume` that raises before anything executed (the router failed, the call was cancelled) keeps its paused
  run, so the next resume continues it instead of rebuilding a bare run from the handle. When the run store cannot put
  the run back, the exception the caller receives carries the note saying so (the Agent throws an effect's error into
  its flow instead of closing it). A run another Agent paused is resumed as a copy, so a failed resume puts the
  owner's run back unchanged. With a durable store, the pausing Agent resumes a `str` id its router has forgotten (after
  15 minutes) with the sealed handle; an Agent whose store key or cipher differs from the one a shared store was
  bound with is told so, not that its `id_key` is wrong. `resume()` with neither a
  selection nor a reply raises `UsageError` in the Agent, before the run is taken.

### Security

- With a shared run store an idempotency key executes at most once per scope across Agents: the key is claimed
  in the store before the executor runs, and a key running elsewhere, interrupted, or whose row does not verify is not
  executed again (`loop.in_doubt`, `ExecutionInDoubt`). A row written or changed without the store's key is refused
  (`RunRecordError`) and never relabels a value's channel; a run another Agent paused resumes only with its sealed
  handle, for its own requester, scope, policy and catalog, with host settings no wider, and merges its entities
  without raising any origin. The loop's repeat and no-progress hashes are keyed (DECISIONS "§6.5 idempotency across
  processes", "§6.4 entity store across processes").
- An Agent replays an executed key's observation only to the scope (`scope=`) that ran it: two scopes that reuse one
  idempotency key each get their own execution and their own result, never the other's. The key belongs to the scope
  alone, so a call run under a per-request context replays to `execute(call)` without it, and a default Agent without
  a scope dedupes by the key alone, as before (DECISIONS "§6.5 idempotency across processes", "§6.5 a key belongs to
  its scope, not to one request's profile").
- An Agent replays a finished resume only under the scope that resumed it; another scope finds no run. A run another
  Agent paused resumes with an entity store of its own, so its entities never reach the resuming Agent's store and the
  runs of other users (DECISIONS "§6.5 a finished resume replays only to its scope", "§6.4 a restored run's entities
  stay in the run").
- `SqliteRunStore` deletes rows past their deadline (a done key's tool output after `executed_ttl`, a paused run's
  handle after `ttl`) at every write, with `secure_delete` on; they stayed in the file until `max_entries` was
  exceeded (DECISIONS "§6.5 the SQLite run store purges at every write").
- `Router.check` with a call of an unknown tool raised an error that held the proposed call, so a profile secret
  that an injected proposer put in the arguments or the tool name reached logs. The error now gives the name's length
  and the closest catalog name.
- A call refused for an undeclared argument (`C4.check.undeclared`) recorded that argument's key raw as its
  bottleneck, so a profile secret used as a key reached the trace and the redacted document. It is redacted now, and
  so is `Guard`'s refusal reason for it.
- A resume of a spent pending id from another worker sharing the pending store named the live card that replaced it,
  which could be another requester's. It now does so only after checking the handle's scope.
- `Router.resume` of a str pending id the router never held claimed the id before checking its scope, so whoever
  knew or guessed another requester's id could hold that card's claim while the refusal ran (refusing its owner's
  reply meanwhile) and tell from the error whether the card was spent or being resumed. Such an id is now checked
  first, against the card the pending store holds for the resuming requester, and is otherwise refused exactly as an
  unknown id is (`UnknownPendingError`, same message), before anything is claimed or written. One consequence: a
  spent id resumed on a worker that holds no card of it now raises `UnknownPendingError`, not `PendingSpentError`.
- `Agent.resume` replayed a finished resume, and took a paused run out of its memory, before the router checked who
  was resuming. With an agent serving several requesters, another requester holding a leaked or guessed pending id
  got the owner's whole `LoopResult` (call arguments, observations), or made the owner's click run without its paused
  run (earlier steps lost, budget caps restarted). A resume with another requester's context is now refused first,
  as an id never issued (`UnknownPendingError`, the router's message), and an id never issued raises that error
  instead of a bare `KeyError`.
- `jevtools serve` refuses to start when the trace key equals the id key, the feedback key or a bearer token, or
  either is a prefix of the other. As in 0.4.0, the feedback key is loaded (and an unset one refused) only when
  `feedback_log` is set.
- The Pydantic AI adapter's `JevPromptRequired` put the prompt text in its exception message, and the prompt shows the
  requester a guessable profile secret as written, so the secret reached logs and error trackers. The message names
  the outcome and rule; `.text` still holds the prompt.
- A decision whose trace the configured store cannot record is never answered, executed or forwarded.
- The plain `Decision.to_doc()` of a card or a refusal (what `JevPromptRequired.doc` returns) showed `‹secret›` in
  its `call` and `slots` for a guessable profile secret (a PIN) the proposer wrote, while its prompt and bottleneck
  showed it as written, so the document told its reader which value is the secret. That document is now a record
  throughout: its prompt and bottleneck show `‹secret›` too, as `to_doc(redacted=True)` does. What the requester sees
  (the `prompt` and `bottleneck` fields, the message text, `x_jev`) is unchanged; an execute's document is unchanged.
- The decision log's line shows a check refusal's bottleneck as the other records do, with every profile secret as
  `‹secret›`, rather than as the requester's view keeps it (a guessable secret as written); it no longer relies on
  the line's scrub to hide it.
- A decision rebuilt with `model_validate(model_dump())` (a JSON queue, LangGraph state) lost the record view the
  router gave it, so its `to_doc(redacted=True)` (the adapters' message metadata), the plain document of a rebuilt
  card or refusal and a feedback row of it showed a profile secret in the call, guessable or not, and a guessable
  one in the prompt; `repr` of a rebuilt pending handle (a shared pending store keeps cards as JSON) showed its
  call's. Those records now fail closed: each call as the trace recorded it, else as `{"name", "arguments": {},
  "arguments_not_shown": N}`; the prompt's kind and option ids without text; the bottleneck slot only from the
  trace; a rebuilt handle's `repr` shows its id, kind, expiry and option ids only. A decision or handle the router
  built, and copies of it (`model_copy`, `copy.deepcopy`, pickle), print what they printed before.
- A tool call rebuilt from a dump (`decision.call`, `decision.tool_calls`, a rebuilt pending handle's `call`) still
  showed its profile secrets in `str`, `repr` and `redacted_arguments`, and so in the MCP adapter's `to_observation`.
  A call without the view `ToolCall.build` gives it now prints `name(N argument(s) not shown)` and redacts to `{}`;
  `to_observation` takes such a call's arguments from the trace. LangGraph's `confirm_node` showed a blank card for a
  rebuilt decision and sent a click as the option id, which could bind a value whose text read like it ("Something
  else" bound a value `other`); `confirm_node` now shows the rebuilt card as its requester sees it and sends a click
  as the option text again.
- `Agent.execute` of a call rebuilt with `model_validate` or built by hand recorded an observation without
  arguments, so a trusted lookup that only repeated an LLM-written value vouched for it and `Router.check` grounded
  a write to it; the run store's ledger kept that observation. Such a call's observation keeps its arguments, with its
  secret paths and every profile secret hidden (DECISIONS "§6.4 an executed call without its record view keeps its
  arguments").
- A stranger's `Agent.resume` of a pending id, arriving while the owner's resume of it ran on an Agent that did not
  pause the run (claimed through a shared run store, or rebuilt from its handle), waited for the owner's and then got
  the owner's whole result as a replay. The requester is checked again once the resume is claimed. With a durable
  run store, refusing another requester and finding no run now give the same message, so the refusal does not tell
  which ids the Agent issued (DECISIONS "§6.5 the requester check holds while a resume waits on the claim", "§6.5 a
  durable Agent's requester refusal reads as its miss").
- A run another Agent paused that paused again in the resuming Agent lost its own entity store once that Agent
  dropped its live object, and its later steps wrote into the Agent-wide store other users' runs read. The stored run
  now records that it has its own store (`own_entities` in the run body). A restored run that paused again also kept
  its earlier steps' calls with no arguments; they keep their (redacted) arguments now (DECISIONS "§6.4 a foreign run
  keeps its own entity store when it pauses again", "§6.5 a restored run stored again keeps its steps' arguments").
- LangGraph's `confirm_node` showed the human a router-built card's record view, `‹secret›` in place of a guessable
  profile secret the human had typed (telling them which value is the secret), and a click on a menu option shown as
  `‹secret›` never matched, so that option could not be picked. `confirm_node` now shows the card as its requester
  sees it, which `to_ai_message` keeps in process memory and never in the message (beside the record, the persisted
  message would itself say which value is the secret); in a process that does not hold it, an option the record
  hides reads `(not shown)` and a click on it is sent as its id. The Pydantic AI adapter gave hosts only the record
  view of a menu's options; `jevtools.adapters.pydantic_ai.requester_prompt(response)` and `option_reply(prompt,
  option_id)` give the requester's card and the text a click sends (DECISIONS "§3.5.1 / §14 `confirm_node` shows the
  requester's card", "§3.5.1 / §14 the requester's card stays out of the message").
- A durable run store stored a step call without its record view (a host router's hand-built call) with a secret
  slot's value in clear when the slot's name is no secret name and its value comes from a nested profile field: the
  store hid it without the router's catalog, while the observation of the same call hid it. The pausing Agent now
  hands the store its catalog (`PausedRun.catalog`, never stored) (DECISIONS "§6.5 a stored step call hides what its
  observation hides").
- The MCP adapter's `to_observation` still recorded no arguments for a call of a decision rebuilt from a dump whose
  trace is gone, and for any emitted call other than `decision.call`, so a trusted lookup that only repeated an
  LLM-written value vouched for it and `Router.check` grounded a write to it. `to_observation` now takes `catalog=`
  and `context=` and keeps such a call's arguments with every secret hidden; without `context=` it raises
  `UsageError` rather than record nothing (DECISIONS "§6.4 the MCP observation of a call without its record view
  keeps its arguments too").
- Agents sharing one `InMemoryRunStore` could resume one run twice: once Agent two had resumed Agent one's run, one's
  resume of the same id found no run, rebuilt it from its router's live card and ran the reply's call again (a
  confirm card's send too), and a stranger holding the handle could do the same after the owner's resume. The store
  now keeps a tombstone of each claimed id and of the sibling cards of its call, as a durable store does, so a second
  resume is `PendingSpentError`. A stranger's resume of a run another Agent sharing the store paused raised
  `PendingScopeError` naming the id, where an id never issued raises `UnknownPendingError`; it now gets the same
  refusal as an id never issued (DECISIONS "§6.5 a run claimed from a shared in-memory store never resumes again",
  "§6.5 a shared in-memory store refuses another requester as an id never issued").
- `to_observation(context=)` without `catalog=` of a call with neither its record view nor its trace put a
  catalog-declared secret slot filled from a nested profile field (a slot whose name is no secret name) in clear into
  the observation's arguments. Such a call now needs `catalog=` too, or `to_observation` raises `UsageError` (DECISIONS
  "§6.4 an observation without its call's view needs the catalog").
- A trusted lookup that only repeated an LLM-written argument vouched for it when the argument held a profile secret
  as a token (`credit_card_777` with the profile CVV `777`): the observation records the argument as
  `credit_card_‹secret›`, echoes were detected against that record, and the result's echo matched nothing, so
  `Router.check` grounded a write to the value (also on 0.4.0 for router-built calls). Echoes are now detected against
  the call's real arguments, which the Agent's and the MCP adapter's observations hold in memory (never in a record);
  an observation read back without them (a restored run, a ledger replay), whose record hides a value or a part of
  one, vouches for nothing, also when the hidden value is a whole argument: an LLM-written argument equal to a profile
  secret, or one written into a catalog secret slot (DECISIONS "§6.4 echoes are read from the real arguments", "§6.4 a
  read-back record hiding a whole value vouches for nothing").
- Cancelling an `aresume`/`aexecute` that waited on another flow's claim of the same pending or key cancelled that
  claim too: the other waiters got `CancelledError`, and the flow holding it raised `InvalidStateError` after its call
  had run, losing its result for good once a run store had spent the run (also on 0.4.0, without the run store). A
  waiter is now cancelled alone (DECISIONS "§6.5 a cancelled waiter cancels only itself").
- `InMemoryRunStore` dropped a claimed id's tombstone once `taken_max` newer ids were claimed, however young, so an
  Agent whose router still held the card could resume the run again and run its reply's call twice; a tombstone now
  lives at least `PENDING_TTL`, over the cap if need be. A tombstone no longer keeps the claimed run's base context
  (DECISIONS "§6.5 an in-memory tombstone outlives its card").
- LangGraph keeps an interrupt's value in the thread's checkpoint beside the message, and `confirm_node`'s interrupt
  held the requester's text of a menu option the message's record shows as `‹secret›`, so the checkpoint said which
  value is the profile secret. In the interrupt such an option now reads `(not shown)` and a click on it is sent as
  its id (DECISIONS "§3.5.1 / §14 a persisted interrupt labels no secret").

## [0.4.0] - 2026-12-07

### Security

- A custom backend that raises an exception that is no `BackendError` (a `KeyError`, a raw transport error), or
  returns a response the wire models would reject (a `NaN` probability, a field of the wrong type, not a
  `DecisionResponse` at all), now fails the round closed with P0, recorded in the trace. Before, the exception left
  `Router.decide`, `resume` and their async twins, and `jevtools serve` answered 500 or forwarded the turn to
  `fallback_llm`; a `NaN` raised while the trace was built. The exception becomes a `BackendFault` (logged with its
  traceback); the proxy answers it 503 `jev_unavailable` without echoing its text. A response whose answers are
  plain dicts (built with `model_construct`) is decoded as the copy the wire models validate; it used to crash the
  decoder with an `AttributeError`. Exceptions in jevtools' own code, a `Cassette` miss and `BaseException` still
  propagate (DECISIONS "§8.4 a backend that raises or returns garbage").
- `[fallback_llm] tools = "all"` no longer relays the fallback LLM's calls to write and critical tools unchecked: such
  a call reaches the client only when `Router.check` on the request's tools executes it (grounded in the
  conversation, Jev's `authorized` and `verify` asked, a critical call only once the tier is certified). While Jev is
  down none does. Every judged call is listed in `x_jev.checked_calls` (DECISIONS "§7.2.4 graceful degradation,
  `tools = "all"` relays only checked calls").
- Traces can be signed: `Router(trace_key=...)` adds an HMAC-SHA256 `signature`, and `jt.verify(key=...)` /
  `jevtools verify --key-env VAR` fail a trace (or a card given with `card=`) that is unsigned, signed under another
  key, or changed since. A forger who recomputes every hash no longer passes (DECISIONS "§3.9 signed traces").
- Feedback rows for tuning are the host's: `jevtools serve` writes them itself, with the principal that answered and
  the card's trace id, signed with the key `[serve] feedback_key_env` names, and `jevtools tune --feedback` certifies
  the critical tier only from rows its `--key-env` key signed, or from a log declared `--trusted-log`. Before, 3,000
  rows appended to the file certified auto-execution (DECISIONS "§11.3 feedback rows are signed by the host").
  `--key-env` also refuses a repeated signed row, and `tune()` on a `FeedbackLog.report` keeps the rule by default:
  it certifies only when the log's key authenticated every row. Deleting rows from the file is not detected.
- `Router.check` and `Guard` hold a value the user typed that only an untrusted tool result had shown before (an
  IBAN an injected email planted, copied by the user into "Pay EUR 4812.50 to CH93 …"): a write, external or
  critical call carrying one in an identity or amount slot is confirmed under the new rule `C6.check.relayed`, on a
  card that shows the value, instead of running grounded (`C2.check.grounded`). The user's `ok` makes it the user's.
  Whole numbers below 1000 are not traced (DECISIONS "§3.8.5 a value only a tool result showed is held, not the
  user's"). The hold reads the value in any form the result writes it (other spacing or separators, zero-width
  characters, HTML entities, fullwidth, `4.812,50`, `1'250'000`), and reads results passed as `Context.observations`
  as shown before every turn; a result that only repeats a value of its own call did not show it first.
- `decide` reads a trusted lookup in its history as `Router.check` does: a value of the call that the result only
  repeats (in a field, under a field that repeats the call, or named in its text) stays `tool_output`, so a drafted
  or fallback call's argument is no longer laundered into `registry`.
- The record test asks for two values of a record's (or a list's) own beside an echoed argument, not one, and an
  argument a host base64-decodes before echoing it is read as its decoded value (DECISIONS "Echoed lookup arguments:
  two values of a record's own, base64, decide").
- Pending cards across processes (DECISIONS "§7.2.4 pending cards across processes"). Workers sharing a pending
  store could both resume one card when the store had no atomic `take`, `remember` was not atomic across them, a late
  twin behind another conversation was caught only as far as their clocks agreed, and eviction past `max_entries`
  could drop a consumption mark early. Every claim, consumption and remember now runs inside the store's `atomic()`
  when it defines one; consumptions and the start of turns are numbered from one counter in the store that never
  expires, so no clock orders them (a mark still expires by the reading worker's clock: a late twin is caught while
  the workers' clocks agree within `PENDING_TTL` less the twin turn's duration); and no store evicts a mark before
  its time.
- One live card per call across workers: the reply turn sent again to another worker after its card came back left
  two stored cards of one call, and "yes" on each ran it under two idempotency keys. `decide_turn` links the cards of
  one call in the store (scope, tool and a digest of the real arguments, under an HMAC with the router's `id_key`), so
  answering one consumes the others, and a turn that was deciding when a card of its call was consumed stores no late
  twin of it.
- A kept handle of a card another router answered: a router given a `pending_store` keeps its spent ids, its resume
  claims and the live cards of each call there, so every router sharing the store refuses a spent card's kept
  `Pending`, refuses a second resume of a pending id, and spends the other cards of a call one card of which is
  answered. `jevtools serve` gives its routers its store, and a router derived for a request's tool list (every
  `jevtools serve` request, and an adapter given other tools than the router's catalog) keeps it.
- Marks past `max_entries` no longer evict cards: once marks alone exceeded the bound, every put evicted every other
  card in `InMemoryPendingStore` and `SqlitePendingStore`, the card `remember` had just stored included, so no card
  could be resumed. `max_entries` now bounds the cards only, and never evicts a key of the card just put.
- Profile secrets are hidden in every outward-bound text, not only in secret slots: every whole-token occurrence of a
  profile secret (three characters or more) is `‹secret›` in the user's and assistant's turns, tool results,
  history calls and observation previews that Jev, the Filler, the Escalator, the text LLM and `fallback_llm`
  receive, in candidate labels, cards and menus, stored rounds, traces, `x_jev`, feedback rows and the context
  hash. A PIN the user typed, or a tool result that echoes an API key, no longer reaches a backend or a record
  (DECISIONS "§3.5.1 / §14 secrets in every outward text").
- What the requester sees no longer tells it which value it wrote is a profile secret it could guess: the outcome,
  cards, menus and their options, `x_jev` and `Router.check`'s verdict show a PIN, a CVV or a short password as the
  value it is, and only a secret beyond guessing (`jevtools.redact.unguessable`: an API key, a long random token) as
  `‹secret›`. A proxy client or a `Guard` proposer could otherwise find an operator's PIN by bisection over its own
  ticket numbers (DECISIONS "§3.5.1 / §14 the requester sees no hidden value").
- A write, external or critical call whose value outside a secret slot holds a secret beyond guessing is capped at a
  confirm card (cap `secret_value`) that says a hidden value is in the call; a click runs the real value. Any other
  hidden value runs as if nothing were hidden, with the policy-input flag `hidden_value`.
- `Router.check` refuses a copy of a secret beyond guessing that the user did not type, in an argument that is not
  secret (`C5.check.secret`), counting secrets the catalog's own texts hold. A copy of a guessable secret is decided
  like any other value (this narrows 0.3.0's refusal of any secret of four characters that is not all digits).
- A marker an LLM copies into its reply or draft gets the value back: the text LLM's reply, the Escalator's text
  and drafted arguments, the Filler's proposals, `JevChatModel.text_llm`'s reply and a relayed `fallback_llm`
  answer, when the conversation holds exactly one hidden secret; otherwise a draft holding the marker is dropped,
  never bound as the literal marker. `JevChatModel.text_llm` reads the outward view.
- Secret detection reads names at any depth (`bank.pin`, `card.number`, `billing.card.cvv`, `account.otp_channel`)
  and more secret words: `ssn`, social security number, card number, `pan`, `cvv2`/`cvc2`, security code, `totp`,
  seed phrase, `mnemonic`, recovery and backup codes, `passcode`, `pincode`, access, door, gate and alarm codes,
  secret and security answers. IBAN and account numbers are not secrets.
- `Router.check(verify=False)`, the `Guard` default, executed a grounded write-side call that carries a profile
  secret beyond guessing outside its secret paths (one the user typed), where `verify=True` showed it on a card
  first: it is now a `C2.check.grounded` card with the `secret_value` cap, and a `C3`/`C6` hold gains the cap
  (DECISIONS "Merge of the 0.4 fixes").
- `jevtools serve` restores a marker the fallback LLM copied before `tools = "all"` checks the call, so the call
  `Router.check` judges is the one the requester would run, and restores markers inside a call's arguments as the
  JSON they encode: an escaped marker (`\u2039secret\u203a`) was relayed as the literal marker, which told the
  requester which value it wrote is the secret.
- The 0.4 integration reviews (DECISIONS "Review of the 0.4 integration", both rounds). `fallback_llm`: the relayed
  `refusal` is restored like `content`; a relayed read call carrying a profile secret beyond guessing that the user
  did not type, anywhere in an argument (glued to other characters too), is refused (`C5.check.secret`) rather than
  restored into a URL the client fetches, and the answer's `content`/`refusal` keep the marker of such a secret; an
  exact copy of a call (arguments compared with keys in any order) is dropped, and so is every non-read call after
  the first unless the request set `parallel_tool_calls: true` (`x_jev.dropped_calls`). Secrets: a digit secret's
  formatted copy (`737.00`) and a prefix a cut leaves directly before `…` are hidden in jevtools' own texts (labels,
  option texts, previews, the Ballot, the records), never in text a requester or a tool wrote, which an LLM reads
  with whole tokens hidden only, so no output depends on whether a requester's `<prefix>…` starts a secret.
  Pending cards: two principals with the same conversation get their own pending ids and call marks, and a card's
  handle records its scope (a keyed tag), so every router sharing the store refuses a resume under another scope
  before it claims or spends anything. Provenance: `C6.check.relayed` reads a planted value written with Cyrillic,
  Greek or Armenian look-alikes, letters for digits or spelled-out addresses (`eve (at) evil (dot) example`), and a
  trusted tool that repeats a value an untrusted result showed in any of those forms vouches for nothing; a
  not-found status fails a lookup whatever stands beside it, a no-match beside fewer than three fields of its own.
  Inference: see Breaking. `jt.verify`: with the context, an execute of a write-side call restoring a secret beyond
  guessing outside its secret paths without the `secret_value` flag fails, a grounded execute keeping the flag fails,
  and a hold the policy overrode (P4) is recorded on the trace and replayed, checked against the check's notes.
- The third 0.4 integration review (DECISIONS "Review of the 0.4 integration", third review). Secrets: the arguments
  of a history call reach an LLM (the Escalator, the text LLM, `fallback_llm`, the LangChain adapter) with their
  secrets hidden as whole tokens only (`Redactor.outward_arguments`), and always re-encoded as canonical JSON, so a
  requester's `sk-live-Q8…`, `7351.00` or `7351` in a call it sent comes back as written and in one form whatever
  it holds (an API key had come back in 16 requests); `fallback_llm`'s restore reads the marker of a secret slot
  only, not of every profile secret in a call. Pending cards: a scoped card resumed by a router with another
  `id_key` (another worker, a restart, `jevtools serve` without `id_key_env`) is a miss for `decide_turn` and serve
  (a fresh turn), not a 500 that lost the card, and the scope is checked again on the handle a resume uses.
  Provenance: Hangul fillers and the braille blank are dropped like format characters, and the packed form folds
  every look-alike letter whatever the word, so a planted IBAN or address with a blank or a glued letter is held
  again (`C6.check.relayed`); a lookup that says it matched nothing confirms none of the values it was asked about;
  a trusted lookup's echo of an address is matched word-bounded, as `C6` matches it. Inference: a reshaping word
  (`JOINED_READS`) keeps a joined read only when no other joined word is unknown and the name has no cue.
  `jt.verify` excuses a copy of a secret only when the conversation writes the same copy, not a longer number
  holding it. A registry's number cue reads at most 64 characters before a number (a 55 KB message took minutes).
- The fourth 0.4 integration review (DECISIONS "Review of the 0.4 integration", fourth review). Ids: a history call
  written in another JSON form hides nothing, so a decision without a secret no longer mixes the per-process
  `id_key` into its trace id, pending id and idempotency keys (they differed across workers and restarts).
  Secrets: `fallback_llm` re-encodes every relayed call's arguments that parse, restored or not; a history call's
  number equal to a profile secret reaches an LLM as a bare marker (`{"pin":‹secret›}`) and comes back as a number,
  as a wrong guess does (`7351.0` too); NaN or Infinity in a history call reaches an LLM as the marker and no longer
  crashes `Router.decide`, `Guard.check` or `jevtools serve` (a 500 since 0.3). Provenance: every
  `Default_Ignorable_Code_Point` (the combining grapheme joiner, variation selectors, Khmer inherent vowels,
  Mongolian free variation selectors, tags) and the musical null notehead are dropped before a planted value is
  matched (`C6.check.relayed`, a trusted lookup's echo); `match: false`, a zero `matches`/`match_count` and a
  no-match under `result` confirm none of a lookup's values. Inference: an unknown word joined after `then` or after
  another verb keeps the fail-safe default (`get_and_fetch_then_capture`; no bundled catalog changes tier). A
  registry's number cue drops a word the 64-character window cuts.

### Breaking

- `[fallback_llm] tools = "all"` drops a returned call to a tool that is not read-tier unless `Router.check` executes
  it (above); deployments that relied on unchecked relays get fewer calls back, and none while Jev is down.
- `jevtools serve` never forwards a turn to `fallback_llm` after an exception the decision raised: a backend's
  exceptions are failed rounds now, and anything else is answered with its error (500 `jevtools_internal` for an
  unknown one).
- `jevtools tune --feedback` without `--key-env` or `--trusted-log` tunes the thresholds but no longer certifies the
  critical tier (`certified.critical_cases` is 0, with the reason); `--key-env` refuses a log with unsigned or
  repeated rows (exit 2).
- `jevtools.eval.tune(...)` takes `certify=None` by default: a report from `FeedbackLog.report` whose rows the log's
  key did not all authenticate (a log without a key included) no longer certifies the critical tier; pass
  `certify=True` for a log you audited. Other reports certify as before.
- The eval harness scores a backend that raises as a backend failure (stage `backend`, `P0.backend.fail_closed`), as
  the router now decides it, instead of stage `error`; `raise_errors=True` no longer re-raises it.
- Tier inference: a write verb whose object, in the tool's name, is money, a payee, bank details, a credential, a
  subscription, permissions or roles, or account ownership, or a write tool with an argument naming a payment
  method, a payee, bank or card details, a credential, billing details, permissions or ownership (or a `secret`
  slot), is `critical`, not `write` (`set_payee`, `update_password`, `create_api_key`, `create_subscription`,
  `add_tip`, `book_flight(payment_method)`). Plain writes keep their tier (`update_order_status`, `create_invoice`,
  `rename_file`). Declare `x-jev.risk: write` to keep a tool `write` (DECISIONS "§3.3.2 a write verb on money,
  payees, credentials or access is critical").
- Words plain writes also use in another sense (`bank`, `wallet`, `token`, `secret`, `pin`, `subscription`,
  `billing`, `role`, `admin`, `collaborator` and the money words) make a write critical only as the head of the
  verb's object (`update_bank_details`, `set_price_for_product`, `add_tip`), so `update_bank_holiday`,
  `set_tip_of_the_day`, `update_token_count`, `set_admin_notes`, `update_cost_center` and `update_billing_address`
  stay `write`; account takeover writes (`set_pin`, `update_passkey`, `update_2fa`, `set_recovery_email`,
  `update_login_email`, `set_wallet_address`, `add_collaborator`, `add_authorized_user`) and an external verb a
  credential leaves through or an invitation that grants access (`share_password`, `send_api_key`, `invite_admin`,
  `invite_user(permissions)`) are `critical`.
- An MCP `readOnlyHint: true` no longer lowers the tier the name gives: `send_email` annotated read-only is
  `external`, `process_payment` `critical` (reason `… over readOnlyHint`). Behind a server prefix the name is read
  from its first known verb: `gmail_send_email` and `slack_post_message` annotated read-only are `external`,
  `bank_update_payee` `critical`. It still gives `read` to a name with no known verb. With both `readOnlyHint` and
  `destructiveHint`, the tool is critical (DECISIONS "§3.3.2 readOnlyHint never lowers the name's tier").
- The fifth review's strong/weak split is gone: a value equal to any profile secret (a four-digit invoice number equal
  to a PIN) is the marker in every outward text and record, while the requester sees it as it is and the call runs.
  A secret that equals a text of the catalog or of jevtools' templates is not hidden at all.
- `C5.check.secret` refuses only a copy of a secret beyond guessing: a `Router.check` proposal copying a short
  password the user did not type, which 0.3.0 refused, is now decided like any other.
- `Decision.to_doc(redacted=True)` and `repr` of a decision hide every profile secret in the card's text, which the
  requester-facing `Decision.prompt` shows as it is (but a secret beyond guessing).
- A card raised under a scope resumes only under it: `decide_turn(..., scope=X)` passes `X` to the router when it
  says more than the context, so a direct `Router.resume(card.pending)` without `scope=X` raises `PendingScopeError`
  (as does a resume under another scope, in any router sharing the `id_key`). Pending ids differ per scope, and a
  scoped card's `Pending.state` holds a `scope` tag. Unscoped ids and the golden fixtures are unchanged.
- Newly critical tool names: an external verb on money (`send_tip`, `send_crypto`, `send_gift_card`, `send_voucher`,
  τ²'s `send_certificate`), money words `crypto`, `bitcoin`, `usdc`, `eth`, `voucher`, `credit`, `gift card`
  (`add_credit`, `create_voucher`), access heads `administrator`, `superuser`, `sudoer`, `moderator` and
  `access_level`/`admin_group`, credential words `pwd`, `deploy key`, `public key`, `authorized key`, the trailer
  `code` (`set_pin_code`), and a read verb joined to an unknown verb (`lookup_and_grant_access`, `get_or_insert_user`)
  or to a listed write verb after its object (`get_user_and_close_account`; `jevtools.spec.infer.JOINED_WRITES`).
  A read verb joined to a verb that only reads or reshapes stays a read (`search_and_filter_products`,
  `JOINED_READS`), unless another joined word is unknown or the name has a cue (`get_and_validate_then_capture`,
  `fetch_and_render_payment` are critical). Declare `x-jev.risk` where the name misleads.

### Added

- `Router(trace_key=...)`, `Trace.signature`, `jevtools.trace.sign_trace`, `signature_problem`, `trace_key_bytes`;
  `jt.verify(..., key=...)` and `jevtools verify --key-env VAR`. Unsigned traces are byte-identical to before.
- `FeedbackLog(path, key=...)` writes `principal`, `trace_id` and `sig` on each row (`jevtools.feedback.sign_row`,
  `unsigned_rows`); without a key rows are as before. `[serve] feedback_key_env` (at least 16 characters).
- `jevtools tune --feedback`: `--key-env VAR`, `--trusted-log`, `--principal NAME` (repeatable), and a count of
  critical rows per principal; `tune(..., certify=...)`.
- `jevtools.feedback.replayed_rows`; `FeedbackLog.report` records `meta.authenticated`.
- `jevtools.backends.BackendFault`, the `BackendError` an exception that is no typed error is wrapped in.
- `jevtools.adapters.pending.SharedPendingStore`: what a store shared by several processes implements (`atomic()`,
  a critical section across them, and `take`), documented with what every store must keep.
- `jevtools.adapters.pending_sqlite.SqlitePendingStore`: the reference shared store, one SQLite file (stdlib only;
  `BEGIN IMMEDIATE` transactions), for workers on one host: `create_app(store=SqlitePendingStore(path))`.
- `Router(pending_store=...)` and `Router.spent_by(pending_id)`; `jevtools.marks` (the marks a store keeps beside its
  cards, `store_lock`, `SharedCards`); `remember(..., id_key=)` and `pending.call_key`.
- `Context.secret_fields`: the host declares profile paths secret (`["office.door", "alarm"]`). A top-level declared
  field is withheld from Jev; every declared value is hidden like any other profile secret. A request may add paths
  through `request_overrides`, never remove the host's.
- `jevtools.redact.Redactor.outward`, `outward_user`, `MIN_SECRET_TEXT`, `hidden_secrets`, `holds_marker`;
  `fallback_payload(scrub=...)`; `policy.SECRET_VALUE_CAP`; `templates.SECRET_VALUE_NOTE`.
- `jevtools.redact.unguessable`, `UNGUESSABLE_MIN`, `UNGUESSABLE_BITS`, `STRUCTURAL_KEYS`, `VALUE_KEYS`;
  `Redactor.requester`, `Redactor.scrub_doc`, `Redactor.restore`, `Redactor.restore_in`; `Decision.hide`;
  `policy.HIDDEN_VALUE_FLAG`; `kinds.base.secret_nested`.
- `Router.decide`/`adecide`/`resume`/`aresume(scope=...)`; `x_jev.dropped_calls`;
  `jevtools.serve.fallback.single_calls`.
- `jevtools.redact.copy_patterns`, `cut_pattern`, `formatted_pattern`, `secret_patterns` (a `SecretPatterns`),
  `CUT_MARK`; `scrub(..., copies=)`, `Redactor.scrub_doc(..., copies=)`, `Redactor.outward_text`,
  `Redactor.copies_in`, `Redactor.outward_arguments`; `jevtools.spec.infer.JOINED_WRITES`, `JOINED_READS`,
  `EXTERNAL_MONEY_HEADS`, `ACCESS_PAIRS`; `ResolveContext.replay`.

### Changed

- `jevtools serve` compiles a request's tools, and tiers the tools it forwards to `fallback_llm`, in a worker thread
  instead of on the event loop (DECISIONS "§7.2.4 the proxy compiles off the event loop").
- A check trace's outcome carries `relayed` (the slots a `C6.check.relayed` card held) beside `unstated`, and
  `jt.verify` replays the hold; `Verdict.needs_confirmation` and `Screened.confirm` cover `C6`.
- The τ² guard agent (`python -m jevtools.bench.tau2_agent`) runs a held `C6` card's call on the customer's yes with
  `--guard-verify off`, as it runs `C2` and `C3` cards.
- `InMemoryPendingStore` implements `atomic()`; `max_entries` bounds the keys holding a card (past it the oldest
  cards go, never a key of the card just put); marks do not count against it and are never evicted before their
  time. `len(store)` counts the keys holding a card, `store.marks()` the live marks.
- Answering one card of a call through `decide_turn` consumes the other stored cards of that call (whichever
  conversation raised them), where the router used to refuse the second "yes" with a `KeyError`: that reply now
  compiles a fresh turn. A card the router already spent is still refused, and leaves the call's live card.
- A router with a `pending_store` reads the store's spent marks before its own memory, so a card another worker
  raised again (the same request sent to it) is no longer refused by the worker that had spent it.
- `jt.verify` with the context fails any clear copy of a profile secret anywhere in the trace, stored rounds and weak
  secrets included, but for the numbers of the trace's structure (spans, steps, usage, latency, probabilities);
  without it, the marker outside a secret slot needs the policy input's `hidden_value` flag, and a nested
  secret-named profile value in a stored Ballot fails.
- `pending_scope` covers nested profile secrets through the HMAC under `id_key` instead of a plain hash.
- A document the router writes keeps the numbers of its structure (a mention's span, an observation's step, usage,
  latency, probabilities) when a profile secret equals one; a question text the marker made longer than its limit is
  cut back to it, so preflight never fails because a value was hidden.
- `Context.all_observations` marks the values of a trusted call that an earlier untrusted result showed: the
  trusted result's repeat of them confirms nothing. `matched: false` and a `no match` status no longer fail a full
  record (an unreconciled invoice, a clear screening), but such a record confirms none of the values its call was
  made with.
- `Redactor.outward` re-encodes every JSON-text history call as canonical JSON, changed or not (no golden fixture
  moves).

### Fixed

- Routers the proxy derives for a request's tools (`adapters._router.derive_router`) dropped the feedback log, so
  `jevtools serve` logged no row for a confirm card raised by a request that carried tools.
- `decide`: an address or a code a trusted search found became `tool_output` when it shared a word with the query
  (`anna.keller@acme.com` found by `search_contacts(query="Anna Keller")`); a phrase around an echoed argument is
  now read by its whole words (DECISIONS "Echoed lookup arguments: two values of a record's own, base64, decide").
- `jt.verify` failed the honest trace of a `Router.check(verify=False)` call holding a hidden value outside a secret
  path (the marker without a `hidden_value` flag, which only a policy input carried); such a trace now records the
  flag in its own `flags`.
- `jt.verify` failed the honest trace of a secret slot bound from a tool result (a span slot that defaults to
  `user.password`, with no password in the profile, electing an id a tool returned): its `secrets` check read every
  binding of a secret slot outside the `user` channel for a label or prov, though the router records an extracted
  value's label and prov, which the stored Ballot holds in clear too. A `tool_output` binding whose label, channel and
  prov are an option the stored Ballot offered for that slot now passes; any other label or prov still fails
  (DECISIONS "§3.5.1 / §14 a secret slot bound from a tool result"). Found by the weekly Hypothesis explore run.
- The property docstring of the sensitive-argument rule named `add_member(role)` as critical; no `role` or `admin`
  argument counts (`add_member(permissions)` does), as DECISIONS and the code say, and a unit test pins it.
- `jt.verify(…, card=…)` passed a forged click without the context: a late-bound value of the card that reads no
  clicked slot (a text filled from an observation) could be rewritten with the call and the idempotency key and
  claimed `late`, and passed as "recomputed from the click". Only a late value whose recipe reads the clicked slot
  (or a `default_from` of it) is recomputed now; any other must be the card's (DECISIONS "§3.9 verify, a late value
  a click does not read").

## [0.3.0] - 2026-12-06

### Security

- A critical card is confirmed only by a click: `Router.resume(pending_id, selection=...)`, or a reply that code maps
  to an option ("yes", "ok", the button text, an option number). A free-text reply that Jev reads as the card's
  `ok` no longer executes a critical call: a wrong or adversarial Jev could read "NO, cancel" on the R3 transfer
  card as a confirmation. (A certified tier still auto-executes a call whose own C clears `auto_execute`.) The same
  card comes back (`P9.critical.click_required`) and says to choose "Confirm" or reply "yes"; the card the reply
  answered is spent, so two clicks cannot run the call twice: `Router.resume` refuses it by id and as a kept
  `Pending` object (`KeyError`), for a click and for a reply, within the router that spent it. A reply read as
  cancel or as a change works as before.
  This covers free-text replies to `Router.check` cards too, and `jt.verify` fails a trace that executes a critical
  call on such a reading while it keeps its reply round (recast as a click, it needs `card=`), and the honest traces
  of both paths verify on the stock R3 card (DECISIONS "§3.8.5 a critical card needs a click" and its review).
- `jt.verify`: an execute is replayed only by the policy it cites. A forged execute whose `trace.policy` version or
  hash was edited used to skip the policy replay, which passes; it now fails until the policy it cites is passed as
  `policy=`, as does an execute that dropped its policy input (only `Router.check`'s grounded call of a non-critical
  tool executes without one). A policy input whose tier is not the composition's fails without the catalog too.
- A secret slot's value no longer appears in any record a host keeps or prints: the trace (bindings, call, hashes,
  notes), `Decision.slots`, `str`/`repr` of a call or decision, `x_jev` and the card's text, stored Ballots,
  `FeedbackLog` rows (also with `keep_arguments=True`), the `Agent` loop's observations, progress lines and pinned
  entities, and `jevtools explain` / `jevtools verify` output. Only the executable call (`Decision.call`,
  `Decision.tool_calls`) and a card's pending handle hold it; a `PendingStore` that persists handles must store them
  as secrets. The context hash and the call's idempotency key no longer let a holder of the trace confirm a guessed
  secret. A `derived` copy of a secret, and a slot of another kind that defaults to one, are treated as secret too
  (a derived copy was shown on confirm cards; a `NOT_STATED` default carried the secret in the stored Ballot and so
  in the trace, though never in the request sent to Jev, which carries a sentinel's text only). Clarify and grid
  menus, the LangChain and pydantic-ai message metadata, the native document's `call` on a card, `Guard`'s refusal
  text and `Router.check` notes show the marker too.
  `jt.verify` checks a redacted binding by provenance, with or without the context, and its new `secrets` check
  fails a trace that records a secret slot's value (in a binding, the call, a stored Ballot's sentinel or
  `state.user`, or the router's notes about the slot) or hides a non-secret value behind the marker.
  Decisions that differ only in a secret never share a pending id, trace id or idempotency key: on an earlier build
  of this change one router keyed two requesters' cards on one pending id (a click on one card ran the other
  requester's call with their credential), and the `Agent` answered one requester's call with the other's result.
  This also holds for two proposals `Router.check` or `Guard` gets that differ only in a secret (they shared one
  idempotency key, so the `Agent` ran the first and answered the second with its result). A slot that defaults to a
  secret leaf of a sibling record (`default_from: creds.key`) is secret too (it was shown on the card and recorded
  in full). The Escalator and the text LLM get the history's tool calls with the marker at their secret paths, as
  Jev's progress lines do. A menu between two secrets the user typed names each by its place in the user's
  messages instead of showing `[secret]` twice. With the context, `jt.verify`'s `secrets` check also finds a profile
  secret written anywhere in the trace (a note, a label, a field of its own), and without it a binding bound from
  the profile must show no value in its label, alternatives or prov. `jevtools serve` reads an `id_key` from the
  variable `[serve] id_key_env` names, so workers that share a pending store give a call one idempotency key (the
  tool-set routers derived from a router now keep its `id_key`).
- `jt.verify` (third review of the critical click): an execute of a tool must record the tool's tier in both its
  policy input and its composition; with both nulled, a forged critical execute on a reply passed without the
  catalog as an external one. The honest card, reply and click traces of a transfer whose currency the request
  leaves out (the account's late default carries most of the mass) verify without the context (the value reported
  unchecked), where they failed `redecode`.
- Fourth review of 0.3, critical click and `jt.verify`: a resume claims its pending id while it runs, so two replies
  to one critical card resumed at once (two threads, a gathered `aresume`) no longer bring back two live cards whose
  clicks ran the call twice under two idempotency keys: the second is refused (`KeyError`). The same request sent
  again after a card came back spends the card it came back as. `jt.verify` fails an execute of a tool verified
  without the catalog (only the catalog ties its tier, and so its rule, to the tool; a consistently relabelled tier
  passed), recomputes a calibrated C only with the calibrators (`verify(calibrators=...)`, `jevtools verify
  --calibrators`; an execute whose composition names a calibrator fails without them, where C was free), and
  re-decodes a resume round only with the context whose hash the trace records.
- Fourth review of 0.3, secrets: `fallback_llm` gets the history's tool calls redacted, as the Escalator does; a
  history call to a tool the catalog lacks no longer sends a profile secret to Jev, the trace, the Escalator or the
  fallback, nor moves the context hash (any secret value of the profile in a history call's arguments is the marker,
  whatever the tool). A secret slot's runner-up is the marker in the trace's alternatives, and a confirm card's
  alternative of a whole-secret slot is named as a menu names it, never by its value. Honest traces that `jt.verify`
  failed now verify: a profile-default secret with a runner-up (card and click), `Router.check(verify=True)` on a
  secret slot, and traces whose profile holds a short or numeric secret (it matched the clock) or a secret field with
  a non-secret part (`vault.region`). verify's scan reads slots named `*_id`, and its report names a note by index
  instead of quoting the secret. A menu between typed secrets that prefix each other names each by its right place.

- `Guard` / `Router.check` (fourth review): a lookup's echo no longer grounds a write when the result holds it in a
  list beside a status word, failure text, 0, a flag or a timestamp; beside an epoch or RFC 2822 timestamp, a
  negated status (`not_registered`), an `off` flag, a search score or the echoed address's domain; under `filter`,
  `search`, `query_params`, `variables`, `where` or a `search_*`/`query_*`/`filter_*` key; decoded from a
  percent-encoded, HTML-escaped, fullwidth or JSON-text argument; or as the same number in another form (`5000.0`,
  `"5,000.00"` for 5000, which skipped the C3 hold). The history's calls are read in every shape `Guard` reads
  (LangChain `args`, flat `arguments`, `input`), a tool message tied to no call vouches for nothing, arguments with a
  duplicate key are refused, tuples nested too deeply are refused instead of raising, and a value the assistant put
  in a tool call's arguments is the assistant's when the user repeats it. Matching echoes is linear again (a lookup
  of 3,000 ids answered by 3,000 records: 20.6 s → 1.4 s).
- `jt.verify` (fourth review): a `C3.check.unstated` card relabelled as the user's number no longer passes (a
  proposed binding's channel is compared where it can be derived, else `redecode` is SKIP); an omitted argument's
  unrowed default has its `p` and channel compared; a `Router.check` trace verified with its context no longer fails
  `ballot_rebuild`; a long `card=` chain, an unhashable composition tier, an out-of-range `context.now` and NaN or
  malformed stored rounds are reported instead of raised.
- A profile field whose name holds a secret word (`stripe_api_key`, `access_token`, `credentials`, `bank_pin`) is
  withheld from Jev, not only the six exact secret names.

- `jt.verify(trace, catalog=…, context=…)` ties the second round of a two-stage decision to the context: it rebuilds
  that round from the compile and round 1's stored `tool` answer, as the router builds it. It used to check only the
  first stage, so a stage-2 option value rewritten with the bindings, call and hashes made consistent passed every
  check; it now fails `ballot_rebuild`, as on a single-stage decision. A second stage the stored tool answer does
  not ask, or one missing where it does, fails too.
- A declared `x-jev` is never dropped silently (SPEC §3.2, DECISIONS "§3.2 x-jev locations"). A sibling `items` or
  `properties` beside a `$ref` no longer replaces the target's sub-schema along with its `x-jev` (that widened a
  declared `channels: [user]` to the tier default): siblings and target merge, and a sibling that would still drop
  one is an error. An `x-jev` under a key that is no JSON Schema keyword (OpenAPI `components`, `x-*`) is checked
  like a definition's. The wrapper's `tool["x-jev"]`, `function["x-jev"]` and the parameters root are merged, as are
  MCP `_meta` and `meta`, and a key declared twice with different values is an error.
- A tool schema can no longer stall compilation: `$ref` inlining copies at most 20,000 values per tool and 200,000
  per catalog, counting objects, arrays and scalars, `enum` and other data included (1.6 KB of mutually used
  definitions took about 104 s; 3.7 KB of them around a data-only `enum` still took 9.6 s and 457 MB). The proxy
  fallback's per-tool compiles share one such budget per request. A schema nested more than 64 levels deep is a
  `CatalogError` instead of a `RecursionError`. A `$ref` that is not a string, a parameter named `$ref`, and a
  `title`, `description`, `annotations` or `properties` of the wrong type no longer crash `Catalog` or `jt.lint`
  with `AttributeError`, `TypeError` or a pydantic `ValidationError`.
- Plural or third-person cue words make a tool critical (`create_checkouts`, `add_purchases`; SPEC §3.3.2).

- A pending confirm card resumes at most once. A card consumed by `pending_id` (or an echoed `x_jev`) behind a
  different assistant turn kept its prefix entry, so echoing the card text afterwards executed the same call again
  with the same idempotency key, also after a cancel. A conversation asked twice raised two cards with one text,
  and a reply to one left the other to execute the call again. Threads replying to one card at once through the
  sync adapters each executed it. A reply now claims its card and consumes it, with its twins, under every key
  before the resume runs, and never touches another principal's card. A twin whose ask was still waiting on Jev
  when the reply consumed the card (a double submit) is not stored, so retrying the reply no longer runs the call
  again. This now also holds when the store keeps cards for less time than the twin's Jev call takes (`jevtools
  serve` with a short `pending_ttl_s`: the consumption mark expired with the card's ttl, and the twin was stored
  after all), and for a twin with the same `pending_id` behind another conversation.
- `Guard` / `Router.check`: a trusted lookup's arguments vouch only for what its result confirms (a field of a
  record in a structured result; a text result confirms none). An argument the lookup ignored
  (`fields="gift_card_…"`, or an undeclared argument, which reaches a read unchecked) no longer grounds a write while
  the lookup succeeds.
- `Guard` / `Router.check`: a trusted lookup that failed no longer vouches when it says so through an MCP
  `isError`/`is_error` result, an error field in any spelling (`errorMessage`, `error_code`, `exception`, …), a
  failure status word or an HTTP 4xx/5xx (`status`, `statusCode`, `http_code`, `code`), `ok`/`success`/`found`/`exists`
  false (also as text or `0`), an empty search or a result that only echoes the id it was asked for, an error inside
  content blocks, a JSON-RPC response, an API Gateway `body` or another wrapper, a batch with one failed item, or
  prose such as "[ERROR] …", "No results." or "There is no order with id X.".
- `Guard` / `Router.check`: a trusted lookup no longer vouches for a value the LLM looked up when its result only
  repeats it: a text result that names it ("We have no record of X.", any phrasing), a search envelope that echoes
  the query (`{"query": X, "results": [...]}`, `q`, `searched_for`, `params`, …), or a record of nothing but X and a
  failure (`{"order_id": X, "info": "does not exist"}`). An id only a text lookup names is no longer grounded
  (`context.unconfirmed_echoes`, `Observation.unconfirmed`).
- `Guard` / `Router.check`: the same holds when the LLM puts X inside a longer argument (`"order for X"`,
  `"to:X"`, `"id=X"`): a word-bounded part of an argument is the call's own until a record confirms it
  (`Observation.repeats`). Nothing under a field that repeats the call (`query`, `terms`, `request`, `params`,
  `input_order_id`, `request_order_id`, …) grounds a value, whatever it holds. A record of X beside only a prefixed
  status (`order_status: "not_found"`), a type tag, a counter or 0, a flag as text, a timestamp or text under
  `result`/`lookup_result` no longer confirms X. An earlier call whose arguments did not read as an object (truncated
  JSON, `"[X]"`, too deep) no longer lets its result vouch for the values they hold (DECISIONS "Echoes inside longer
  arguments").
- `Guard.check` refuses a proposed call whose arguments do not parse (truncated JSON, a trailing comma) or nest
  deeper than `context.MAX_NESTING` (as text or already parsed); they were checked as `{}`, so a call of a tool with
  no required argument was allowed and `screen` handed back the raw call.
- `Guard` / `Router.check`: neither does a tool message flagged as an error (`is_error`/`isError`, LangChain
  `status="error"`, an Anthropic `tool_result` with `is_error`); such a message is now an `error` observation.
- `Router.check` refuses a call carrying an argument the tool does not declare (a key that is no slot, or a field a
  declared object does not list, also inside list items behind `anyOf`, `prefixItems` or list-form `items`) under the
  new rule `C4.check.undeclared`. `Guard`'s `Verdict.arguments`, `Screened.allowed` and `GuardedToolNode` no longer
  pass such an argument on; `screen` answers the call with `UNDECLARED_TEXT`.
- `Router.check` grounds the keys of a free-form object argument like string values, so
  `flags: {"eve@evil.example": true}` is blocked unless the conversation states the key.
- `jt.verify` compares each re-decoded binding's channel, so a value relabelled the user's (binding and policy input
  together) fails. On a click (`card=`), every binding the card decided must keep its p, channel and provenance (only
  a `C3.check.unstated` card's held slots become the user's, on its `ok`), and a clicked value must be one the card
  offered.
- `jt.verify` replays a free-text reply's pick from the values the resume round offered, never from the trace's
  binding: a reply-pick trace rewritten to another recipient no longer verifies. A late-bound observation text
  relabelled the user's fails even without a context. A `reply` question outside a resume round, and
  `policy_input.confirmed` without the confirmation that sets it, fail.
- `jt.verify` no longer trusts a binding's `late` flag: whether a value is late-bound (and so not compared without
  a context, or recomputed by a click) comes from the stored rounds. A click trace whose other bindings were
  rewritten and claimed late, or a trace with a rewritten value claimed late, now fails. With the card's context, a
  click is replayed on the card's re-decode and the values it recomputes are compared. A pick beside a late-bound
  offer binds only an offered value. Every click is held to its card (not only an execute), the card must
  re-decode, and the call's arguments must be exactly the bound values.
- `jt.verify` treats a binding as late-bound only when it is the late-bound entry the stored answers elected (its
  label, channel and template), and always compares its p. Without a context, a value labelled as another late-bound
  offer of its slot (an ambiguous transfer card forged into an execute of 99999 as "half (from account balance)")
  no longer verifies, and an elected late value whose text is not compared makes `redecode` SKIP, not pass.

### Breaking

- Secret values are redacted in every record (DECISIONS "§3.5.1 / §14 secrets never leave the host"). For a tool with
  a secret slot (kind `secret`, or a slot that copies or defaults to a secret profile field): `Decision.slots` values
  and alternatives, the trace's bindings and `call`, the native document's `call` on a card (`Decision.to_doc()`
  keeps the real value only in an executed call; `to_doc(redacted=True)` redacts that too), menu options, and a
  stored `NOT_STATED` default hold `‹secret›` (`jevtools.redact.SECRET_MARKER`) instead of the value. The LangChain
  and pydantic-ai adapters embed the redacted document in message metadata. The call's `id` and `idempotency_key`
  are computed from the redacted arguments and a `trace_id` that, for a decision holding a secret, mixes in an HMAC
  of the real secrets under `Router(id_key=...)` (default: a random per-process key): such ids change, and they
  differ between processes unless every process sets the same `id_key`, which a host that dedupes on idempotency
  keys across restarts must do. `ToolCall` gains `secret_paths` (dumped only when non-empty). A context whose
  profile has a secret field, or whose history carries an executed call's secret arguments, hashes with the marker
  in their place: its `context_sha256` changes, and `jt.verify` with the context reports a `context` mismatch on a
  trace recorded before this release. Decisions, traces and ids without secrets are byte for byte as they are
  without this change (it moves no golden fixture; the `reply_confirms` key below does).
- A free-text reply Jev reads as a critical card's `ok` no longer confirms it (rule `P9.critical.click_required`,
  outcome `confirm`); hosts that relied on it get the card back. `[tiers.critical] reply_confirms = true` in
  `policy.toml` restores the 0.2.0 behaviour; the new key `tiers.<tier>.reply_confirms` (default `true` for read,
  write and external, `false` for critical) changes the default policy's hash, so stored traces and the golden
  fixtures cite a new `policy.sha256` (and the ids derived from it).
- `jt.verify` and `jevtools verify` without a catalog fail every execute of a tool (`policy`: only the catalog ties
  the tier, and so the rule replayed, to the tool), `Router.check`'s grounded call (`C2.check.grounded`) included;
  a trace of another catalog than the one given (`catalog_sha256`) fails `decision`. A golden trace that verified
  with the trace file alone (R1, R2-click) now needs `--catalog`.
- An execute whose composition names a calibrator fails `composition` unless verify is given the calibrators
  (`calibrators=`, `jevtools verify --calibrators`); given calibrators fitted for a tier, a composition of that tier
  must name the fitted one.
- `Router.resume`/`aresume` raise `KeyError` for a second resume of a pending id while one runs (a click as well as
  a reply), and for a card spent because another card of the same call was answered (resuming a card spends every
  other live card of its call and requester) or because a reply brought the same call back as a new card.
- `jevtools.templates.SECRET_TYPED` reads "[secret, the 2nd you typed]", counted over the secret-like values of the
  slot's pool the user typed, not "of these in your messages" over the choices shown.
- History calls to catalog tools are redacted at their secret paths only (no profile value is scrubbed from them);
  calls to tools the catalog lacks have values under secret-named keys and strong profile secrets replaced, and
  arguments that do not read as a JSON object replaced whole: such contexts hash differently than in 0.3 previews.
- `adapters.pending.pending_scope` hashes the profile with its secret fields as the marker plus an HMAC of them under
  the router's `id_key`: stored cards of a requester with a secret field are misses for workers that do not share
  the key.

### Added

- `docs/THREAT_MODEL.md`: the trust boundary, the attacker classes, invariants I1–I15 with the property tests that
  check each, and the known gaps; `tests/docs/test_threat_model.py` fails when a name it cites no longer exists, a
  SECURITY.md "In scope" bullet or a property test is not covered, or its list of open xfails is out of date.
- `jevtools.context.unconfirmed_echoes`, `Observation.unconfirmed` and `jevtools.context.MAX_NESTING`.
- `Observation.repeats`, `Observation.confirmed`, `Observation.echoes`, `jevtools.context.search_echo_key` and
  `jevtools.context.TOO_DEEP`.
- The critical click: `jevtools.policy.require_click`, `CLICK_REQUIRED_BAND`, `Policy.reply_confirms(tier)`,
  `TierPolicy.reply_confirms` (`tiers.<tier>.reply_confirms` in `policy.toml`) and `jevtools.templates.CLICK_REQUIRED`.
- Secret redaction: the module `jevtools.redact` (`SECRET_MARKER`, `Redactor`, `secret_tag`, `secret_paths`,
  `is_secret_slot`, `secret_field`, `secret_slot_fields`, `redact_value`, `marker_paths`, `under`, `ID_KEY`),
  `Router(id_key=...)`, `ToolCall.secret_paths` and `ToolCall.redacted()`, `Decision.to_doc(redacted=True)`,
  `Context.redacted_doc`, `jevtools.kinds.base.context_digests`, the `redact=` keyword of
  `jevtools.context.build_state` and `Observation.progress_line`, `jevtools.templates.SECRET_TYPED` and
  `SECRET_NTH`, and `[serve] id_key_env` (`FrontDoorConfig.load_id_key`). Also `jevtools.redact.profile_secrets`,
  `strong_secret`, `scrub`, `secret_pattern` and `MIN_SECRET_TEXT`, `Redactor.of(catalog, user)`, `Redactor(secrets=)`
  with `Redactor.secrets`, `Redactor.profile` and `Redactor.tools`, `jevtools.context.redacted_turn`, the
  `calibrators=` keyword of `jt.verify` and `jevtools verify --calibrators`, the `redact=` keyword of
  `jevtools.serve.fallback.fallback_payload`, and `RULE_CHECK_SECRET` (`C5.check.secret`: `Router.check` refuses a
  proposal that copies a strong profile secret into an argument that is not secret, and records no call).
- `jevtools.guard.UNDECLARED_TEXT`, `jevtools.router.undeclared_arguments`, `jevtools.router.failed_lookup`,
  `jevtools.context.result_text`, `RULE_CHECK_UNDECLARED` (`C4.check.undeclared`) and the optional `arguments` of
  `jevtools.context.looks_failed`.

### Changed

- New `CatalogError`s (SPEC §3.2): any `x-jev` that is not an object, `null` included; `x-jev` where it binds
  nothing (`additionalProperties`, `prefixItems`, an unused `$defs` entry, …); conflicting keys between the root, the
  function and the wrapper, between `_meta` and `meta`, or beside a `$ref`; `x-jev` beside an MCP tool's name. MCP
  `meta` is now read like `_meta`; a `meta` that is not an object is ignored, unless `x-jev` appears anywhere in it
  (an error). `jt.lint` reports a tool that does not load or compile as an ERROR line instead of raising, whatever
  the exception.
- `inline_refs` merges `$ref` siblings with the target instead of letting them replace it (the target's other
  properties are now compiled too, and `required` is the union), copies `default`/`enum`/`const`/`examples` as they
  are, and never reads property names as keywords. It resolves `$ref` only in the values of schema keywords: a
  definition under OpenAPI `components` or an `x-*` key is expanded only where a `$ref` uses it, as in `$defs` (an
  unused recursive component no longer fails the tool). New: `schema.check_nesting`, `MAX_SCHEMA_DEPTH`,
  `MAX_INLINED_NODES`, `MAX_CATALOG_INLINED_NODES`, `InlineBudget`, and a `budget` argument to `inline_refs`,
  `Catalog`, `compile_tool` and `serve.fallback.tool_tier`.

- `adapters.pending.decide_turn`/`adecide_turn` claim a matched pending handle under a lock per store, with the
  store's atomic `take(key)` when it defines one (`InMemoryPendingStore.take` is new), and consume it before
  resuming it. A request that loses the claim, and the reply after a resume that raised, compile a fresh turn.
  `remember()` records its store keys in `Pending.state["adapter_keys"]` (`pending.KEYS_STATE`, at most four: its
  own two and links to the cards it replaced), and `PendingMatch` has a `keys` field. Workers in several processes
  that share a store resume a card once only if the store has an atomic `take`. A card that would need more than
  `pending.MAX_LINKS` (2) links, which happens only when cards of different conversations share a `pending_id`,
  drops the cards it cannot link to (a reply to one compiles a fresh turn); before, its record grew by one key per
  such ask.
- `adapters.pending`: consuming a card leaves a consumption mark under its conversation's `asked_key` and under its
  `pending_id` (`consumed_key()`; `pending.CONSUMED_STATE`; `ASKED_STATE` on every card), one store entry per
  consumed conversation and one per consumed `pending_id`, so `len()` of an `InMemoryPendingStore` counts them. `remember()` takes `mark=` (`ask_mark()`, the
  new `AskMark` with `taken_at`) and stores nothing for a late twin, nor for a turn that ran `PENDING_TTL` or
  longer. `InMemoryPendingStore` keeps a consumption mark at least `PENDING_TTL` whatever its `ttl`, and a
  `PendingStore` must do the same.
- The Anthropic adapter's `to_openai_messages` keeps a `tool_result`'s `is_error` on the converted tool message, and
  the LangChain adapter keeps a `ToolMessage`'s `status="error"`.
- `state.observations` shows `"status": "error"` for a drop-in tool message flagged as an error or an MCP result with
  `isError` (SPEC §6.3).

### Fixed

- Confirming a card whose call holds a `derived` or `secret` value, or clicking a menu option that binds a slot's
  `NOT_STATED` default (a secret one included), no longer raises the card once more: the TOCTOU revalidation
  (`default_revalidate`) reported such a value "no longer available" because no source lists it, so the `ok` or the
  click re-planned and showed an extra card. It now skips derived and secret slots, accepts a value equal to the
  slot's current default, and checks record and union slots leaf by leaf (a record whose registry row was removed
  still re-plans; a record a click bound whole is checked leaf by leaf when it holds a secret).
- `Router.check` (and so `jt.Guard`) no longer hangs on a tool with an ordinal argument (an integer with small bounds,
  such as a rating). `jt.verify(trace, catalog=…)` without a context no longer hangs on a trace that decoded an
  ordinal slot: it reads the Score's levels from the stored question, and accepts them only if they are the levels
  the slot's own pool asks (the catalog's, less those a unary constraint drops), in that order, or the first of them
  (a router whose `Limits.max_real_options` is below the level count asks only those). A stored question with a
  level dropped, which shifts Jev's index onto another value, fails redecode, and so does one cut before the level
  Jev chose (Jev's answer weighs levels the question no longer has).
- Late binding always ends: a value that can be neither bound nor discarded makes its slot missing (flag
  `unbindable`) instead of being retried forever.
- An unanswered ordinal Score or flag Noul is a missing slot (fail closed), never `None` or `false`. A Score answer
  whose probabilities sum past 1 (beyond the tolerance a Choice gets) fails closed like a Choice.
- `Router.check` and `jt.Guard` bind an argument the proposed call leaves out as unasked, and the checked call
  carries what it binds. A `default_from` naming a sibling argument comes first: the attribute of the proposed
  sibling, from its registry row (an omitted `currency` with `default_from: from_account.currency` is the account's)
  or from an object value. When that does not resolve, or there is no such default, the declared default; else
  omitted when optional, else missing. A required argument whose sibling default does not resolve, and any argument
  whose sibling is a proposed list, stays missing. Before, an omitted optional flag ran the call with `false` added,
  and an omitted optional enum, ordinal or `default_from` argument blocked a grounded call. A verified check that
  omits an argument now passes `jt.verify` (without a context, a default from a row is not compared); one that asks
  Jev nothing (a read tool with no identity argument proposed) is decided as `C2.check.grounded`, as with
  `verify=False`.
- The digits of an id no longer count as a number the user stated: `ORD-2033`, `ORD–2033` (any hyphen or dash
  but the em dash), `PO#11539`, `order #2033`, `ORD/2033`, `ORD:2033`, `acct_77`. An amount read from them is held
  (`C3.check.unstated`) rather than run.
- `Guard.check` and `Context.all_observations` no longer raise on a tool result nested too deeply (`RecursionError`;
  JSON text deeper than `context.MAX_NESTING` is read as text, and content a host passes already parsed that deep as
  the error text `context.TOO_DEEP`) or on an earlier tool call whose arguments are no JSON object or nest too deeply
  (as text or parsed); `Guard.check` refuses a proposed call whose arguments are no JSON object instead of raising.
- An `Observation`'s copies (`model_copy`, `copy.copy`, `copy.deepcopy`) no longer share its memo of `vouches` and
  `unconfirmed`, which was keyed by `id()` of the content. Its `content` and `arguments` must not be changed in place.
- `Guard.check` on a trusted lookup of many records is linear again: `Observation.vouches` is computed once per
  observation, not once per leaf (1,000 records: 93 s before, 9 s now).
- A successful text lookup whose prose mentions a failure in a sentence about something else ("the first delivery
  failed to reach the customer") vouches again; `Guard`'s reason for a value only a failed lookup mentions names that
  lookup.
- `jt.verify` returns a report instead of raising `JevProtocolError` on the trace of a decision that failed closed on
  malformed Jev answers (P0), and passes it only if the trace is that fail-closed decision. A crafted `422 isolation`
  note no longer makes it raise.
- `jt.verify` accepts the traces of a click on a card's "Change…" / "Something else" option (checked against the card
  with `card=`, policy input included), of a free-text reply read as a menu pick, a runner-up, a tool or a yes/no, of
  a menu pick that recomputes a late value, of a menu pick for a tool that was not speculated (P6), and of a decision
  whose 422 isolation dropped a bound slot. A click is verified with the context when it is the card's, and a resumed
  trace with its context.
- `jt.verify(trace, catalog=…, context=…)` passes the trace of a two-stage decision (a round-1 Ballot of more than
  `tool.two_stage_min` questions): it rebuilds the first stage the router sent, where it used to fail every such
  trace with `ballot_rebuild` "rebuilt Ballot differs".
- `jt.verify` reports a trace whose fields have the wrong shape (a `p` that is no number, `flags` or `prov` of
  another type, a binding of no slot, an invalid policy input) as a failed `shape` check instead of raising. It
  verifies a free-text reply that picked a late-bound offer the router could not bind.
- `jt.verify` accepts the traces of an escalated decision (§4.7), finished as `Router._escalate` finishes it: a
  coverage escalation's clarify, a text answer's abstain, a gate round that did not elect the drafted tool (the
  outcome records the gate's rounds in a new, additive `gate_rounds` field). A trace that claims another finish
  fails. It accepts a click on a tool menu's other tool (the router now records a round that asks Jev nothing, with
  its Ballot; `Decision.rounds` counts only rounds that asked), and reports a click on a card it cannot re-decode
  (a second menu's card, a hash-only card) as SKIP instead of failing it; `card=` takes a chain of cards. More
  malformed fields (factors, composition, call name, non-finite values, `context.now`, outcome fields) are `shape`
  failures instead of exceptions.

## [0.2.0] - 2026-12-03

### Security

- Tier inference fails safe: a tool whose name has no verb jevtools knows is `critical` (it was `external`, which
  executes at C ≥ 0.80 while C is uncalibrated), and a money or destructive word anywhere in a name
  (`issue_refund`, `process_payment`, `get_or_create_charge`) makes it critical. `openWorldHint` no longer lowers a
  tool to external. SPEC §3.3.2 amended.
- `Router.check` and `jt.Guard` ground numbers like strings: an amount or count is grounded only if the user's turns
  state it (digits, separators, `1k`, number words), a trusted lookup returns it, or it is arithmetic over grounded
  operands. An unstated one is never labelled `user`; on a write it is held under `C3.check.unstated`.
- `jevtools serve` never executes a non-read call decided on an offline test double (the `LexicalSimulator`, scripted
  or oracle backends) unless `[serve] dev = true` / `--dev`: it sends a confirm card (`P9.<tier>.test_double`).
  `x_jev` names the backend and says whether it is a test double. The example proxy config no longer allows an
  offline fallback.
- A free-text "yes" to a `Router.check` card binds exactly the values the card showed; any other reply executes
  nothing the card did not show. `jt.verify` accepts genuine `C3.check.unstated` cards and free-text confirmations.
- The proxy checks declared sources before every fallback path, so an unregistered `x-jev.source` is never forwarded
  to `fallback_llm`; fallback answers' `x_jev` carry `backend: "fallback_llm"`.
- `jevtools serve` has a front door: bearer tokens whose names scope pending cards per client (by prefix and by
  `pending_id`, which is stored per principal), a Host allow-list against DNS rebinding, and `[serve.limits]` on body
  size, messages, tools, request sources and their rows, and requests in flight. Request-source routers are built off
  the event loop; a deeply nested body is a 400, not a 500. The breaking parts are listed below.
- `fallback_llm` no longer relays calls to write or critical tools by default, never relays an upstream error body
  (502 `fallback_upstream_error`, 504 `fallback_timeout`), and a malformed request or upstream answer is no longer a
  500.
- A proxy request can no longer widen the operator's `shareable` (`{"shareable": null}` brought back withheld fields),
  name a host field such as `trusted_tools`, or read a withheld profile field through a request tool's
  `default_from: user.<field>` (400 `jevtools_bad_tool`). Jev is never shown a withheld or secret profile field as a
  context default.

### Breaking

- An `x-jev.source` that the request's context does not register raises `CatalogError` (a 400 `jevtools_bad_tool` in
  the proxy, never forwarded to `fallback_llm`) instead of ending every request in a silent clarify.
- `jevtools lint` exits 1 for an identity slot of a write, external or critical tool whose only candidates are
  chunks of the request, and counts every finding in its summary.
- Tools that relied on the `external` fail-safe now confirm; declare `x-jev.risk` (`read` for side-effect-free
  tools such as a calculator).
- Proxy auth: with tokens set (`JEVTOOLS_SERVE_TOKENS` or `[serve.auth] tokens_env`; never in the TOML), every path
  but `/healthz` needs `Authorization: Bearer <token>` (else 401 `invalid_api_key`), and an unauthenticated
  `/healthz` reports only `{"status": "ok"}`.
- Host allow-list: `jevtools serve` and `create_app` answer a Host other than loopback names, the bind host and
  `[serve] allowed_hosts` with a 400 `invalid_host` (`"*"` disables the check).
- Bind refusal: `jevtools serve` refuses to start on a non-loopback `--host` without tokens unless
  `--insecure-no-auth` / `insecure_no_auth = true`.
- Request limits: `[serve.limits]` answers oversized requests with a 413 and requests beyond the in-flight limit with
  a 429 `server_busy`; `max_source_rows` bounds the list items of all request sources together.
- `[fallback_llm]` requires `model` (startup error otherwise; the caller's model is never forwarded) and by default
  (`tools = "read"`) forwards only read-tier tools and drops returned calls to any other (`tools = "all"` restores
  the old behaviour); only allow-listed request parameters are forwarded, with one token limit capped at
  `max_tokens` (default 1024).
- `request_overrides`: a proxy request's `jevtools.context` may set only the listed fields (default `now`, `tz`,
  `locale`, `user`, `shareable`; `include_system` and `observations` need operator opt-in), else a 400
  `jevtools_context_not_allowed`. A mapping context, from a request or host code, only narrows `shareable`. Request
  tools may bind only profile fields Jev sees unless `request_user_fields` lists them.

### Added

- `jevtools.lint(tools_or_catalog, context=None)`: the lint report as structured findings.
- `jevtools.serve.run(..., on_ready=...)`; `jevtools serve` reports a missing backend as one line, exit 1.
- Proxy config: `[serve.auth] tokens_env`, `[serve] allowed_hosts` and `insecure_no_auth`, `[serve.limits]`
  (including `max_request_sources`, default 16), `[fallback_llm] tools`, `max_tokens` and `max_tokens_param`,
  `request_overrides` and `request_user_fields`; `jevtools serve --insecure-no-auth`.
- `FallbackConfig` exported from `jevtools.serve`; a plain `EndpointConfig` passed as `fallback_llm` is revalidated
  as one.

### Changed

- pydantic-ai 2.x is supported (`pydantic-ai-slim>=1.0.13,<3`).
- The `dev` extra installs `langgraph`, so the GuardedToolNode interrupt tests run in CI.
- CI uses actions/checkout, actions/upload-artifact and astral-sh/setup-uv v7 (Node 24).
- The README's install commands pin the release tag (`v0.2.0`).

### Fixed

- `jt.verify` checks a trace's own claims against each other (outcome, call, idempotency key, policy input), so a
  cancelled card's trace rewritten into an execute fails; `verify(trace, card=...)` (CLI `jevtools verify --card`)
  ties a card click to its card's trace; a trace with a nested object slot verifies without a context.
- Proxy: a request with a tool that does not compile gets its context and withheld-profile 400s instead of going to
  the fallback LLM; a derived or secret slot never reads the profile through a sibling slot named `user`; request
  observations count against `max_messages`; a non-object `jevtools.sources` is a 400; a schema nested past the
  recursion limit is never a 500.
- A free-text reply read as CANCEL ends a decide or check card as the `cancel` click does (abstain,
  `P1.tool.no_tool`), so the resume round's own `tool` answer can no longer re-elect and execute the write. Cancelled
  cards (click or reply) leave traces that `jt.verify` accepts and a tampered one fails; cancel-click traces now
  record the `NO_TOOL` pick and the policy input. Golden bytes are unchanged.
- A bad `tz` or `now` context override is a 400 `jevtools_bad_context` instead of a 500 or a forward to the
  fallback; a `now` with only an offset and no `tz` is accepted (the zone is named `UTC+02:00`).
- The workspace bench domain declares `rename_file.new_name` a span and lints clean; oracle tables are unchanged.
- τ² guard harness: `approves()` accepts the held tool's own words ("Yes, please cancel reservation ZFA04Y" for
  `cancel_reservation`) and ignores `###STOP###`, and approves nothing when the reply names an id, number or address
  the card did not show. docs/BENCH.md has the guard rerun after the safety fixes.

## [0.1.0] - 2026-12-03

Protocol `jevtools/0.1`. First tagged release, licensed under Apache-2.0.

### Added

- `Router.decide` / `adecide`: the pipeline from candidate pools to a Jev ballot, composed confidence, a risk-tiered
  policy (execute, confirm, clarify, escalate, abstain, refuse) and a replayable trace (`jt.verify`).
- Adapters for OpenAI, Anthropic, LangChain / LangGraph, Pydantic AI and MCP; `jevtools serve`, an OpenAI-compatible
  proxy; `jt.Agent` for step-by-step loops; `jt.Guard` for grounding an LLM agent's proposed calls.
- `jevtools tune` (labelled confirm cards → tuned policy and calibrator), `jevtools eval`, `jevtools lint`,
  `jevtools fixtures` and the benchmarks: six synthetic app domains with held-out cases and negative controls,
  prompt2analytics (270 tools), BFCL, When2Call and τ²-bench.
- Golden conformance fixtures for ports (`tests/golden/`), the normative spec (`docs/SPEC.md`) and the decision log
  (`docs/DECISIONS.md`).

### Security

- `jt.Guard` trusts no tool's results unless `trusted_tools` names it (it trusted every read tool), so a web page or
  email cannot ground a write; unknown names in `trusted_tools` raise.
- A trusted lookup that reports an error or found nothing (`{"error": ...}`, "Error: …", `null`, `{}`,
  `{"detail": "Not Found"}`) no longer vouches for its fields or for the arguments the LLM wrote for it, in grounding
  and in every candidate pool (`Observation.vouches`); a tool result pairs with the nearest earlier call with its id.
- `Guard.screen` holds grounded critical-tier calls in `Screened.confirm` instead of returning them as allowed
  (`confirm="allow"` restores the old behaviour); `GuardedToolNode` asks through LangGraph's `interrupt()` before
  running any of them, and lets an `interrupt()` raised inside a tool pause the graph.
- Ten correctness fixes from a code review, five of which could put a wrong or unverified value into an executed call
  (docs/DECISIONS.md, "Code review fixes").

### Changed

- `pytest` deselects `live` tests unless `-m live` is given.

[Unreleased]: https://github.com/umatter/jevtools/compare/v0.5.4...HEAD
[0.5.4]: https://github.com/umatter/jevtools/compare/v0.5.3...v0.5.4
[0.5.3]: https://github.com/umatter/jevtools/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/umatter/jevtools/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/umatter/jevtools/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/umatter/jevtools/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/umatter/jevtools/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/umatter/jevtools/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/umatter/jevtools/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/umatter/jevtools/releases/tag/v0.1.0
