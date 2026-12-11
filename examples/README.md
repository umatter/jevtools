# jevtools examples

Runnable scripts for the spec's walk-through (§12, §13) and for your own tools. Every example is offline by default:

```bash
python examples/01_quickstart_weather.py                   # scripted (default): replays examples/fixtures/*.answers.json
python examples/01_quickstart_weather.py --backend sim     # the offline LexicalSimulator
python examples/01_quickstart_weather.py --backend live    # jevtools.backends.auto(): TYPESAFE_API_KEY or OPENROUTER_API_KEY
```

**About the backends.**

- `scripted` replays the spec's illustrative [I] numbers.
- `sim` is a lexical test double, not a model.
- `live` calls Jev.

Neither scripted nor simulated answers are evidence about Jev's accuracy. They show the protocol: which questions
are asked, how the answers are decoded, and which policy rule fires.

**What each example prints.**

- the questions sent to Jev, with their count and ids grouped by tool;
- the decision: outcome, policy rule, proposed call, and confidence (C, W, PI, L, J);
- the slots and the rendered prompt;
- a short trace summary.

The demo world is `jevtools.demo`, with synthetic contacts, accounts, 3,000 workspace paths and a fake mailbox.

| File | Mirrors | Shows |
|---|---|---|
| `01_quickstart_weather.py` | R1, R7 | `@jt.tool` setup with zero sources; span claiming; NOT_STATED pooled into the home city; abstain; OpenAI message output |
| `02_email_contacts.py` | R2 | contacts registry; `authorized`; late-bound subject and body; confirm with history; clarify menu without; click resume; free-text resume round |
| `03_transfer_confirm.py` | R3 | critical tier: joint Choice, `present`/`rev` probes, `C = min(L, J)`, confirm card with an alternative, idempotency key, `jt.verify`, TOCTOU revalidation |
| `04_file_shortlist_widen.py` | R4 | `FileIndex` over 3,000 paths; K = 40 shortlist; a miss widens to buckets and a directory group, then the hierarchy; clarify(open) |
| `05_calendar_temporal.py` | R5 | every temporal reading; anchored attendees with `EXCLUDE` and `more`; invitee rule; confirm with an alternative; the compiled request JSON |
| `06_agent_loop_invoice.py` | R6 | `jt.Agent`; superlative member Nouls; observation → pools; the injected instruction is never nominated; `transfer_funds` refused; done after 2 rounds |
| `07_openai_dropin.py` | R1, R2 | `jt.openai.complete` with a plain OpenAI tools list, `role: tool` messages, and a confirm card over a stateless client |
| `08_bring_your_own_tools.py` | — | your own domain (a support desk): `@jt.tool` + `Annotated` markers, `jt.Registry` sources, `jt.hints` for a tool you do not own |
| `09_voice_chess.py` | — | a game: the legal moves (`_chess.py`, checked by perft) as a `jt.Registry`; a sloppy command binds to one; an impossible one plays nothing; an ambiguous one gets a card naming the other knight; a named `tool_choice` |
| `chess_web/` | — | example 09 in the browser: `python examples/chess_web/server.py`, then talk (Chrome's speech recognition, which sends audio to Google) or type; shows the move played, the question asked or the refusal, and Jev's top candidates; `?autoplay` plays the recorded game for a screen recording; `--compare openai/gpt-4.1-mini` shows what that model writes for the same words beside Jev's answer (recorded answers in `fixtures/chess_game_llm/`); `--compare top` shows what Jev's answer alone would play (its most probable legal move, as the public Jev game demos play it) beside what jevtools did with the same answer |
| `chess_llm.py` | — | Jev against an LLM on 160 spoken chess commands (clear, ambiguous, impossible): the LLM writing the move from the board, or choosing from the legal moves; `--record DIR` live, `--replay DIR` offline; results in docs/BENCH.md "Voice chess" |
| `chess_match.py` | — | who plays better chess: Jev, LLMs and Stockfish (`stockfish@elo=1320`) play each other from common openings, each choosing from the legal moves; `--record DIR` live, `--replay DIR` offline; the games of 2026-12-11 are `fixtures/chess_match*-2026-12-11.pgn`, results in docs/BENCH.md |
| `chess_quality.py` | — | how good were the moves: every move of a PGN scored by full-strength Stockfish (average centipawn loss, blunders, best-move share); `--evals` recomputes from kept evaluations without Stockfish |
| `proxy/` | §7.2.4, §7.3 | `jevtools serve` with a `jevtools.toml`; an OpenAI SDK client; the R `ellmer` snippet |

**Example 09 replays a live recording.** Its default backend, `replay`, is not scripted: it replays
`fixtures/chess.cassette.jsonl`, Jev's live answers to the eight commands of its game, recorded on 2026-12-11
through OpenRouter Decisions (`~typesafe/jev-latest`, 13 Jev calls, $0.0006). That was the first take after the
script was final; two earlier trial runs, while the tool choice and wording were being fixed, cost under $0.001 together.
It is one game, not a measurement of Jev's accuracy. `--backend live` plays it again (answers can differ between
runs), `--record FILE` keeps a new take, and `--play` reads your own commands. A change to the questions jevtools
sends makes the replay miss, and the test then fails: re-record with `--backend live --record` into a new file and
replace the cassette.

`_show.py` is the shared printing helper. `fixtures/regenerate.py` rewrites `fixtures/R*.answers.json` from
`jevtools.demo.scripts` and `proxy/data/*.json` from `jevtools.demo.scenario`. Pass `--check` to verify them
instead. `fixtures/helpdesk.answers.json` is written by hand. Its format (`answers`, or one script per request under
`rounds`) is what `ScriptedBackend.from_fixture` reads, so you can script your own tools the same way.
