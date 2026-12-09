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
| 0.4.x | yes |
| 0.3.x and earlier | no |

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
  or menu's text, an adapter's message metadata, a `Guard` refusal, `str`/`repr`/`explain()` of a call, decision or trace, an exception's
  message, or a hash or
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
  Also an outcome, a card, a menu, `x_jev` or a `Router.check` verdict that differs because a value the requester
  wrote equals a profile secret a requester could guess (a PIN, a CVV, a short password), when Jev and the LLMs
  answer the marker as they answer the value (DECISIONS "§3.5.1 / §14 the requester sees no hidden value").
- An agent run store (`Agent(runs=)`, `jevtools.adapters.runs_sqlite.SqliteRunStore`): a row written or changed
  without the store's key that resumes, relabels a value's channel or origin, or lets an idempotency key execute
  twice per scope; a run resumed by another requester or scope, or with a handle other than its sealed one; a key or
  a finished resume replayed to a scope that did not run it; or a restored run's entities reaching another scope's
  decisions.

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
  echoes a card's `pending_id`, can resume another client's pending card. With tokens, each principal's cards get
  their own ids and marks. A host that drives one `Router` for several principals outside `decide_turn` must pass
  `scope=` to `decide`/`resume` for the same separation. A scoped card's handle records its scope as a keyed tag, so
  every router sharing the `id_key` refuses a resume under another scope (`PendingScopeError`) before it claims
  anything; a resume of such a card without its scope is refused too. A router with another `id_key` reads another
  tag and refuses it as well, so without `[serve] id_key_env` a card replied to after a restart or on another
  worker is not resumed: `decide_turn` and `jevtools serve` compile a fresh turn instead (the card is asked again).
- Tier inference reads only a tool's name and its arguments' names. A name with no verb jevtools knows is `critical`
  by the fail-safe default (confirm-only until certified), a money or destructive word in it makes the tool critical
  too, and so does a write verb on money, a payee, bank details, a credential, a subscription, permissions or account
  ownership, named in the tool's name or an argument's (`set_payee`, `update_password`, `set_recovery_email`,
  `book_flight(payment_method)`), or an external verb a credential leaves through (`share_password`). But a tool that
  moves money under a harmless name with no such argument (`update_reservation(reservation_id, cabin)`, which can
  charge a fee) is inferred from its verb, and words plain writes also use (`bank`, `token`, `role`, `admin`, the
  money words) count only as the head of the verb's object, so `update_email_address`, `add_card` and
  `create_user(role)` stay `write`. A read verb joined to an unknown verb (`lookup_and_grant_access`) keeps the
  fail-safe default, unless that verb only reads or reshapes (`search_and_filter_products`: `JOINED_READS`) and no
  other joined word is unknown and no money or destructive word is in the name; an unknown verb after an object
  that is not a listed write word leaves the name a read (`list_users_and_frobnicate_groups`), though not after
  `then` or another verb (`get_and_fetch_then_capture` is critical). Money sent by an
  external verb (`send_tip`, `send_crypto`) is critical. In the other direction, a trailer word that is also a head
  word makes a plain write critical (`update_push_token`), and so do write words that are nouns as often
  (`get_orders_and_close_dates`, `list_tasks_and_release_notes`, `get_user_and_sign_in_history`). Declare
  `x-jev.risk` on every tool, and run `jevtools lint --strict` to list the inferred ones.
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
  LLM's values, grounded but not elected. A read call that carries a secret beyond guessing the user did not type,
  anywhere in an argument, is refused (`C5.check.secret`), and the answer's text keeps the marker of such a secret.
  A guessable one (a PIN) is relayed as the model wrote it. Such a secret glued to other characters in a tool result
  (`…%3D<key>`) is not hidden from the model, and an answer text that repeats it is relayed. An answer keeps one copy
  of each call (arguments compared with keys in any order), and only its first non-read call unless the request set
  `parallel_tool_calls: true`, which is forwarded only as the client set it. Parallel write calls are each checked
  alone.
