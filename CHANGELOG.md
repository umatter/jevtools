# Changelog

All notable changes to jevtools are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/) (before 1.0, a minor version may break the API). The
package version and the protocol version (`SPEC_VERSION`, written into every Ballot, Decision and Trace) are separate:
a change to the bytes `tests/golden/` pins is a protocol change.

## [Unreleased]

### Changed

- pydantic-ai 2.x is supported (`pydantic-ai-slim>=1.0.13,<3`).
- The `dev` extra installs `langgraph`, so the GuardedToolNode interrupt tests run in CI.
- CI uses actions/checkout, actions/upload-artifact and astral-sh/setup-uv v7 (Node 24).
- The README's install commands pin the `v0.1.0` tag.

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

[Unreleased]: https://github.com/umatter/jevtools/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/umatter/jevtools/releases/tag/v0.1.0
