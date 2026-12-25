# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`jevtools` builds tool calls with TypeSafe's **Jev**, a decision model that returns calibrated probabilities over
typed questions (Choice, Noul = yes/no, Score) and never returns text. The core rule is **"bind, don't write"**:
code builds a finite candidate pool for every argument, and Jev *elects* one candidate per slot. The rule holds
only if no argument value can come from anywhere except a nominated candidate, so never add a code path that
synthesizes a value. With an Escalator configured, a pool may also hold values an LLM drafted (`generated` channel);
Jev still elects them, and write-side identity slots never take them. The package is v0.5.3 with protocol
`jevtools/0.1`. Live Jev results (OpenRouter) are in `docs/BENCH.md`, each with its date and cost; every other number
in the docs, fixtures and examples comes from scripted answers, the `LexicalSimulator` or the benchmark oracle, so
never present such a number as evidence of Jev's accuracy.

## Commands

```bash
uv venv --python 3.11 && uv pip install -e ".[all,dev]"   # dev setup (.venv is gitignored); any Python ≥ 3.10
python -m pytest -q --ignore=tests/property    # ~4,400 offline tests, about 7 minutes; never touch the network
uv run --python 3.13 --no-project --with-editable ".[all,dev]" python -m pytest -q tests/golden   # another Python (CI: 3.10–3.13)
python -m pytest -q tests/property             # Hypothesis properties of the safety invariants (slow; CI runs one job per file)
HYPOTHESIS_PROFILE=explore python -m pytest -q tests/property/test_bind.py   # 1500 random examples per test: hunt
python -m pytest tests/unit/test_policy.py -k tier_ordering    # one file / one test
python -m pytest -m fast                        # quick scripted/simulator tests (examples)
python -m pytest -m live                        # live smoke suite; skipped unless TYPESAFE_API_KEY / OPENROUTER_API_KEY
ruff check . && ruff format --check .           # line length 120; docs/ and README.md are excluded on purpose
mypy                                            # strict, configured in pyproject (files = src/jevtools)
```

Generated artifacts, each with a checker that a test enforces:

```bash
jevtools fixtures [--update] [--case R4]                 # golden conformance fixtures in tests/golden/
python examples/fixtures/regenerate.py [--check]         # examples/fixtures/R*.answers.json + examples/proxy/data/
python -m jevtools.bench.app._generate [--check]         # app-bench domain data under src/jevtools/bench/app/domains/
python -m jevtools.bench.app._heldout [--check]          # generated held-out cases under src/jevtools/bench/app/heldout/
python -m jevtools.bench.app._lookalike [--check]        # look-alike pairs under src/jevtools/bench/app/lookalike/
jevtools bench app                                       # oracle ceiling on the 6 app domains (104 cases)
jevtools bench app --heldout --backend auto --replays 3 --controls --policy F   # decide variants on held-out cases
jevtools bench app --heldout ... --record DIR            # keep every Jev answer (one cassette per replay)
jevtools bench app --heldout --controls --replay DIR --policy F   # re-decide recorded answers offline, no API cost
jevtools bench app --lookalike --backend auto --replays 3 --controls --tags   # 18 look-alike pairs; their controls
jevtools bench app --heldout --merged-catalog ...        # every case sees all 31 tools (large-catalog behaviour)
jevtools bench app --heldout --controls --replays 3 --llm openai/gpt-4.1 --record DIR   # an LLM tool caller, same cases and scoring
jevtools bench app --p2a                                 # prompt2analytics: a real 270-tool catalog, 53 cases
python -m jevtools.bench.app._p2a [--check]              # rebuild external/p2a/catalog.json from its tools/list export
jevtools bench bfcl [--download]                         # BFCL stress test (tests use the vendored sample in tests/bench/data)
jevtools bench when2call|tau2 ...                        # When2Call; τ²-bench reduced to next calls (--trust none|reads)
jevtools bench bfcl|when2call|tau2 --escalator openai/gpt-4o-mini   # an LLM drafts uncovered values; Jev decides them
python -m jevtools.bench.tau2_agent --domain retail --tasks 20 --out r.json   # full τ² tasks (needs a τ²-bench env)
python scripts/run_experiments.py E1 … E10 --out DIR    # SPEC §11.2 experiments, live, on the held-out cases
python scripts/run_experiments.py E5 --replay DIR --out D2   # the same on a recording, no key, no network
jevtools tune --feedback feedback.jsonl --out tuned/     # tune on labelled confirm cards, check on the newest (docs/PILOT.md)
```