- A secret slot's real value is held in two places, because execution needs it: the executable call
  (`Decision.call`, `Decision.tool_calls`, and so an executed decision's native document `call` and `tool_calls`,
  the OpenAI `tool_calls`, the adapters' tool calls, a `LoopResult`'s executed calls) and the pending handle of a
  card (`Pending.call` and its options, kept in memory by the router and the proxy's `InMemoryPendingStore`). A
  `PendingStore` that persists handles must store them as it stores secrets (encrypted at rest, never logged), and so
  must an agent run store, whose paused rows hold the handle, the user's turns and tool output, and whose done rows
  hold a tool's output for 7 days, after which `SqliteRunStore` deletes them at its next write
  (`SqliteRunStore(cipher=...)`, or `plaintext=True` with the file on an encrypted disk). Every record holds the marker `‹secret›` instead. The ids of a decision holding a secret mix in an HMAC under the router's
  `id_key` (a random per-process key unless the host sets one), so they differ between processes that do not share
  the key: a host that dedupes on idempotency keys across restarts sets `Router(id_key=...)`, and `jevtools serve`
  with several workers or restarts sets `[serve] id_key_env` to a variable holding one key for all of them.
  `jt.verify` finds a secret written anywhere in a trace only with the context: there any clear copy of a profile
  secret fails, as the router hides every one. Without it, it checks where secrets belong (bindings bound from the
  profile, secret paths, stored Ballots' sentinels and profile) and that a value shown as the marker outside a secret
  slot carries the flag that caps a write at a card. A menu between secrets the user did not type numbers them
  (`[secret 2]`) without saying which is which, and "the 2nd you typed" counts the strong secrets the user typed, not
  a PIN the menu left out.
- Profile secrets are hidden as text, by value. Every text that leaves the host or is recorded (the conversation and
  tool results in Jev's state, the stored rounds, candidate labels, cards and menus, the Escalator, the text LLM,
  `fallback_llm`, the Filler, traces, `x_jev`, feedback rows and the context hash) shows `‹secret›` for every
  whole-token occurrence of a profile secret: a value a secret slot reads, one under a secret name at any depth
  (`bank.pin`, `card.number`, `ssn`, `cvv`, `api_key`, …), or one the host declares (`Context.secret_fields`, e.g.
  `["office.door"]`). Only the executable call and the pending handle carry the real value. What this does not catch:
  a secret shorter than three characters; one written in another form (split, case-changed, spaced, encoded) or
  inside a longer token, a date or a time; one equal to a text the catalog or jevtools' own templates hold (it would
  not be hidden at all, since hiding it would hide that text); one stored under a name whose last word is no secret word (`password_hash`) and not
  declared; and what the surrounding words give away. A value that equals a profile secret is hidden even when it
  is honest (an invoice number equal to a PIN), and the call runs with it. IBAN is not a secret word: an IBAN is
  shared to be paid.
- What the requester sees (the outcome, cards, menus, `x_jev`, replies, `Router.check`'s verdict) hides only a
  profile secret beyond guessing (`jevtools.redact.unguessable`: 12 characters or more and 64 bits of guess space
  by character classes; a long dictionary phrase counts as beyond guessing, a PIN, a CVV or a card number does not).
  The requester wrote the text it sees, and a requester-visible difference for a guessable secret would let it find
  the secret by trying values. So only a secret beyond guessing caps a write, external or critical call at a card
  that says a hidden value is in it (cap `secret_value`), and `Router.check` refuses only a copy of such a secret
  that the user did not type (`C5.check.secret`); a proposer that copies a PIN into a note is decided like any
  other, with the copy shown as `‹secret›` in every record. Jev and the LLMs read the hidden view, so a live model
  that answers `‹secret›` differently from the value, or remarks on it, can still give the requester a statistical
  signal; an LLM reply that copies the marker gets the value back only when the conversation holds exactly one
  hidden secret and shows the marker for no other reason. With two or more, the markers stay where the model copied
  them, so a reply that echoes the requester's text shows which of the values it wrote are hidden (every PIN and
  every CVV in one message gives both); a model asked where the markers are can say so in any case. Cards and menus
  hide a secret beyond guessing as a whole token only: a part of one jevtools cut (`sk-live-Q8vR…`) or formatted
  shows there. A number equal to a secret in a history call reaches an LLM as a bare marker and comes back as a
  number, as a wrong guess does, unless the model quotes the marker; the LangChain adapter's tool call `args` (a
  mapping) hold a quoted one, which comes back as a string.
- A free-text reply that the backend reads as a card's `ok` confirms a read, write or external card; a wrong or
  adversarial backend can read a refusal as a confirmation there. Only a click is unambiguous, and only a click
  confirms a critical card (`tiers.<tier>.reply_confirms`; DECISIONS "§3.8.5 a critical card needs a click"). The
  card such a reply answered is spent, a second resume of a pending id while one is running is refused (`PendingClaimedError`, a `KeyError`),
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
- `jevtools serve`'s trace store (`[serve.traces]`) holds every decision's trace, and a trace holds the conversation
  as Jev saw it (profile secrets as `‹secret›`, everything else as sent): keep the directory as private as the
  conversations, on a file system only the proxy writes. Records are signed only when `[serve] trace_key_env` names
  a key; an unsigned store is evidence only for an auditor who trusts the directory, so `jevtools verify --store`
  wants `--key-env` or an explicit `--trusted-store`. A signature does not stop deletion: whoever can write the
  directory can remove a click's record together with the card it answered, which is detected only against the
  decision log's `trace_id` of that request. The decision log holds no argument value, message, token or profile
  secret, but it names principals, tools, rules and timings: treat it as operational data.
- An agent run store (`SqliteRunStore`) seals every row with its own key, so a row written or changed without it is
  refused, but the seal proves a row authentic, not current: whoever can write the file can delete a `running` or
  `done` ledger row (re-opening a key, which may then execute again) or a tombstone (re-opening a resumed run), and
  can put back an old paused row, which resumes again. Keep the file writable by the agents' user only. Rows expire
  by the store's clock: the processes sharing a file must agree on the time, and one whose clock runs 7 days ahead
  treats done keys as expired. A key interrupted while its executor ran stays in doubt and never runs again by
  itself; `in_doubt()` lists such keys for the host to resolve. In another process a confirm card, or a reply such as
  "yes", comes back instead of executing: only a clarify answered in free text resumes there.
