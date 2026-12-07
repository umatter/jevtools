# Security policy

jevtools' central claim is a safety property: an executed tool call carries no argument value that did not come from
the user's words or the app's own data, untrusted text cannot reach the identity or amount slots of a write, send or
payment tool, and every failure ends in something other than `execute`. A way around any of these is a
vulnerability, and we would like to hear about it before it is public.

[docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) describes the trust boundary, the attackers these properties stop, the
invariants behind them and the tests that check each one.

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
| 0.2.x | yes |
| 0.1.x | no |

## In scope

- A value in an executed call that no candidate pool nominated ("bind, don't write"), or a `generated` (LLM-drafted)
  value in a write-side identity slot.
- Text from a tool result, an assistant turn or another untrusted channel reaching an identity or amount slot of a
  write, external or critical tool, including through coreference, history, `resume` or `Guard` grounding.
- An `execute` after a missing or failed Jev answer, a backend error, or sentinel (`NOT_STATED`, `NONE_OF_THESE`)
  mass.
- A critical-tier call executed without confirmation while the tier is uncertified, or executed on a confirmation that
  is only Jev's reading of a free-text reply (unless the operator set `tiers.critical.reply_confirms`).
- `jevtools serve`: request data that changes another client's pending cards, widens the operator's configuration,
  or leaks secrets, keys or other users' data.
- `jevtools serve`'s front door: a request that gets past the bearer-token check while tokens are configured or past
  the `Host` allow-list (DNS rebinding), a token or its value in a log or an error body, or a non-loopback bind
  without tokens and without `--insecure-no-auth`.
- `jevtools serve` with tokens: another principal resuming, confirming or clicking a pending card it did not raise, by
  conversation prefix, `x_jev` or `pending_id`.
- `fallback_llm` with `tools = "read"` (the default): a write or critical tool sent to the fallback LLM, a call to
  one returned to the client through the fallback, or a request that docs/SPEC.md §7.2.4 says is never forwarded
  reaching it.
- Secrets (API keys, profile fields outside `shareable`, the value of a `kind: secret` slot) sent to a backend or
  written to cassettes or logs, or an executed call's secret arguments from the history sent to the Escalator or the
  text LLM. Also a secret slot's value (a `kind: secret` slot, a slot that copies or defaults to a secret profile
  field or to a secret leaf of a sibling, a record leaf holding one; DECISIONS "§3.5.1 / §14 secrets never leave the
  host") in a
  trace, `Decision.slots`, a stored Ballot, a feedback row, a loop observation or entity, a note, `x_jev`, a card's
  or menu's text, an adapter's message metadata, a `Guard` refusal, `str`/`repr` of a call or decision, or a hash or
  id a record holds that would confirm a guess (`context_sha256`, a Ballot hash, the call id or idempotency key,
  a pending store's key), or a record that marks which of several honest values equals a profile secret.
  Also two requesters, or two checked proposals, that differ only in a secret sharing a pending handle, a trace id or
  an idempotency key. Only
  `Decision.call` / `Decision.tool_calls` (the executable call, what a loop ran; `Decision.call` holds it on a card
  too, and is passed as such to a custom Escalator, while the native document's `call` is redacted unless the
  decision executed) and the pending handle that resumes a card hold the real value. Also a strong profile secret
  (`jevtools.redact.strong_secret`), or any value under a key with a secret name, sent to Jev, the Escalator, the
  text LLM or `fallback_llm` because the history's call that carries it names a tool the catalog lacks, and a
  `Router.check` proposal whose argument that is not secret carries a strong profile secret being recorded.

## Out of scope

- Jev choosing a wrong but nominated candidate on a read, or a confidence value that is not calibrated before
  `jevtools tune --calibrate` has been run (the docs say so).
- Behaviour you get only by declaring an untrusted tool as trusted (`trusted_tools`, `x-jev.channels`) or by
  certifying a tier on your own traffic.

## Known limitations

These are documented gaps rather than vulnerabilities, and are on the roadmap:

- `jevtools serve` authenticates clients with bearer tokens it reads from the environment (`JEVTOOLS_SERVE_TOKENS`,
  or the variable `[serve.auth] tokens_env` names; never from the TOML): a missing or wrong token is a 401
  `invalid_api_key`, a `Host` it does not know a 400 `invalid_host`, and it refuses to bind a non-loopback interface
  without tokens unless `--insecure-no-auth` says so. Two gaps remain. An app you run yourself (`create_app` under
  your own uvicorn or gunicorn) has no bind check: configure its tokens and `[serve] allowed_hosts` yourself. And
  without tokens there is no principal, so any client that sends the same conversation, context and tools, or
  echoes a card's `pending_id`, can resume another client's pending card.
- Tier inference reads only a tool's name and its arguments' names. A name with no verb jevtools knows is `critical`
  by the fail-safe default (confirm-only until certified), a money or destructive word in it makes the tool critical
  too, and so does a write verb on money, a payee, bank details, a credential, a subscription, permissions or account
  ownership, named in the tool's name or an argument's (`set_payee`, `update_password`, `set_recovery_email`,
  `book_flight(payment_method)`), or an external verb a credential leaves through (`share_password`). But a tool that
  moves money under a harmless name with no such argument (`update_reservation(reservation_id, cabin)`, which can
  charge a fee) is inferred from its verb, and words plain writes also use (`bank`, `token`, `role`, `admin`, the
  money words) count only as the head of the verb's object, so `update_email_address`, `add_card` and
  `create_user(role)` stay `write`. Declare `x-jev.risk` on every tool, and run `jevtools lint --strict` to list the
  inferred ones.
- An MCP tool's `readOnlyHint` never lowers the tier a known verb or a money word in its name gives (`send_email`
  annotated read-only is still external, and so is `gmail_send_email`: behind a server prefix the name is read from
  its first known verb), but it decides the tier of a name with no verb jevtools knows (`octopay`) or whose first
  known verb is a read, so only connect MCP servers you trust to annotate their tools honestly.
