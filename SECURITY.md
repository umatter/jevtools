# Security policy

jevtools' central claim is a safety property: an executed tool call carries no argument value that did not come from
the user's words or the app's own data, untrusted text cannot reach the identity or amount slots of a write, send or
payment tool, and every failure ends in something other than `execute`. A way around any of these is a
vulnerability, and we would like to hear about it before it is public.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: **Security → Report a vulnerability** on
<https://github.com/umatter/jevtools/security/advisories/new>. Please do not open a public issue.

Include the jevtools version or commit, a minimal catalog, conversation and backend (a `ScriptedBackend` or the
`LexicalSimulator` is ideal: no API key needed), and the decision you got against the one you expected. You can expect
an acknowledgement within a week. Fixes are released as a patch version with a GitHub security advisory, crediting the
reporter unless you prefer otherwise.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | yes |

## In scope

- A value in an executed call that no candidate pool nominated ("bind, don't write"), or a `generated` (LLM-drafted)
  value in a write-side identity slot.
- Text from a tool result, an assistant turn or another untrusted channel reaching an identity or amount slot of a
  write, external or critical tool, including through coreference, history, `resume` or `Guard` grounding.
- An `execute` after a missing or failed Jev answer, a backend error, or sentinel (`NOT_STATED`, `NONE_OF_THESE`)
  mass.
- A critical-tier call executed without confirmation while the tier is uncertified.
- `jevtools serve`: request data that changes another client's pending cards, widens the operator's configuration,
  or leaks secrets, keys or other users' data.
- Secrets (API keys, profile fields outside `shareable`) sent to a backend or written to traces, cassettes or logs.

## Out of scope

- Jev choosing a wrong but nominated candidate on a read, or a confidence value that is not calibrated before
  `jevtools tune --calibrate` has been run (the docs say so).
- Behaviour you get only by declaring an untrusted tool as trusted (`trusted_tools`, `x-jev.channels`) or by
  certifying a tier on your own traffic.

## Known limitations

These are documented gaps rather than vulnerabilities, and are on the roadmap:

- `jevtools serve` has no inbound authentication. It binds to `127.0.0.1` by default; do not expose it on another
  interface without an authenticating reverse proxy in front of it.
- Tier inference reads only a tool's name. A name with no verb jevtools knows is `critical` by the fail-safe default
  (confirm-only until certified), and a money or destructive word in it makes the tool critical too; but a tool that
  moves money under a harmless name (`update_reservation`, which can charge a fee) is inferred from its verb. Declare
  `x-jev.risk` on every tool, and run `jevtools lint --strict` to list the inferred ones.
- An MCP tool's `readOnlyHint` is honoured before its verb (docs/SPEC.md §3.3.2), so only connect MCP servers you
  trust to annotate their tools honestly.
- With `fallback_llm` configured, calls jevtools cannot bind are relayed from an LLM, which writes their arguments.