**Live bench practice.** Decide between variants on `--heldout` with `--controls` and 3 replays; a single domain
moves by ±10 points between replays. A decoding-only change can be compared on a recording (`--replay`) at no cost;
a change to the questions sent needs a live run. Decisions that fail at the backend (outages happen) are retried and
reported as `backend_failures`, never counted as safe. Results and their costs go in `docs/BENCH.md`, decisions in
`docs/DECISIONS.md`. The recordings to replay are GitHub release assets: the bench runs of 2026-12-10 on v0.5.1, the
E1–E10 runs of 2026-12-15 on v0.5.2, the BFCL runs of
2026-12-18 and 2026-12-19 on v0.5.3 (`gh release download`). All of them, and the chess recordings in
`examples/fixtures`, predate the 2026-12-24 verify wording and `unique` default: replay them with `--policy` holding
`[probes] verify_criteria = "similar"` and `unique = []` (`policy.RECORDED_BEFORE_2026_12_24`), or every decision misses. `auto()` picks a live backend whenever
`TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` is set, even with `allow_offline=True`; set `JEVTOOLS_BACKEND=simulator`
for an offline run in a shell that has a key.

**Golden fixtures are the same on every Python ≥ 3.10.** Float sums that reach a fixture use `math.fsum`, which
rounds exactly: Python 3.12 changed `sum()` to compensated summation, and a plain `sum()` moved the last digit of a
confidence between 3.11 and 3.12. Keep new float sums on that path `fsum` too. When a change does move decisions (a
new flag, a changed question), regenerate with `jevtools fixtures --update` and commit only the cases it touches.

## Docs are normative, and they are tested

- `docs/SPEC.md` is the normative protocol, and code and tests cite it by section (`§3.8.5`). Its code blocks are
  quoted verbatim and are never reformatted.
- `docs/DECISIONS.md` records every place the implementation settles an ambiguity or departs from the spec, in the
  format `§section: issue → decision`. **When a change alters specified behaviour, add an entry there**, in the
  section for the area it touches.
- `docs/ARCHITECTURE.md` is the data flow and module map. Read it first; this file does not repeat it.
- `docs/BENCH.md` holds the benchmark tables. Rerun and update them when a change moves the oracle ceiling.
- `tests/docs/test_docs.py` checks claims in the README and docs against the code: install commands name the git
  source, "calibrated" is used only after a calibrator is fitted, and the probe's request count matches the probe.
  README edits can break tests.

## Architecture in brief

`Router.decide(messages)` runs a pipeline: ingest → extract → pool → plan → ask → decode → compose → decide → emit
→ record. Only **ask** talks to Jev. Everything from the Ballot onward is byte-specified and pinned by
`tests/golden/`. A port, such as the planned R package, conforms when it reproduces those bytes, so any change to
canonical serialization, qids, question templates or document key order is a protocol change.

Invariants that live in several modules:

- **Resolvers are the extension point.** Kind-specific logic is in `kinds/<kind>.py` (`Resolver.pool`,
  `questions`, `decode`, optional `widen` and `clarify_values`). `plan.py`, `decode.py` and `router.py` go through
  that interface only. Don't put kind-specific branches in them.
- **Channels are a security boundary.** Every candidate carries a channel (user, author, registry, tool_output…).
  Allow-lists keep tool-output text out of the identity and amount slots of any write, send or critical tool.
  Coreference, history and resume must preserve a value's traced origin and never launder it into a trusted
  channel (DECISIONS "trust follow-ups", §6.4).
- **Fail closed.** A missing or failed Jev answer, a missing `authorized` answer or any backend error must never
  lead to `execute`. Sentinel mass (`NOT_STATED`, `NONE_OF_THESE`) counts as error and is never renormalized away.
- **Prompts are templates filled with candidate labels, never generated text** (`templates.py`, `prompts.py`).
- **Confidence C is not a calibrated probability** until a calibrator is fitted with `jevtools tune --calibrate`.
  Keep `confidence.calibrated == False` otherwise, and keep the wording in the docs to match (a test checks it).
- **The router loop is one generator that yields effects.** `decide` drives it synchronously (split calls run in a
  thread pool), and `adecide` drives it with `asyncio.gather`. Change the generator, not the drivers.

## Tests and test doubles

- Test backends: `ScriptedBackend` (fixed answers, including `.from_fixture`), `LexicalSimulator` (an offline
  lexical double, **not a model**), `Cassette` (record and replay) and the bench `OracleBackend` (perfect answers
  from a gold label, which measures coverage). Give a `Context` a fixed `now` for anything deterministic, because
  the state includes the current time.
- `tests/property` checks the safety invariants with Hypothesis against an adversarial Jev; a real violation it finds
  stays as `xfail(strict=True, reason="property-bug: …")` until fixed, and `docs/THREAT_MODEL.md` lists every such
  xfail and maps every property test to an invariant (`tests/docs/test_threat_model.py` enforces both).
- The §13 demo world (contacts, accounts, 3,000 paths, six tools) lives in `src/jevtools/demo/`.
  `tests/scenario/{fixtures,scripts}.py` and `tests/loop/support.py` are thin re-exports kept for older names.
- A golden case's layout and manifest are documented in `tests/golden/README.md`, and the cases are defined in
  `tests/golden/cases.py`.
- App-bench cases use the §11.1 `EvalCase` format, so each `domains/<name>/cases.jsonl` is also a `jevtools eval`
  dataset. The one remaining ceiling miss (inbox-17) is kept on purpose.