- With `fallback_llm` configured, a request jevtools cannot serve is answered by an LLM that writes its calls'
  arguments: nothing in them is nominated or elected. Only read-tier tools (declared, or inferred from the name as
  above) are forwarded by default, and a call it returns to any other tool is dropped. `tools = "all"` forwards write
  and critical tools too; a call it returns to one of them reaches the client only when `Router.check` on the
  request's tools executes it (its values grounded in the conversation, Jev's `authorized` and `verify` answers
  asked; a critical call only once the tier is certified), so while Jev is down none does. Such a call keeps the
  LLM's values, grounded but not elected.
- A secret slot's real value is held in two places, because execution needs it: the executable call
  (`Decision.call`, `Decision.tool_calls`, and so an executed decision's native document `call` and `tool_calls`,
  the OpenAI `tool_calls`, the adapters' tool calls, a `LoopResult`'s executed calls) and the pending handle of a
  card (`Pending.call` and its options, kept in memory by the router and the proxy's `InMemoryPendingStore`). A
  `PendingStore` that persists handles must store them as it stores secrets (encrypted at rest, never logged). Every
  record holds the marker `‹secret›` instead. Which slots are secret is read from the catalog: a profile field no
  secret word names (`ssn`), read by a slot that is not of kind `secret`, is recorded like any other value (and sent
  to Jev unless `shareable` leaves it out). The ids of a decision holding a secret mix in an HMAC under the router's
  `id_key` (a random per-process key unless the host sets one), so they differ between processes that do not share
  the key: a host that dedupes on idempotency keys across restarts sets `Router(id_key=...)`, and `jevtools serve`
  with several workers or restarts sets `[serve] id_key_env` to a variable holding one key for all of them.
  `jt.verify` finds a secret written anywhere in a trace only with the context; without it, only where a binding
  bound from the profile shows one. Its scan looks for profile secrets of at least four characters as written (not
  split, case-changed or encoded), and for a weak one (a PIN, a date, a short word) not in the stored Jev requests,
  which carry the host's own numbers, not in a timestamp and not in the value of a slot bound from an enum, a
  registry row or a tool result. A menu between secrets the user did not type numbers them (`[secret 2]`) without
  saying which is which, and "the 2nd you typed" counts the strong secrets the user typed, not a PIN the menu left
  out.
- Profile secrets reach the backend in some places, which is not a vulnerability report: the user's own text, a
  tool result or an assistant message that quotes one is sent to Jev (TypeSafe or OpenRouter) as the state's
  `history` and `observations` previews, kept in the trace's stored requests, and passed to the Escalator, the text
  LLM and `fallback_llm` as it is. In the history's calls, a call of a catalog tool is redacted at its secret paths;
  a call to a tool the catalog lacks has the values under keys with a secret name and every strong secret replaced,
  but a weak secret (a PIN, a date, a word such as `email`, or one under four characters inside a string) under
  another key is sent: replacing an honest value because it equals a weak secret would tell every reader which
  value the secret is. Declare the tools whose calls carry secrets in the catalog, with secret slots.
  `Router.check` refuses a proposal that copies a strong profile secret into an argument that is not secret
  (`C5.check.secret`), but records a weak one (a PIN in a note) as proposed.
- A profile field is withheld from Jev as a secret only when its top-level name is or holds a secret word
  (`password`, `token`, `api_key`, `credentials`, `pin`, …: `stripe_api_key` and `access_token` are withheld). A
  secret nested in a shared object (`bank.pin`) or under another name (`ssn`) is sent unless `shareable` leaves it
  out: set `shareable` to the fields Jev needs.
- A free-text reply that the backend reads as a card's `ok` confirms a read, write or external card; a wrong or
  adversarial backend can read a refusal as a confirmation there. Only a click is unambiguous, and only a click
  confirms a critical card (`tiers.<tier>.reply_confirms`; DECISIONS "§3.8.5 a critical card needs a click"). The
  card such a reply answered is spent, a second resume of a pending id while one is running is refused (`KeyError`),
  the card a reply brought back is spent once the answered card is raised again, and answering one card of a call
  spends every other live card of the same call. A router keeps this in its `pending_store` when it has one, and the
  pending stores link the cards of one call, so workers that share one store and one `id_key` share all of it
  (`jevtools serve` gives its routers its store, the routers derived for a request's tools included; DECISIONS
  "§7.2.4 pending cards across processes"). Across processes
  the store must implement `SharedPendingStore` (`atomic()` and `take`), as `SqlitePendingStore` does on one host. A
  router without a shared store keeps it in memory: a kept `Pending` object of an answered card resumed in another
  process, or after a restart, recompiles there, and a click on what it raises runs the call under another
  idempotency key; drop the answered handle when the card comes back, or give every router the same store.
- A `PendingStore` with only `get`/`put`/`delete` is atomic within one process: workers in several processes that
  share it can both resume one card and store a late twin of a consumed one. Share a store that implements
  `SharedPendingStore`. Any store must keep its marks (consumption, call, spent and claim entries) for their whole
  lifetime (at least 15 minutes); they do not count against `max_entries`, which bounds the cards, so they are
  bounded by their lifetime only. A mark expires by the clock of the worker that reads it: keep the workers' clocks
  synchronized, since a worker lagging the consuming one by about 15 minutes or more can store a late twin.
- `jt.verify` checks consistency, not authenticity, unless the router signs its traces (`Router(trace_key=...)`) and
  the audit passes the key (`jt.verify(key=...)`, `jevtools verify --key-env VAR`): then a trace changed since, or
  not signed by that key, fails. A signature says the key's holder wrote the trace, not that it is true; keep the key
  away from the trace store. verify only with the catalog says whether an execute's tier is the tool's: without
  `catalog=` an execute of a tool fails its `policy` check (`Router.check`'s grounded call too), a
  trace of another catalog (`catalog_sha256`) fails `decision`, and a calibrated C needs the calibrators
  (`calibrators=`, `jevtools verify --calibrators`); given calibrators fitted for a tier, a composition of that tier
  must name the fitted one.
- `jevtools tune --feedback` certifies the critical tier from confirm-card labels. `jevtools serve` writes its
  `feedback_log` rows itself, naming the principal that answered each card, and signs them with the key
  `[serve] feedback_key_env` names; `jevtools tune --feedback --key-env VAR` refuses a log with a row that key did
  not sign or a signed row repeated, and without `--key-env` or `--trusted-log` it does not certify (nor does
  `jevtools.eval.tune` on a `FeedbackLog.report` the log's key did not authenticate). A signed row is still a
  client's verdict: a principal can raise and accept critical cards at scale. Check the per-principal counts `tune`
  prints, and keep only principals you trust with `--principal`. Rows are signed one by one: whoever can write the
  file can delete rows or truncate it without the key, so keep the log append-only and writable by the proxy alone.
