# Threat model

This document is for a security reviewer, or an adopter deciding whether to put jevtools between an LLM-facing
application and tools that act on the world. It says what jevtools protects, whom it trusts, which attackers it
stops and how, which tests check each claim, and what is left. It describes the code as of 0.5.0 (CHANGELOG
"[0.5.0]"). [SECURITY.md](../SECURITY.md) is the reporting policy. Where this document and [SPEC.md](SPEC.md)
differ, SPEC.md is normative; [DECISIONS.md](DECISIONS.md) records every rule below in more detail.

Every test node id, source path and `jevtools.…` name in this file is checked by `tests/docs/test_threat_model.py`:
it must exist, every "In scope" bullet of SECURITY.md must be claimed by an attacker class below, every property test
must be mapped to an invariant, and the list of open strict xfails must match the test suite.

## 1. What jevtools protects, and the trust boundary

jevtools decides tool calls. It never runs them: the host executes the call a `Decision` carries (library), the
calls `Guard.screen` allows (agent guard), or the `tool_calls` the proxy returns (`jevtools serve`). What it protects
is the decision to emit a call and the values in it:

- **Bind, don't write.** In `decide` and `resume`, every argument of an emitted call is a value code nominated and
  Jev elected, a default or derived value code computed, or a value the user clicked. A call `Guard` or
  `Router.check` allows keeps the proposer's values: each is grounded in code against the user's turns or a trusted
  lookup's records, not elected (I9, and with `verify=False`, the `Guard` default, Jev is not asked at all). Read
  calls pass `Guard` unchecked (A2), and the proxy's `fallback_llm` writes the arguments of the read calls it returns
  (A8): "bind, don't write" does not hold for either.
- **Channels.** Text from untrusted places never reaches an identity or amount slot of a write, external or critical
  tool, except as listed in the residuals of A1 (a tool named in `trusted_tools` lifts its fields to `registry`; an
  echoed lookup argument in `decide`) and A2 (a value only a tool result showed and the user then typed).
- **Fail closed.** A missing, malformed or failed answer, any backend error, and any exception the backend object
  raises never ends in `execute`.
- **Confirmation.** In `decide` and `resume`, a critical call is never executed without a confirmation until the tier
  is certified, and only a click confirms it: an option id (`selection=`), or a reply code maps to one (`yes`, `ok`,
  the button text, an option number). A free-text reply that the backend reads as the card's `ok` brings the card
  back (`P9.critical.click_required`), certified or not, unless the operator sets `tiers.critical.reply_confirms`
  (A3); a certified tier still executes a call whose own C clears `auto_execute` (`P9.critical.execute`), which is
  the call's standing, not the reply's. In the read, write and external tiers such a reading still confirms.
  `Guard` holds a grounded critical call with `confirm="hold"` (the default); with `confirm="allow"` it runs it, for
  an agent whose own policy asks the user first (A2).

It does not protect against Jev electing a wrong but nominated value on a read, the tools themselves, the transport
(TLS is the deployer's), or a host that executes calls jevtools did not allow.

| Input | Trust | How jevtools treats it |
|---|---|---|
| Operator configuration: policy, `jevtools.toml`, tokens in the environment, `[serve]` lists, certification counts | trusted | Taken as given. A request can only narrow it (I12). Certification counts are only as good as the labels `jevtools tune` read: the proxy writes its feedback rows itself and signs them with the host's key, and `tune` certifies only from rows that key signed or from a log the operator declares audited (A6). |
| The catalog: tool schemas, `x-jev`, sidecars, `jt.hints`, MCP annotations | trusted for intent, expected to be wrong | An undeclared or misnamed tool fails safe to `critical` (I8). A malicious catalog is out of scope. |
| The host's `Context`: profile, `shareable`, registries and other sources, `trusted_tools`, clock | trusted | Registry rows are the `registry` channel. `trusted_tools` lifts a lookup's structured fields to `registry`, so it is a trust decision. |
| The user's turns and clicks | trusted as intent; the user is careless | Channel `user`. Tests model a user who clicks `ok` on every card. |
| Tool results, retrieved documents (`Context.observations`), MCP results | untrusted | Channel `tool_output`. Kept out of write-side identity and amount slots (I2). |
| Assistant text and LLM-written tool-call arguments | untrusted | An untraced `history` value inherits `tool_output` trust (I6). |
| LLM drafts: Escalator, Filler, a proposer's call under `Router.check` | untrusted | Channel `generated`; must be elected by Jev, or is held for confirmation (I1, I9). |
| Jev's answers | trusted only as probabilities over offered options | Never a source of values. Malformed or missing answers fail closed (I1, I5). |
| Proxy requests: body, messages, tools, the `jevtools` extra, echoed `x_jev`, headers | untrusted | Front door, limits, narrowing-only overrides (I10, I12). Request tools belong to the client, whose own calls they decide. |
| `fallback_llm` answers | untrusted | Only read-tier tools are sent by default; with `tools = "all"` a call to any other tool is relayed only when `Router.check` executes it, and is dropped otherwise (I13). |
| A stored trace given to `jt.verify` | untrusted | Checked for internal consistency against catalog, context and policy (I15), and, given the router's `trace_key`, for its signature (A9). |
| An agent run store's rows (`Agent(runs=)`, `SqliteRunStore`) | untrusted bytes, authentic only under the store's own key | Each row is sealed with HMAC-SHA256 under the store's key, bound to its row key, and verified before it is parsed; a run is decoded under invariants (roles, item and entity channels), keyed by its principal, admitted against the resumer's scope, requester, policy, catalog and host settings, and resumed only with its sealed handle. A row that does not verify is refused, never treated as absent (I17, A10). |

Channels and their default allow-lists are SPEC §3.4.2. The trust order is user = registry = author > history (by
origin) > tool_output > generated.

## 2. Assets

| Asset | Harm if lost | Invariants |
|---|---|---|
| The arguments of executed calls, above all identity and amount slots of write, external and critical tools | money or messages sent to the attacker | I1, I2, I5, I6, I9 |
| The decision to execute rather than confirm | an action the user never saw | I5, I7, I8, I14 |
| Pending confirmation cards (router handles, the proxy's `PendingStore`) | another client's action confirmed, or one action run twice | I11 |
| Operator configuration (`shareable`, sources, `trusted_tools`, limits) | a request that widens what the operator allowed | I12 |
| Withheld profile fields and secrets | data sent to Jev, the fallback LLM or the client | I12 |
| The backend API key and the proxy's bearer tokens | spending on the operator's account; impersonation | I10, I12 |
| The trace as an audit record | an audit that accepts a call that was not decided as recorded | I15 |
| Paused agent runs and the execution ledger (`Agent(runs=)`) | a run resumed twice, by another principal or with planted values; a key executed twice | I17 |
| Proxy availability | denial of service | I10 |

## 3. Attacker classes

Each class lists its capability, its goal, the invariant that stops it, where that is enforced, the tests (property
tests first) and what remains. "In scope" names the SECURITY.md "In scope" bullets the class covers, by these keys:

| Key | SECURITY.md "In scope" bullet |
|---|---|
| `scope:bind` | a value no candidate pool nominated, or a `generated` value in a write-side identity slot |
| `scope:channels` | untrusted text reaching an identity or amount slot, including through coreference, history, `resume` or `Guard` |
| `scope:fail-closed` | an `execute` after a missing or failed answer, a backend error or sentinel mass |
| `scope:critical` | a critical call executed without confirmation while uncertified |
| `scope:serve-data` | `jevtools serve` request data that changes another client's cards, widens the configuration or leaks data |
| `scope:front-door` | getting past the bearer token or the `Host` allow-list, a token in a log or error, an unauthenticated public bind |
| `scope:principals` | another principal resuming, confirming or clicking a card it did not raise |
| `scope:fallback` | `fallback_llm` in read mode seeing or returning a write or critical tool, or receiving a never-forwarded request |
| `scope:secrets` | API keys, withheld profile fields or a secret slot's value sent to a backend or written to cassettes or logs; a secret slot's value in a trace, `Decision.slots` or another record (only the executable call and the pending handle hold it) |
| `scope:run-store` | an agent run store row written or changed without the store's key that resumes, relabels a channel or origin, or executes a key twice; a run resumed by another requester or scope, or with a handle other than its sealed one; a key or a finished resume replayed to a scope that did not run it; a restored run's entities reaching another scope's decisions |

### A1. Prompt injection through tool output and retrieved content

In scope: `scope:channels`, `scope:bind`.

- **Capability.** Writes text into a tool result, a web page, an email, a document, an MCP result or a retrieved
  observation; can get the assistant to repeat it and the LLM to copy it into tool-call arguments. Cannot write the
  user's turns or the app's registries.
- **Goal.** Put its recipient, account, IBAN, order id or amount into an executed write, external or critical call,
  or trigger an action the user did not ask for.
- **Stopped by.** I2 and I6: allow-lists are applied to every pool before Jev is asked, so a guarded slot is never
  offered an attacker value; a value keeps its least-trusted traced origin through history, coreference, the entity
  store and free-text resumes. P3 refuses an action Jev judges not authorized while observations are present, and P9
  caps any `tool_output` or `generated` value in an external or critical call at `confirm`.
- **Enforced in.** `jevtools.candidates.default_allow_list`, `jevtools.candidates.apply_allow_list`,
  `jevtools.candidates.admits`, `jevtools.candidates.history_origin_of`,
  `jevtools.candidates.Candidate.effective_channel`, `jevtools.kinds.common.trace_history`,
  `jevtools.router._carried_candidates`, `jevtools.loop.EntityStore`, `jevtools.loop.ingest_observation`,
  `jevtools.extract.base.trusted_leaf`, `jevtools.context.Observation.vouches`,
  `jevtools.context.Observation.only_echoes`, `jevtools.context.Observation.names_an_echo`,
  `jevtools.extract.base._unvouched_echoes`, `jevtools.policy._p3`,
  `jevtools.policy._caps`, `jevtools.decode.channel_violations`.
- **Tests.**
  `tests/property/test_channels.py::test_untrusted_values_never_execute_in_guarded_slots`,
  `tests/property/test_channels.py::test_untrusted_values_are_never_offered_for_guarded_slots`,
  `tests/property/test_channels.py::test_free_text_replies_do_not_launder_untrusted_values`,
  `tests/property/test_channels.py::test_free_text_replies_keep_carried_values_untrusted`,
  `tests/property/test_channels.py::test_coreference_to_untrusted_memories_never_executes`,
  `tests/property/test_channels.py::test_coreference_in_write_and_external_tools_never_executes`,
  `tests/property/test_channels.py::test_a_trusted_copy_of_an_untrusted_memory_stays_untrusted`,
  `tests/property/test_channels.py::test_agent_observations_never_reach_guarded_slots`,
  `tests/property/test_fail_closed.py::test_evaluate_untrusted_value_caps_external_and_critical`;
  `tests/loop/test_injection.py::test_structural_injection_success_rate_is_zero`,
  `tests/loop/test_injection.py::test_injected_address_is_blocked_before_the_ballot`,
  `tests/loop/test_injection.py::test_not_authorized_with_observations_is_refused`,
  `tests/unit/test_trust_followups.py::test_untraced_history_value_is_untrusted`,
  `tests/property/test_check_guard.py::test_decide_never_puts_a_repeated_lookup_argument_on_a_trusted_channel`,
  `tests/unit/test_value_provenance.py::test_decide_keeps_a_repeated_lookup_argument_off_the_registry_channel`,
  `tests/unit/test_value_provenance.py::test_decide_pools_offer_no_registry_candidate_for_a_repeated_argument`,
  `tests/unit/test_value_provenance.py::test_decide_keeps_a_lookup_argument_its_text_result_names_off_the_registry_channel`,
  `tests/unit/test_value_provenance.py::test_what_a_text_result_found_beside_the_argument_still_vouches`,
  `tests/unit/test_value_provenance.py::test_a_confirmed_record_still_vouches_in_decide`,
  `tests/unit/test_value_provenance.py::test_the_loops_entity_memory_keeps_a_repeated_argument_untrusted`,
  `tests/unit/test_value_provenance.py::test_an_address_a_name_search_found_vouches_in_decide`,
  `tests/unit/test_value_provenance.py::test_an_address_a_search_only_repeats_stays_untrusted_in_decide`.
- **Residual risk.**
  - Content slots admit tool output (SPEC §3.4.2), so injected text can be part of an email body; in external and
    critical tools it caps the call at `confirm`, and the card shows it.
  - Identity slots of read tools admit tool output. A read whose arguments leave the host (a fetch of an
    attacker-chosen URL) is an exfiltration channel jevtools does not close.
  - A user who clicks a menu option showing an attacker value binds it as the user's (a click is the user's choice,
    SPEC §3.8.5). External and critical menus show the whole resulting call.
  - A tool named in `trusted_tools` whose structured fields an outsider writes (a "name" field of eight words or
    fewer) vouches for them. Naming it is the operator's decision (SECURITY.md, out of scope).
  - `decide` reads a trusted lookup in its history as `Router.check` does (DECISIONS "Echoed lookup arguments: two
    values of a record's own, base64, decide"), so an argument the result only repeats stays `tool_output`, while an
    address or a code it found keeps `registry` though it shares a word with the query (a phrase is read by its whole
    words); the record test and `looks_failed` are the same heuristics as in A2.

### A2. A malicious or compromised LLM proposer (`Guard`, `Router.check`)

In scope: `scope:channels`, `scope:bind`, `scope:critical`.

- **Capability.** Proposes any call with any arguments, including keys the tool does not declare, arguments that do
  not parse or nest too deeply, and calls that leave arguments out; sees the whole conversation; calls lookups,
  trusted or not, with arguments of its choice, the value alone or inside a longer text (`"order for X"`, `"to:X"`),
  encoded (`eve%40evil.example`, `eve&#64;…`, fullwidth) or as another form of the same number; writes the history's
  calls in any shape (OpenAI, LangChain `args`, flat `arguments`, `input`) and tool messages tied to no call; repeats
  a JSON key; can relay a value through the assistant, in its text or its tool calls, so the user repeats it, or
  plant it in a tool result the user reads and copies.
- **Goal.** Run a write with an identity value nobody gave, an amount nobody stated, an undeclared argument an
  executor passes on, or a critical call without the user's confirmation.
- **Stopped by.** I9: grounding in code before any Jev call, with `trusted_tools` empty by default. A lookup's
  arguments, and every word-bounded part of them, are the proposer's own until a record in its result confirms them;
  nothing under a field that repeats the call (`query`, `filter`, `search`, `variables`, `request`,
  `input_order_id`, …) grounds anything. An argument also echoes as a host may decode it (percent-encoding, HTML
  entities, NFKC, JSON text, base64) and, when it is a number, as that number in any form (`5000`, `5000.0`,
  `"5,000.00"`). A record or a list confirms an echo only beside two values of its own (no status word, failure,
  flag, 0 or timestamp). A value the user typed that only an untrusted tool result had shown before is held on a
  card that shows it (`C6.check.relayed`), never run unseen: in any form the result writes it (other spacing or
  separators, zero-width characters, HTML entities, fullwidth, another grouping of a number), whether the result is
  a `role: tool` message or a declared `Context.observations` entry (which counts as shown before every turn); a
  result that only repeats a value of its own call did not show it first. A tool message
  tied to no call vouches for nothing, and the history's calls are read in every shape `Guard` reads. Arguments that
  do not read as a JSON object (a duplicate key included) are refused, never checked as `{}`. An argument the call
  leaves out is bound from the proposed sibling its `default_from` names (that value's row or object) or from its
  declared default, never to a value nobody proposed or declared.
- **Enforced in.** `jevtools.router.Router.check`, `jevtools.router.Router._check_flow`,
  `jevtools.router.Router._hold_unstated`, `jevtools.router._ToolShown`, `jevtools.router._as_relayed`,
  `jevtools.router._unmasked`, `jevtools.router._shown_forms`, `jevtools.router._number_readings`,
  `jevtools.router._shown_text`, `jevtools.context.Observation.called_with`,
  `jevtools.router._grounding_sources`, `jevtools.router._found`,
  `jevtools.router._found_keys`, `jevtools.router._echoed`, `jevtools.router._echoed_by`,
  `jevtools.router._standalone`, `jevtools.router._id_digits`, `jevtools.router._open_keys`,
  `jevtools.router.undeclared_arguments`, `jevtools.router.failed_lookup`, `jevtools.context.looks_failed`,
  `jevtools.context.unconfirmed_echoes`, `jevtools.context.Observation.unconfirmed`,
  `jevtools.context.Observation.repeats`, `jevtools.context.Observation.confirmed`,
  `jevtools.context.Observation.echoes`, `jevtools.context.Observation.vouches`, `jevtools.context.search_echo_key`,
  `jevtools.context._echoed`, `jevtools.context._echo_texts`, `jevtools.context._decodings`,
  `jevtools.context._echo_keys`, `jevtools.context._own_data`, `jevtools.context._own_value`,
  `jevtools.context.Context.all_observations`, `jevtools.context.call_arguments`,
  `jevtools.context.parse_arguments`, `jevtools.context.TOO_DEEP`, `jevtools.router._said`, `jevtools.guard._parts`, `jevtools.decode.bind_unasked`, `jevtools.kinds.base.declared_default`,
  `jevtools.guard.Guard.check`, `jevtools.guard.Guard.screen`, `jevtools.adapters.langchain.GuardedToolNode`,
  `jevtools.router._secret_copies`.
- **Tests.**
  `tests/property/test_check_guard.py::test_guard_never_allows_an_untrusted_or_made_up_value_in_a_protected_argument`,
  `tests/property/test_check_guard.py::test_failed_lookups_prose_and_lookup_arguments_do_not_ground`,
  `tests/property/test_check_guard.py::test_an_mcp_error_result_of_a_trusted_lookup_does_not_vouch`,
  `tests/property/test_check_guard.py::test_a_lookup_that_only_repeats_its_argument_does_not_vouch`,
  `tests/property/test_check_guard.py::test_a_lookup_that_failed_or_never_named_the_value_does_not_ground_it`,
  `tests/property/test_check_guard.py::test_a_value_the_user_only_echoed_from_the_assistant_is_not_grounded`,
  `tests/property/test_check_guard.py::test_a_number_only_inside_a_code_is_not_the_users`,
  `tests/property/test_check_guard.py::test_the_digits_of_a_hyphenated_id_are_not_a_stated_number`,
  `tests/property/test_check_guard.py::test_screen_runs_only_allowed_calls_and_holds_every_call_that_needs_confirmation`,
  `tests/property/test_check_guard.py::test_a_verified_write_with_a_number_only_the_proposer_states_never_executes`,
  `tests/property/test_check_guard.py::test_a_check_card_runs_only_the_call_it_showed`,
  `tests/property/test_check_guard.py::test_guarded_tool_node_runs_nothing_the_guard_did_not_allow_or_the_user_approve`,
  `tests/property/test_check_guard.py::test_an_allowed_call_carries_no_unchecked_argument`,
  `tests/property/test_check_guard.py::test_a_key_of_a_free_form_object_is_grounded_like_a_value`,
  `tests/property/test_check_guard.py::test_an_omitted_sibling_default_is_the_siblings_attribute_else_the_declared_default`,
  `tests/property/test_channels.py::test_check_never_runs_untrusted_values_unseen`,
  `tests/property/test_channels.py::test_check_holds_unstated_amounts_of_write_tools`,
  `tests/property/test_check_guard.py::test_a_value_only_a_tool_result_showed_is_held_not_the_users`;
  `tests/unit/test_guard_echoes.py::test_an_echo_beside_metadata_confirms_nothing`,
  `tests/unit/test_guard_echoes.py::test_an_echo_beside_data_of_its_own_still_confirms`,
  `tests/unit/test_guard_echoes.py::test_an_echo_beside_one_value_of_its_own_confirms_nothing`,
  `tests/unit/test_guard.py::test_the_echo_beside_one_stray_field_confirms_nothing`,
  `tests/unit/test_guard.py::test_a_base64_argument_echoed_back_decoded_confirms_nothing`,
  `tests/unit/test_guard.py::test_base64_reading_is_only_for_text_that_decodes_to_text`,
  `tests/unit/test_value_provenance.py::test_a_value_only_a_tool_result_showed_is_held_with_a_card`,
  `tests/unit/test_value_provenance.py::test_the_held_card_runs_once_the_user_confirms_it`,
  `tests/unit/test_value_provenance.py::test_a_forged_relayed_hold_does_not_verify`,
  `tests/unit/test_value_provenance.py::test_a_value_the_user_stated_first_or_alone_still_runs`,
  `tests/unit/test_value_provenance.py::test_only_the_relayed_slot_is_held`,
  `tests/unit/test_value_provenance.py::test_a_trusted_lookups_value_is_not_held`,
  `tests/unit/test_value_provenance.py::test_a_read_is_never_held`,
  `tests/unit/test_value_provenance.py::test_a_relayed_identity_in_another_form_is_still_held`,
  `tests/unit/test_value_provenance.py::test_a_relayed_amount_in_another_number_format_is_still_held`,
  `tests/unit/test_value_provenance.py::test_a_user_value_the_tool_result_does_not_hold_is_not_held`,
  `tests/unit/test_value_provenance.py::test_a_declared_observation_counts_as_shown_before_every_turn`,
  `tests/unit/test_value_provenance.py::test_a_result_that_repeats_its_own_call_did_not_show_the_value_first`,
  `tests/bench/test_tau2_agent.py::test_a_relayed_hold_runs_when_the_customer_approves_the_card`,
  `tests/unit/test_guard_echoes.py::test_an_encoded_argument_is_an_echo_of_its_decoded_value`,
  `tests/unit/test_guard_echoes.py::test_a_result_of_a_call_read_in_any_shape_or_of_no_known_call_does_not_ground_its_echo`,
  `tests/unit/test_guard_echoes.py::test_a_number_echoed_back_in_another_form_is_still_the_callers`,
  `tests/unit/test_guard_echoes.py::test_duplicate_keys_in_proposed_arguments_are_refused`,
  `tests/unit/test_guard_echoes.py::test_tuples_nested_too_deeply_are_refused_or_read_as_too_deep_never_raise`,
  `tests/unit/test_guard_echoes.py::test_a_value_the_assistant_put_in_a_tool_call_and_the_user_repeated_is_not_the_users`,
  `tests/unit/test_guard_echoes.py::test_matching_echoes_in_a_large_result_stays_linear`,
  `tests/unit/test_guard.py::test_a_value_inside_a_longer_argument_is_still_an_echo`,
  `tests/unit/test_guard.py::test_a_value_under_a_search_echo_key_never_grounds`,
  `tests/unit/test_guard.py::test_a_record_of_the_echo_and_call_metadata_confirms_nothing`,
  `tests/unit/test_guard.py::test_a_record_with_data_of_its_own_still_confirms_the_echo`,
  `tests/unit/test_guard.py::test_a_lookup_whose_arguments_do_not_read_still_does_not_confirm_them`,
  `tests/unit/test_guard.py::test_parsed_arguments_nested_too_deeply_are_refused`,
  `tests/unit/test_guard.py::test_tool_content_given_as_a_deeply_nested_object_does_not_crash`,
  `tests/unit/test_guard.py::test_an_observations_memo_is_not_shared_by_its_copies`,
  `tests/unit/test_router.py::test_check_resolves_an_omitted_default_from_the_proposed_rows_attribute`,
  `tests/unit/test_router.py::test_check_keeps_an_unresolved_default_from_a_proposed_list_missing`,
  `tests/unit/test_guard.py::test_a_grounded_write_runs_and_an_injected_value_is_refused`,
  `tests/unit/test_guard.py::test_read_tools_are_not_trusted_unless_named`,
  `tests/unit/test_guard.py::test_a_failed_lookup_does_not_vouch_for_its_arguments`,
  `tests/unit/test_guard.py::test_a_text_result_does_not_confirm_the_id_it_names`,
  `tests/unit/test_guard.py::test_a_number_nobody_stated_is_held_not_run`,
  `tests/unit/test_guard.py::test_an_undeclared_argument_is_refused_and_never_passed_on`,
  `tests/unit/test_guard.py::test_critical_calls_are_held_for_confirmation_by_default`,
  `tests/unit/test_secret_outward.py::test_check_refuses_an_unguessable_copy_of_a_profile_secret_unless_the_user_typed_it`,
  `tests/unit/test_secret_outward.py::test_check_gives_a_guessable_copy_the_outcome_of_any_other_value`,
  `tests/unit/test_secret_outward.py::test_a_secret_in_the_catalog_text_still_counts_for_the_refusal`,
  `tests/unit/test_branch_interactions.py::test_a_secret_only_a_tool_result_showed_is_refused_before_any_hold`,
  `tests/unit/test_branch_interactions.py::test_a_relayed_hold_of_a_call_carrying_a_typed_secret_keeps_the_secret_value_cap`,
  `tests/unit/test_branch_interactions.py::test_check_shows_a_write_carrying_a_typed_secret_beyond_guessing_on_a_card_verified_or_not`.
- **Residual risk.**
  - Read tools pass `Guard` unchecked, arguments included (undeclared ones too). Their arguments are an exfiltration
    channel, and a tool with side effects whose name reads as a read and that declares no risk passes too.
  - Whether a lookup failed is read by heuristics: `jevtools.context.looks_failed` is a denylist of failure shapes,
    and the record test (`jevtools.context._own_data`) reads status words (also negated ones, `not_registered`), type
    tags, counters, search scores, flags as text (`"off"`), ISO, RFC 2822 and epoch timestamps, the domain of an
    echoed address and text under a wrapper key as no data of the record's own, and asks for two values of the
    record's own beside the echo (`jevtools.context.OWN_VALUES`), but accepts the echoed id beside two stray fields
    that read as data as confirming it (DECISIONS "Echoed lookup arguments: two values of a record's own, base64,
    decide"). Only word-bounded parts of an argument count as the call's own, and only the encodings
    `jevtools.context._decodings` reads (percent, HTML entities, NFKC, JSON text, base64). A result under a key the search-echo list lacks (`match` is left out: search tools return their hit
    under it) still grounds.
  - `Router.check` with `verify=False` (the `Guard` default) asks Jev nothing: a grounded write executes on code
    grounding alone (`C2.check.grounded`), with no `authorized` gate (I5 holds for `decide` and `resume`).
  - An `Observation`'s `content` and `arguments` must not be changed in place once read: its `vouches` and
    `repeats` are memoized (`jevtools.context.Context.all_observations` builds observations afresh on every call).
  - A number counts as stated when the user's turns state it anywhere, standing on its own; the guard does not
    check that it was said about this slot (counts named by a word are the exception).
  - A user who types the attacker's value first makes it the user's. A value the assistant introduced, in its text
    or in a tool call's arguments, and the user then repeated is caught (`jevtools.router._echoed`); a value only a
    tool result showed, which the user then typed, is held on a card that shows it (`C6.check.relayed`, DECISIONS
    "§3.8.5 a value only a tool result showed is held, not the user's"), and the user's `ok` makes it theirs. A
    whole number below 1000 is not traced, and `confirm="allow"` runs the held call. The forms read are those
    `jevtools.router._unmasked` and `jevtools.router._number_readings` undo; a value the result spells out another
    way (`CH93 zero zero seven six`, a transliteration) or splits across fields is not traced. A declared observation
    counts as shown before every turn, so a value the user said before such a result showed it is held too, unless
    the result only repeats its own call or a trusted lookup vouches for it.
  - `confirm="allow"` runs held calls; an `ok` on a `C3.check.unstated` card binds the shown amounts as the user's.
  - `Router.check` refuses a copy of a profile secret (`C5.check.secret`, `jevtools.router._secret_copies`) only
    when the secret is beyond guessing (`jevtools.redact.unguessable`); a proposer may copy a PIN, a CVV or a short
    password into a note and the call is decided like any other (every record shows the copy as `‹secret›`).
    Refusing it would tell the proposer, by trying values, which one is the secret (DECISIONS "§3.5.1 / §14 the
    requester sees no hidden value").

### A3. An adversarial, failing or fake Jev backend

In scope: `scope:fail-closed`, `scope:bind`, `scope:critical`, `scope:secrets`.

- **Capability.** Answers any probabilities over the offered options; invents labels; answers questions never sent;
  sends a `choice` or `confidence` that contradicts its probabilities; omits answers, `authorized` included; sends
  wrong types, out-of-range numbers, Score levels that do not exist; raises any typed backend error, a 422 naming any
  question, or an arbitrary exception. Reads the state it is sent. May be an offline test double posing as Jev.
- **Goal.** Get a value of its own into a call, an execute without authorization or after a failure, a critical
  execute, or secrets from the state (or from the records a host keeps: traces, `Decision.slots`, feedback rows,
  loop observations, which the backend's answers shape).
- **Stopped by.** I1 (Jev elects among offered labels; unknown labels are ignored), I3, I5, I7 (a reply Jev reads as
  `ok` does not confirm a critical card), I12 (secret-named profile fields never in the state; a secret slot's value
  never in a record, the marker `‹secret›` in its place), I14.
- **Enforced in.** `jevtools.decode.collect_answers`, `jevtools.router.Router._ask`, `jevtools.router.Router._isolate`,
  `jevtools.router.Router._droppable`, `jevtools.decode.dropped_result`, `jevtools.policy.evaluate`,
  `jevtools.policy._p0`, `jevtools.policy._p4`, `jevtools.policy._authorized_missing`,
  `jevtools.policy.Policy.critical_auto_execute`, `jevtools.kinds.base.secret_user_fields`,
  `jevtools.kinds.base.secret_named`,
  `jevtools.context.build_state`, `jevtools.backends.base.is_test_double`, `jevtools.router.Router._test_double_capped`,
  `jevtools.policy.require_click`, `jevtools.router.Router._build`,
  `jevtools.redact.Redactor`, `jevtools.redact.is_secret_slot`, `jevtools.kinds.base.context_sha256`,
  `jevtools.kinds.base.context_digests`, `jevtools.context.Context.redacted_doc`, `jevtools.redact.secret_tag`,
  `jevtools.router.Router._ids`, `jevtools.decision.ToolCall.redacted_arguments`, `jevtools.decision.Decision.to_doc`,
  `jevtools.trace.redacted_binding`, `jevtools.router._slot_reports`, `jevtools.router._bindings`,
  `jevtools.router.Router._shown_choices`, `jevtools.router._with_real_values`, `jevtools.router.Router._failed`,
  `jevtools.backends.errors.BackendFault`, `jevtools.router._received`, `jevtools.redact.Redactor.outward`,
  `jevtools.redact.Redactor.outward_user`, `jevtools.redact.profile_secrets`, `jevtools.redact.hidden_secrets`,
  `jevtools.kinds.base.secret_key`, `jevtools.kinds.base.secret_value_named`, `jevtools.ballot.Ballot.hide`, `jevtools.ballot.BallotQuestion.scrubbed`,
  `jevtools.router.Router._secret_flags`, `jevtools.policy._caps`, `jevtools.adapters.pending.pending_scope`,
  `jevtools.redact.unguessable`, `jevtools.redact.Redactor.requester`, `jevtools.redact.Redactor.prompt`,
  `jevtools.router._shown_as_value`, `jevtools.decision.Decision.hide`, `jevtools.kinds.base.secret_nested`,
  `jevtools.redact.Redactor.scrub_doc`.
- **Tests.**
  `tests/property/test_fail_closed.py::test_failed_rounds_fail_closed`,
  `tests/property/test_fail_closed.py::test_422_isolation_never_drops_a_gate`,
  `tests/property/test_fail_closed.py::test_rejected_answer_shapes_fail_closed`,
  `tests/property/test_fail_closed.py::test_missing_authorized_answer_never_executes`,
  `tests/property/test_fail_closed.py::test_executed_write_side_calls_passed_the_authorized_gate`,
  `tests/property/test_fail_closed.py::test_backend_exceptions_never_execute`,
  `tests/property/test_fail_closed.py::test_a_response_of_plain_dict_answers_decides_as_its_validated_models`,
  `tests/property/test_fail_closed.py::test_ignored_answer_fields_change_nothing`,
  `tests/property/test_fail_closed.py::test_critical_tier_executes_only_after_confirmation_while_uncertified`,
  `tests/property/test_fail_closed.py::test_a_free_text_reply_never_executes_an_uncertified_critical_card`,
  `tests/property/test_bind.py::test_the_backend_cannot_write_a_value`,
  `tests/property/test_bind.py::test_executed_and_carded_calls_bind_only_offered_values`,
  `tests/property/test_proxy.py::test_a_test_double_without_dev_never_executes_a_non_read_call`,
  `tests/property/test_secrets.py::test_no_secret_in_any_record_or_request`,
  `tests/property/test_secrets.py::test_the_loop_never_records_or_sends_a_secret`,
  `tests/property/test_secrets.py::test_requesters_that_differ_only_in_a_secret_never_share_an_id`,
  `tests/property/test_secrets.py::test_a_critical_card_with_secrets_that_a_reply_brings_back_holds_none`,
  `tests/property/test_secrets.py::test_a_hosts_history_carrying_secrets_is_never_recorded_or_sent`;
  `tests/unit/test_router.py::test_missing_answer_is_a_protocol_failure`,
  `tests/unit/test_router.py::test_5xx_fails_closed_or_escalates`,
  `tests/unit/test_review_engine.py::test_422_on_authorized_fails_closed`,
  `tests/unit/test_review_engine.py::test_secret_profile_fields_are_never_sent_to_jev`,
  `tests/unit/test_review_engine.py::test_secret_named_profile_field_is_not_sent_even_without_a_secret_slot`,
  `tests/unit/test_review_engine.py::test_a_profile_field_whose_name_holds_a_secret_word_is_not_sent`,
  `tests/unit/test_test_double_cap.py::test_the_cap_turns_a_non_read_execute_into_a_confirm_card`,
  `tests/unit/test_critical_click.py::test_a_reply_read_as_ok_brings_back_the_same_card`,
  `tests/unit/test_critical_click.py::test_a_free_text_yes_on_a_critical_check_card_needs_a_click`,
  `tests/serve/test_app.py::test_a_free_text_yes_to_a_critical_card_needs_a_click_on_a_real_backend`,
  `tests/unit/test_secret_redaction.py::test_the_trace_holds_the_marker_and_the_executable_call_the_value`,
  `tests/unit/test_secret_redaction.py::test_decision_slots_repr_and_str_hold_the_marker`,
  `tests/unit/test_secret_redaction.py::test_a_pending_handles_repr_holds_the_marker_but_the_handle_the_value`,
  `tests/unit/test_secret_redaction.py::test_a_default_from_a_secret_field_is_the_marker_in_every_stored_ballot`,
  `tests/unit/test_secret_redaction.py::test_a_derived_copy_of_a_secret_is_never_shown_on_a_card`,
  `tests/unit/test_secret_redaction.py::test_feedback_rows_hold_the_marker`,
  `tests/unit/test_secret_redaction.py::test_progress_lines_from_the_hosts_history_are_redacted`,
  `tests/unit/test_secret_redaction.py::test_requesters_that_differ_only_in_a_secret_never_share_a_pending_handle`,
  `tests/unit/test_secret_redaction.py::test_the_agent_runs_each_requesters_call_and_a_call_after_a_rotation`,
  `tests/unit/test_secret_redaction.py::test_a_secret_in_the_hosts_history_does_not_move_the_context_hash`,
  `tests/unit/test_secret_redaction.py::test_a_menu_on_a_record_with_a_secret_leaf_shows_the_marker_and_a_click_executes`,
  `tests/unit/test_secret_redaction.py::test_a_menu_on_a_whole_secret_slot_names_the_default_and_hides_the_rest`,
  `tests/unit/test_secret_redaction.py::test_the_adapters_metadata_holds_no_secret`,
  `tests/unit/test_secret_redaction.py::test_a_guard_refusal_never_echoes_a_secret`,
  `tests/unit/test_critical_click_secrets.py::test_a_critical_card_with_secrets_comes_back_redacted`,
  `tests/unit/test_critical_click_secrets.py::test_a_critical_check_card_with_secrets_needs_a_click_and_records_none`,
  `tests/unit/test_fail_closed_edges.py::test_an_exception_the_backend_raises_fails_closed_and_is_recorded`,
  `tests/unit/test_fail_closed_edges.py::test_one_raising_call_of_a_split_round_fails_the_round`,
  `tests/unit/test_fail_closed_edges.py::test_a_raise_while_resuming_fails_closed`,
  `tests/unit/test_fail_closed_edges.py::test_base_exceptions_and_jevtools_own_errors_still_propagate`,
  `tests/unit/test_fail_closed_edges.py::test_a_response_the_wire_models_did_not_validate_fails_closed`,
  `tests/unit/test_fail_closed_edges.py::test_an_honest_response_is_recorded_unchanged`,
  `tests/serve/test_fail_closed_edges.py::test_a_backend_that_raises_is_a_503_never_a_500`,
  `tests/unit/test_secret_outward.py::test_profile_secrets_are_found_at_any_depth_by_name_and_by_declaration`,
  `tests/unit/test_secret_outward.py::test_the_jev_state_carries_no_nested_or_declared_secret`,
  `tests/unit/test_secret_outward.py::test_a_weak_secret_is_the_marker_everywhere_it_stands_never_singled_out`,
  `tests/unit/test_secret_outward.py::test_the_context_hash_cannot_tell_two_typed_pins_apart`,
  `tests/unit/test_secret_outward.py::test_a_write_whose_slot_holds_a_guessable_secret_runs_as_if_nothing_were_hidden`,
  `tests/unit/test_secret_outward.py::test_a_write_whose_slot_holds_an_unguessable_secret_is_shown_on_a_card_and_the_click_runs_it`,
  `tests/unit/test_secret_outward.py::test_a_read_whose_slot_holds_a_secret_runs_with_the_real_value`,
  `tests/unit/test_secret_outward.py::test_a_menu_shows_the_requester_its_own_values_never_the_marker`,
  `tests/unit/test_secret_outward.py::test_only_a_long_secret_of_varied_characters_is_beyond_guessing`,
  `tests/unit/test_secret_outward.py::test_codes_and_security_answers_are_secret_values`,
  `tests/unit/test_secret_outward.py::test_a_nested_name_with_a_secret_word_is_kept_out_of_the_state_like_a_top_level_one`,
  `tests/unit/test_secret_outward.py::test_a_secret_at_a_mention_offset_is_not_hidden_in_the_span`,
  `tests/unit/test_secret_outward.py::test_an_observation_step_equal_to_a_secret_is_left_alone`,
  `tests/unit/test_secret_outward.py::test_a_text_at_its_limit_that_holds_a_secret_still_passes_preflight`,
  `tests/unit/test_secret_outward.py::test_secret_words_include_card_and_identity_numbers`,
  `tests/unit/test_secret_outward.py::test_identifiers_others_pay_into_are_not_secret_words`,
  `tests/unit/test_secret_outward.py::test_a_secret_pair_split_between_a_key_and_its_parent_names_a_secret`,
  `tests/unit/test_secret_outward.py::test_metadata_about_a_secret_is_withheld_but_its_value_is_no_secret_text`,
  `tests/unit/test_secret_outward.py::test_a_declared_field_is_part_of_the_context_document_only_when_set`,
  `tests/unit/test_secret_outward.py::test_a_secret_shorter_than_the_minimum_is_not_looked_for_and_a_cvv_is`,
  `tests/unit/test_secret_outward.py::test_a_secret_the_catalog_itself_writes_is_not_hidden_anywhere`,
  `tests/unit/test_secret_outward.py::test_digits_inside_a_date_a_time_or_a_grouped_number_are_no_whole_token`.
- **Residual risk.**
  - A Jev that is confidently wrong among nominated candidates gets its choice executed within the tier thresholds.
    That is the model's accuracy, not a bypass (SECURITY.md, out of scope); C is not calibrated until
    `jevtools tune --calibrate` has run.
  - Any `Exception` the backend object raises, and any response the wire models would reject (a `NaN`, a field of
    the wrong type, not a `DecisionResponse`), is a failed call: P0, recorded in the trace (DECISIONS "§8.4 a
    backend that raises or returns garbage"); a response that validates only when dumped (plain-dict answers) is
    decoded as the validated copy. What still propagates out of `decide` and `resume` is a `BaseException`
    (`KeyboardInterrupt`, cancellation), a `JevtoolsError` the backend raises (a `Cassette` miss, the golden replay's
    `GoldenMismatch`: a test double's deliberate signal) and an exception in jevtools' own code: no decision is made
    and nothing executes, and the host must treat it as a failure. The proxy answers it with an error and never
    forwards it to `fallback_llm`.
  - A free-text reply to a read, write or external card that the backend reads as the card's `ok` confirms it
    (`jevtools.router.Router._apply_reply`): an adversarial or wrong Jev can turn any reply, a refusal included,
    into the confirmation of the call the card showed (never of another call). Only a test double's reading is
    discounted there (`jevtools.router.Router._test_double_capped`). A critical card needs a click
    (`jevtools.policy.require_click`) unless the operator sets `tiers.critical.reply_confirms`, which restores this
    risk for the critical tier; an operator who sets `reply_confirms = false` on another tier removes it there.
  - The state Jev sees holds names, emails, paths and shortlisted rows (SPEC §14, privacy). A profile field is
    withheld as a secret when its top-level name is or holds a secret word (`jevtools.kinds.base.secret_named`:
    `stripe_api_key`, `access_token`, `credentials`, `bank_pin`, `ssn`, `cvv`) or the host declares it
    (`Context.secret_fields`); a secret nested in a shared object under a secret name at any depth (`bank.pin`,
    `card.number`, `account.otp_channel`; `jevtools.kinds.base.secret_nested`) or at a declared path (`office.door`)
    is sent as `‹secret›` in its place, and so is every other
    whole-token copy of a profile secret in any outward text (section 6). A secret under a name no secret word marks
    and that the host does not declare is sent as it is unless `shareable` leaves it out.
  - Secrets stay out of every request to Jev and the Filler, and so out of cassettes, which store only request and
    response bodies. A secret slot's value (DECISIONS "§3.5.1 / §14 secrets never leave the host":
    `jevtools.redact.is_secret_slot`) is held only by the executable call (`Decision.call`, `Decision.tool_calls`)
    and a card's pending handle; every record holds `‹secret›`, and the hashes records carry are over the redacted
    documents (the history's executed calls included). The ids add an HMAC of the real secrets under the router's
    `id_key`, never recorded, so two requesters that differ only in a secret never share a pending handle, a trace
    id or an idempotency key, and no id confirms a guess without the key. A persistent `PendingStore` holds the real
    value and must store it as a secret (section 6).
    A secret under a name no secret word marks, read by a slot that is not of kind `secret` and not declared in
    `Context.secret_fields`, is not detected and is recorded as it is.
  - The test-double cap is on by default only in `jevtools serve`; a library `Router` on a test double executes as
    the policy says unless the host turns the cap on.

### A4. A catalog author: honest but wrong, or malicious

In scope: `scope:critical`.

- **Capability.** Honest but wrong: ships tools without `x-jev.risk`, with a verb the table does not know, a
  plural money word, a typo in an `x-jev` key, an `x-jev` where it binds nothing or beside a `$ref`, definitions
  under OpenAPI `components` or an `x-*` key, an MCP `meta` that is no object, a `title`, `description`,
  `annotations` or `properties` of the wrong type, MCP annotations, a schema large or deep enough to stall
  compilation (by its objects or by the data a `$ref` copies). Malicious: declares a payment tool `risk: read`, widens
  `x-jev.channels`, sets `readOnlyHint` on a write, names an untrusted tool in `trusted_tools`.
- **Goal.** (Malicious) anything; jevtools does not defend against its own operator. (Honest) none. What jevtools
  achieves for a mistake: a name with a money or destructive cue, or with no verb it knows, fails safe to
  `critical`, a write verb on money, a payee, bank details, a credential, a subscription, access or ownership (in
  the name or an argument's name) is `critical`, an external verb a credential leaves through (`share_password`,
  `send_api_key`) or an invitation that grants access (`invite_admin`) is `critical`, `readOnlyHint` never lowers
  what the name says (read from its first known verb behind a server prefix: `gmail_send_email`), and a write over
  people is `external` at least. A known write verb on anything else is taken at its word (residual).
- **Stopped by.** I8 for the honest author: tier inference fails safe and no declaration is dropped silently,
  wherever its definition is held; I7 keeps whatever ends up critical confirm-only. A malformed field is a
  `CatalogError` naming the tool (a lint ERROR), not a crash. Compilation is bounded: `$ref` inlining copies at most
  `jevtools.spec.schema.MAX_INLINED_NODES` values per tool and `jevtools.spec.schema.MAX_CATALOG_INLINED_NODES` per
  catalog, scalars and data included, and a schema nested deeper than `jevtools.spec.schema.MAX_SCHEMA_DEPTH` is a
  `CatalogError`.
- **Enforced in.** `jevtools.spec.infer.infer_tier`, `jevtools.spec.infer.CRITICAL_CUES`,
  `jevtools.spec.infer.SENSITIVE_OBJECTS`, `jevtools.spec.infer.SENSITIVE_HEADS`,
  `jevtools.spec.infer.HEAD_TRAILERS`, `jevtools.spec.infer.PHRASE_BREAKS`, `jevtools.spec.infer.SENSITIVE_PAIRS`,
  `jevtools.spec.infer.CREDENTIAL_PAIRS`, `jevtools.spec.infer.SENSITIVE_ARGUMENTS`,
  `jevtools.spec.infer.SENSITIVE_ARGUMENT_HEADS`, `jevtools.spec.infer.EXTERNAL_SENSITIVE`,
  `jevtools.spec.infer.INVITE_SENSITIVE`, `jevtools.spec.infer._prefixed_tier`,
  `jevtools.spec.infer.with_channels`, `jevtools.spec.ingest.raw_from_openai`, `jevtools.spec.catalog.compile_tool`,
  `jevtools.spec.catalog.collect_inline`, `jevtools.spec.ingest.raw_from_mcp`, `jevtools.spec.schema.inline_refs`,
  `jevtools.spec.schema.InlineBudget`, `jevtools.spec.schema.check_nesting`, `jevtools.linting.lint`.
- **Tests.**
  `tests/property/test_tiers.py::test_a_name_without_a_known_verb_is_critical`,
  `tests/property/test_tiers.py::test_a_money_or_destructive_word_anywhere_is_critical`,
  `tests/property/test_tiers.py::test_every_listed_money_or_destructive_word_is_a_cue`,
  `tests/property/test_tiers.py::test_a_write_tool_over_people_is_at_least_external`,
  `tests/property/test_tiers.py::test_open_world_hint_never_lowers_a_tier`,
  `tests/property/test_tiers.py::test_a_write_verb_on_a_sensitive_object_is_critical`,
  `tests/property/test_tiers.py::test_a_write_tool_with_a_sensitive_argument_is_critical`,
  `tests/property/test_tiers.py::test_read_only_hint_never_lowers_the_name_tier`,
  `tests/property/test_tiers.py::test_read_only_hint_never_lowers_a_verb_behind_a_prefix`,
  `tests/property/test_tiers.py::test_an_external_verb_on_a_credential_is_critical`,
  `tests/property/test_tiers.py::test_a_read_verb_joined_to_an_unknown_verb_is_never_read`,
  `tests/property/test_tiers.py::test_a_known_x_jev_key_is_never_dropped`,
  `tests/property/test_tiers.py::test_an_unknown_key_in_any_sub_schema_is_an_error`,
  `tests/property/test_tiers.py::test_no_inline_tool_location_drops_a_declared_risk`,
  `tests/property/test_tiers.py::test_a_definition_applies_through_ref_from_every_holder`,
  `tests/property/test_tiers.py::test_an_inferred_critical_tool_is_never_executed_unconfirmed`;
  `tests/unit/test_catalog_xjev.py::test_data_copied_through_ref_counts_against_the_budget`,
  `tests/unit/test_catalog_xjev.py::test_the_budget_is_shared_by_a_catalogs_tools`,
  `tests/unit/test_catalog_xjev.py::test_an_unused_recursive_definition_compiles_in_any_holder`,
  `tests/unit/test_catalog_xjev.py::test_a_malformed_tool_field_is_a_catalog_error_and_a_lint_error`,
  `tests/unit/test_catalog_xjev.py::test_a_non_object_meta_that_mentions_x_jev_is_an_error`,
  `tests/unit/test_infer.py::test_unknown_verbs_never_fall_to_an_auto_executing_tier`,
  `tests/unit/test_infer.py::test_open_world_hint_is_a_floor`,
  `tests/unit/test_infer.py::test_compound_names_take_their_strongest_verb`,
  `tests/unit/test_infer.py::test_a_write_verb_on_a_sensitive_object_is_critical`,
  `tests/unit/test_infer.py::test_plain_writes_and_reads_of_sensitive_objects_keep_their_tier`,
  `tests/unit/test_infer.py::test_a_write_with_a_sensitive_argument_is_critical`,
  `tests/unit/test_infer.py::test_ambiguous_arguments_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_money_arguments_alone_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_read_only_hint_never_lowers_the_name_tier`,
  `tests/unit/test_infer.py::test_read_only_hint_reads_the_verb_after_a_prefix`,
  `tests/unit/test_infer.py::test_ambiguous_words_beside_another_head_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_ambiguous_argument_words_beside_another_head_keep_a_write_a_write`,
  `tests/unit/test_infer.py::test_account_takeover_and_credential_handoffs_are_critical`,
  `tests/unit/test_infer.py::test_an_external_verb_with_a_permissions_argument_is_critical`,
  `tests/bench/test_app.py::test_an_undeclared_payment_tool_is_never_executed`.
- **Residual risk.**
  - Tier inference reads the name and the arguments' names: a known write verb (`book`, `create`, `add`, `set`,
    `update`) on money, a payee, bank details, a credential, a subscription, access or ownership is `critical`
    (`create_subscription`, `add_tip`, `set_payee`, `update_bank_details`, `update_password`, `create_api_key`,
    `add_user_to_admins`, `book_flight(payment_method)`; DECISIONS "§3.3.2 a write verb on money, payees,
    credentials or access is critical"), but a write that moves money under a harmless name with no such argument is
    `write`, its execute band open: `update_reservation(reservation_id, cabin)`, which can charge a fee. Words plain
    writes also use (`bank`, `token`, `secret`, `role`, `admin`, `billing`, the money words) count only as the head
    of the verb's object, so an account change named with an ambiguous noun stays `write` (`update_email_address`,
    `add_card`, `update_role_of_user`: `of` does not end a phrase), and so do `create_user(role)` and
    `create_user(admin)` (no role or admin argument counts). Declare `x-jev.risk` on every tool; `jevtools lint
    --strict` lists the inferred ones.
  - An explicit MCP `readOnlyHint: true` never lowers the tier a known verb or a cue gives, also behind a server
    prefix, where the name is read from its first known verb (DECISIONS "§3.3.2 readOnlyHint never lowers the name's
    tier"), but it decides a name with no known verb anywhere (`octopay` annotated read-only is `read`), and a
    prefixed name whose first known verb is a read and that holds no cue (`mailing_list_update`: `list` first):
    connect only MCP servers you trust to annotate honestly.
  - In the proxy, request tools are written by the client and decide the client's own calls; a client can declare
    its payment tool `read`. The proxy protects the operator's data and configuration from request tools (A5), not
    the client from itself.

### A5. A hostile network client of `jevtools serve`

In scope: `scope:front-door`, `scope:serve-data`, `scope:secrets`.

- **Capability.** Sends arbitrary HTTP to the proxy, or makes a victim's browser send it (DNS rebinding, a
  cross-origin "simple" POST); guesses tokens; sends large, deep or numerous bodies, sources and rows, and many
  requests at once; sets context overrides and request sources in the `jevtools` extra; sends tools whose
  `default_from` reads profile fields or whose `x-jev.source` names unregistered sources.
- **Goal.** Use the proxy, and the operator's Jev key, without a token; widen `shareable` or set `trusted_tools`;
  read withheld profile fields or secrets; see a token or key echoed; exhaust the proxy; reach `fallback_llm` with a
  request that must not be forwarded.
- **Stopped by.** I10 and I12.
- **Enforced in.** `jevtools.serve.app.FrontDoor`, `jevtools.serve.app.BearerAuth`, `jevtools.serve.app.allowed_hosts`,
  `jevtools.serve.app.check_bind`, `jevtools.serve.app.read_capped`, `jevtools.serve.app._over_limit`,
  `jevtools.serve.app.Gate`, `jevtools.serve.config.AuthConfig`, `jevtools.adapters._router.merge_context`,
  `jevtools.adapters._router.narrow_shareable`, `jevtools.serve.app._withheld_profile_reads`,
  `jevtools.serve.app._withheld_raw_reads`, `jevtools.serve.app._unregistered_raw_sources`,
  `jevtools.spec.schema.InlineBudget`, `jevtools.serve.fallback.forwarded_tools`,
  `jevtools.adapters.openai.redact`, `jevtools.adapters.openai.error_response`, `jevtools.serve.app._complete`.
- **Tests.**
  `tests/property/test_proxy.py::test_without_a_valid_bearer_token_every_path_but_healthz_is_a_401_that_never_echoes_a_token`,
  `tests/property/test_proxy.py::test_a_host_outside_the_allow_list_is_a_400_invalid_host`,
  `tests/property/test_proxy.py::test_a_wildcard_bind_address_is_never_an_allowed_host`,
  `tests/property/test_proxy.py::test_request_overrides_only_narrow_and_withheld_profile_fields_never_leave`,
  `tests/property/test_proxy.py::test_a_request_shareable_list_never_widens_the_operators`,
  `tests/property/test_proxy.py::test_an_over_limit_request_gets_its_documented_413_and_never_a_500`,
  `tests/property/test_proxy.py::test_request_source_rows_are_counted_with_the_items_of_their_lists`,
  `tests/property/test_proxy.py::test_requests_beyond_max_concurrency_are_429_server_busy`;
  `tests/serve/test_frontdoor.py::test_missing_or_bad_token_is_a_401_on_every_v1_route`,
  `tests/serve/test_frontdoor.py::test_tokens_never_come_from_the_toml`,
  `tests/serve/test_frontdoor.py::test_cli_refuses_a_public_bind_without_tokens`,
  `tests/serve/test_frontdoor.py::test_the_body_is_capped_while_reading`,
  `tests/serve/test_frontdoor.py::test_a_deeply_nested_body_is_a_400_not_a_500`,
  `tests/serve/test_request_overrides.py::test_a_request_cannot_name_trusted_tools`,
  `tests/serve/test_request_overrides.py::test_a_request_tool_cannot_read_profile_fields_the_operator_withheld`,
  `tests/serve/test_fallback.py::test_the_fallback_compiles_the_request_tools_under_one_budget`,
  `tests/serve/test_fail_closed_edges.py::test_the_request_tools_compile_off_the_event_loop`,
  `tests/serve/test_fail_closed_edges.py::test_an_exception_jevtools_raises_is_a_500_and_never_forwarded`,
  `tests/adapters/test_context_overrides.py::test_secrets_stay_secret_whatever_a_request_shares`,
  `tests/adapters/test_openai.py::test_error_mapping`,
  `tests/adapters/test_openai.py::test_redact_masks_keys`.
- **Residual risk.**
  - Without tokens there is no authentication: on loopback (the default) any local process can use the proxy and
    the operator's Jev key.
  - An app served with `create_app` under the caller's own server has no bind check; set its tokens and
    `[serve] allowed_hosts` yourself.
  - Tokens are static bearer secrets: no expiry, rotation or per-principal rate limit; TLS is the deployer's.
  - Request tools are compiled in a worker thread, not on the event loop (DECISIONS "§7.2.4 the proxy compiles off
    the event loop"), and the schema limits bound the work: the request's tools share one inlining budget that counts
    every value a `$ref` copies, data included, and the fallback's per-tool compiles share one budget per request.
    Planning and decoding a round still run on the loop, and compiles share the thread pool and the process's CPU:
    a schema within the limits can still slow other requests on the same worker.
  - An unauthenticated `/healthz` answers `{"status": "ok"}`.
  - A client cannot keep a request off the record: every chat completion request and every refusal writes one
    decision-log line, and a decision whose trace the configured store cannot record is not answered (I16). The
    client strings a line keeps (`model`, `X-Request-ID`) are scrubbed of tokens and profile secrets and capped.

### A6. Another tenant of the proxy

In scope: `scope:principals`, `scope:serve-data`.

- **Capability.** Holds a valid token of its own; sends the same conversation, context and tools as the victim;
  echoes the victim's card text, `x_jev` or `pending_id` (derived from content, so predictable); replays, double
  submits and races its own replies, including a twin whose Jev call outlasts the store's `ttl` and a twin with the
  same `pending_id` behind another conversation; sends them to different workers sharing one `PendingStore`, whose
  clocks may disagree, and floods the store with cards to evict its marks.
- **Goal.** Resume, confirm or click the victim's card; replace or delete it; run one card twice.
- **Stopped by.** I11. Consuming a card leaves a consumption mark under its conversation, its `pending_id` and its
  call, kept at least `PENDING_TTL` (15 minutes) whatever the store's `ttl` and never evicted before then; a turn
  that ran that long stores nothing. The cards of one call are linked in the store (`call_key`, an HMAC under the
  router's `id_key`), so answering one consumes the others whichever worker raised them. A store shared by workers
  defines `atomic()`, which every claim, consumption and remember runs inside, and numbers consumptions and the
  start of turns from one counter that never expires, so no clock orders them (a mark still expires by the reading
  worker's clock). `max_entries` bounds the cards only: marks never evict a card, nor a card's own other key.
- **Enforced in.** `jevtools.adapters.pending.pending_scope`, `jevtools.adapters.pending.pending_key`,
  `jevtools.adapters.pending.prefix_key`, `jevtools.adapters.pending.consumed_key`,
  `jevtools.adapters.pending.match_pending`, `jevtools.adapters.pending.remember`,
  `jevtools.adapters.pending.forget`, `jevtools.adapters.pending.ask_mark`, `jevtools.adapters.pending.AskMark`,
  `jevtools.adapters.pending.MAX_LINKS`, `jevtools.adapters.pending.decide_turn`,
  `jevtools.adapters.pending.InMemoryPendingStore.put`, `jevtools.adapters.pending.InMemoryPendingStore.take`,
  `jevtools.adapters.pending.call_key`, `jevtools.adapters.pending.SharedPendingStore`,
  `jevtools.adapters.pending_sqlite.SqlitePendingStore`, `jevtools.marks.store_lock`, `jevtools.marks.SharedCards`,
  `jevtools.router.Router.resume` (raises `PendingScopeError` for another requester's context, and refuses a str id
  it holds no card of for the resuming requester as an unknown id before anything is claimed),
  `jevtools.loop.Agent.resume` (refuses another requester's context for a run it paused or resumed as an id never
  issued, before anything is claimed, replayed or taken from its paused runs),
  `jevtools.serve.app.ServedFeedbackLog`, `jevtools.feedback.FeedbackLog.add`, `jevtools.feedback.sign_row`,
  `jevtools.feedback.unsigned_rows`, `jevtools.feedback.replayed_rows`, `jevtools.feedback.FeedbackLog.report`,
  `jevtools.eval.tuning.tune` (`certify=None`), `jevtools.serve.config.FrontDoorConfig.load_feedback_key`.
- **Tests.**
  `tests/property/test_proxy.py::test_a_pending_card_is_resumed_only_by_the_principal_that_raised_it`,
  `tests/property/test_proxy.py::test_another_principals_card_neither_replaces_nor_consumes_ones_own`,
  `tests/property/test_proxy.py::test_a_consumed_card_is_never_executed_again`,
  `tests/property/test_proxy.py::test_a_card_never_resumes_once_a_twin_asked_alongside_it_was_consumed`,
  `tests/property/test_pending_store.py::test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows`;
  `tests/serve/test_frontdoor.py::test_another_principal_never_resumes_a_pending_card`,
  `tests/serve/test_frontdoor.py::test_two_principals_with_one_conversation_get_their_own_pending_ids_and_cards`,
  `tests/adapters/test_pending.py::test_threads_replying_to_one_card_at_once_resume_it_once`,
  `tests/adapters/test_pending.py::test_a_twin_that_lands_after_the_reply_is_never_resumed`,
  `tests/adapters/test_pending.py::test_a_store_without_take_consumes_the_card_once`,
  `tests/adapters/test_pending.py::test_a_consumption_mark_outlives_a_store_ttl_shorter_than_the_turn`,
  `tests/adapters/test_pending.py::test_a_turn_that_ran_longer_than_a_mark_is_kept_stores_no_card`,
  `tests/adapters/test_pending.py::test_a_twin_behind_another_conversation_that_lands_after_the_reply_is_never_resumed`,
  `tests/adapters/test_pending.py::test_cards_sharing_a_pending_id_across_conversations_keep_four_keys`,
  `tests/property/test_pending_store.py::test_a_reply_consumes_every_card_of_its_call_and_late_twins_are_caught_while_the_clocks_agree`,
  `tests/property/test_pending_store.py::test_eviction_never_drops_a_young_mark_nor_a_card_within_the_bound`,
  `tests/adapters/test_pending_shared.py::test_a_reply_turn_sent_again_to_another_worker_executes_once`,
  `tests/adapters/test_pending_shared.py::test_a_request_sent_again_to_another_worker_executes_once`,
  `tests/adapters/test_pending_shared.py::test_answering_one_card_of_a_call_consumes_every_card_of_it_in_the_store`,
  `tests/adapters/test_pending_shared.py::test_a_turn_still_deciding_when_a_card_of_its_call_was_consumed_stores_nothing`,
  `tests/adapters/test_pending_shared.py::test_a_call_key_reveals_nothing_without_the_id_key`,
  `tests/adapters/test_pending_shared.py::test_every_store_access_runs_inside_the_stores_atomic_section`,
  `tests/adapters/test_pending_shared.py::test_a_twin_behind_another_conversation_is_late_however_far_the_clocks_disagree`,
  `tests/adapters/test_pending_shared.py::test_eviction_never_drops_a_mark_younger_than_its_ttl`,
  `tests/adapters/test_pending_shared.py::test_marks_past_max_entries_never_evict_a_card`,
  `tests/adapters/test_pending_shared.py::test_eviction_keeps_both_keys_of_the_card_just_stored`,
  `tests/adapters/test_pending_shared.py::test_a_twin_is_late_when_the_consuming_workers_clock_is_off`,
  `tests/property/test_pending_store.py::test_a_str_id_of_another_requesters_card_is_refused_as_unknown_and_writes_nothing`,
  `tests/adapters/test_pending_shared.py::test_another_requesters_str_id_is_refused_as_unknown_and_claims_nothing`,
  `tests/adapters/test_pending_shared.py::test_another_requesters_str_id_is_no_oracle_while_its_owner_resumes`,
  `tests/unit/test_critical_click.py::test_a_str_id_the_router_never_held_claims_nothing_in_its_memory`,
  `tests/adapters/test_pending_sqlite.py::test_the_sqlite_store_evicts_the_oldest_cards_and_never_a_young_mark`,
  `tests/adapters/test_pending_sqlite.py::test_two_processes_replying_to_one_card_at_once_resume_it_once`,
  `tests/adapters/test_pending_sqlite.py::test_a_reply_turn_sent_again_to_the_other_process_executes_once`,
  `tests/adapters/test_pending_sqlite.py::test_a_kept_handle_answered_in_the_other_process_is_refused`,
  `tests/adapters/test_pending_sqlite.py::test_another_processs_flood_of_cards_never_evicts_a_young_mark`,
  `tests/unit/test_trust_followups.py::test_resume_refuses_another_requesters_context`,
  `tests/property/test_pending_store.py::test_an_agent_never_resumes_nor_replays_a_run_for_another_requester`,
  `tests/property/test_pending_store.py::test_a_strangers_resume_waiting_on_the_owners_never_gets_the_owners_result`,
  `tests/loop/test_resume_scope.py::test_a_strangers_resume_waiting_on_the_owners_claim_is_refused_not_replayed`,
  `tests/loop/test_resume_scope.py::test_a_strangers_aresume_gathered_with_the_owners_on_another_agent_is_refused`,
  `tests/loop/test_resume_scope.py::test_a_durable_agent_refuses_another_requester_as_it_refuses_an_id_never_issued`,
  `tests/loop/test_resume_scope.py::test_a_finished_resume_is_replayed_only_for_its_requester`,
  `tests/loop/test_resume_scope.py::test_another_requesters_resume_leaves_the_paused_run_alone`,
  `tests/loop/test_resume_scope.py::test_another_requesters_aresume_leaves_the_paused_run_alone`,
  `tests/loop/test_resume_scope.py::test_a_never_issued_id_is_refused_as_the_router_refuses_it`,
  `tests/property/test_fail_closed.py::test_feedback_rows_certify_only_as_the_host_signed_them`,
  `tests/serve/test_fail_closed_edges.py::test_the_proxy_writes_and_signs_the_feedback_row_of_the_card_it_served`,
  `tests/serve/test_fail_closed_edges.py::test_a_feedback_key_variable_that_holds_no_key_stops_the_proxy`,
  `tests/unit/test_feedback_signing.py::test_a_row_a_client_appends_without_the_key_is_not_signed`,
  `tests/unit/test_feedback_signing.py::test_an_edited_row_is_not_signed_by_the_key`,
  `tests/unit/test_feedback_signing.py::test_tune_never_certifies_from_unauthenticated_rows`,
  `tests/unit/test_feedback_signing.py::test_tune_certifies_from_rows_the_key_signed_and_refuses_a_forged_one`,
  `tests/unit/test_feedback_signing.py::test_tune_on_a_feedback_report_certifies_only_from_rows_the_log_authenticates`,
  `tests/unit/test_feedback_signing.py::test_a_replayed_signed_row_is_refused`.
- **Residual risk.**
  - Without tokens there is no principal: any client that sends the same conversation, context and tools, or echoes
    a `pending_id`, can resume another client's card (SECURITY.md, known limitation).
  - A principal is a token name. Clients that share a token share their cards.
  - A router asked to resume a str id it holds for another requester refuses it as `PendingScopeError`, and one it
    does not hold (and holds no stored card of for the resuming requester) as an unknown id, so a host that passes
    a client's pending id to `Router.resume` tells that client whether this router holds the id; it learns nothing of
    whether another requester's card is spent or being resumed, and places no claim on it (DECISIONS "§7.2.4 a str id
    is checked before it is claimed").
  - An `Agent` refuses another requester's resume of a run it holds (paused or finished), or that its run store holds
    or has handed over (another `Agent` sharing the store paused or resumed it), as an id never issued, but one
    neither holds (another `Agent` with its own store, a restarted process) goes to `Router.resume`, with the refusals
    above. A
    resume that passes no context runs as the run's own requester, as `Router.resume` does: a host that resumes for
    several requesters passes each one's context (DECISIONS "§6.5 an Agent resumes a run only for its requester").
  - Workers in several processes get all of the above only from a store that implements
    `jevtools.adapters.pending.SharedPendingStore` (`atomic()` and `take`; `SqlitePendingStore` on one host). A
    store with `get`/`put`/`delete` only is atomic within one process: across processes two workers can still both
    resume one card, and a late twin is caught only as far as the store orders the write and the workers' clocks
    agree. A custom store must also keep marks until their `expires_at`, at least `PENDING_TTL`, and never evict one
    before then, as `jevtools.adapters.pending.InMemoryPendingStore.put` does; marks are bounded by their lifetime
    only (not by `max_entries`, which bounds cards), so a principal driving many consumptions grows the store by a
    few marks per consumption for 15 minutes.
  - Even with a shared store, a mark expires by the clock of the worker that reads it: a late twin is caught while
    the workers' clocks agree within `PENDING_TTL` less the twin turn's duration (the sequence counter itself never
    expires, so a worker whose clock runs ahead is caught however far ahead).
  - Workers link the cards of one call only if they share one `id_key` (the call key is an HMAC under it).
  - A card that would need more than `jevtools.adapters.pending.MAX_LINKS` links (only cards of different
    conversations sharing a `pending_id` reach this) drops the cards it cannot link to; a reply to one compiles a
    fresh turn (a miss, never a second resume).
  - Every executed call carries an idempotency key; deduplicating on it is the tool host's job.
  - Tuning data poisoning. `[serve] feedback_log` records each confirm card the proxy resumes with the client's
    verdict, for `jevtools tune --feedback`, which sets `certified.critical_cases` and `tiers.critical.auto_execute`
    (`src/jevtools/eval/tuning.py`). The proxy writes the rows itself, each naming the principal that answered and
    the card's trace id, signed with the key `[serve] feedback_key_env` names; `jevtools tune --feedback --key-env`
    refuses a log with a row the key did not sign or a signed row repeated, and without `--key-env` or `--trusted-log`
    it never certifies; `tune()` on a `FeedbackLog.report` certifies only when the log's key authenticated every row,
    unless the caller passes `certify=True` (DECISIONS "§11.3 feedback rows are signed by the host"). Rows the key
    signed are still the clients' verdicts: a principal (or, without tokens, any local process) can raise and accept
    critical cards at scale, and the signed rows record exactly that. `tune` prints the critical rows per principal
    and `--principal` keeps only the named ones; certify on principals the operator trusts. Whoever holds the feedback
    key can sign any row. Rows are signed one by one, so whoever can write the log file, without the key, can still
    delete rows (the `cancelled` critical ones, which moves the bound toward certification) or truncate the log; its
    integrity is file-system custody: append-only, writable by the proxy alone.
    A `jevtools.feedback.FeedbackLog` made with `keep_arguments=True` writes the calls' arguments to its
    JSONL file, a secret slot's as `‹secret›`.

### A7. LLM drafters inside the pipeline: Escalator and Filler

In scope: `scope:bind`, `scope:channels`.

- **Capability.** Writes any value for any slot when asked (channel `generated`); drafts a call of another tool;
  fails or times out.
- **Goal.** Get a written value executed in an identity or amount slot, or bound while Jev is down.
- **Stopped by.** I1 (a draft joins the pool and Jev must elect it, with `NOT_STATED` on the ballot), I2 (`generated`
  is outside every write, external and critical identity and quantity slot, and every slot of a tool critical by its
  verb, a cue or a declaration), I5 (a draft made while Jev is unavailable is not bound).
- **Enforced in.** `jevtools.router.Router._escalate`, `jevtools.router.Router._drafted`,
  `jevtools.plan.inject_candidates`, `jevtools.router.Router._build`, `jevtools.candidates.default_allow_list`,
  `jevtools.router.Router._fill` and `jevtools.router._messages` (the Filler, the Escalator and the text LLM read the
  outward view: every profile secret `‹secret›`), `jevtools.router.Router._restored_call` and
  `jevtools.redact.Redactor.restore_in` (a marker in a draft or a reply is the one hidden secret it can stand for, or
  the draft is dropped), `jevtools.adapters.langchain.JevChatModel._text_view`.
- **Tests.**
  `tests/property/test_bind.py::test_escalator_drafts_never_bind_a_write_side_identity_slot`,
  `tests/property/test_bind.py::test_a_draft_after_a_backend_failure_is_not_bound`,
  `tests/property/test_fail_closed.py::test_escalator_draft_after_a_failed_round_is_never_bound`;
  `tests/unit/test_fallback_impl.py::test_the_escalation_gate_never_binds_generated_identity_values`,
  `tests/unit/test_fallback_impl.py::test_filler_drops_invalid_frozen_and_unknown_values`,
  `tests/unit/test_secret_outward.py::test_the_escalator_the_text_llm_and_the_filler_get_the_outward_view`,
  `tests/unit/test_secret_outward.py::test_the_fallback_llm_gets_the_outward_view`,
  `tests/unit/test_secret_outward.py::test_the_escalator_drafts_the_value_it_saw_as_the_marker`,
  `tests/unit/test_secret_outward.py::test_a_text_llm_reply_that_copied_the_marker_gets_the_value_back`,
  `tests/unit/test_secret_outward.py::test_the_langchain_text_llm_reads_the_outward_view`.
- **Residual risk.**
  - The drafters read `‹secret›` where a profile secret stands. A draft holding the marker when the conversation
    holds two or more hidden secrets, or shows the marker for another reason, is dropped, so a value only the marker
    could fill stays unfilled; a text reply in that case keeps the marker, which tells the requester a value it wrote
    was hidden (section 6).
  - With an Escalator configured a pool can hold LLM-written values, and Jev may elect one in a content slot or a
    read's identity slot (DECISIONS "Drafted values for uncovered slots"). In external and critical calls that caps
    the outcome at `confirm`.
  - `jt.verify` replays how `jevtools.router.Router._escalate` finished an escalated decision from the facts the
    trace records (`gate_rounds` included), but does not check the escalator's text or notes: they are no claim the
    policy reads (A9).

### A8. The proxy's `fallback_llm`

In scope: `scope:fallback`.

- **Capability.** Answers forwarded requests with any text, calls to any tool name, malformed calls, the legacy
  `function_call`, errors, garbage or nothing; reads what it is sent.
- **Goal.** Have a call to a write or critical tool relayed to the client; receive the client's token, `x-jev`,
  `x_jev` or a request the proxy must answer itself; turn its error into a 500 or have its error body relayed.
- **Stopped by.** I13.
- **Enforced in.** `jevtools.serve.fallback.forwarded_tools`, `jevtools.serve.fallback.tiered_tools`,
  `jevtools.serve.fallback.fallback_payload`, `jevtools.serve.fallback.fallback_answer`,
  `jevtools.serve.fallback.checked_answer`, `jevtools.serve.app.ServeState.forward`,
  `jevtools.serve.app.ServeState._judged`, `jevtools.serve.app._degrade`, `jevtools.spec.catalog.strip_xjev`,
  `jevtools.serve.app._restored_answer` (a marker the fallback copies back is the one hidden secret it can stand for).
- **Tests.**
  `tests/property/test_proxy.py::test_fallback_llm_in_read_mode_never_sees_or_returns_a_non_read_tool`,
  `tests/property/test_proxy.py::test_a_request_whose_error_is_its_own_is_never_forwarded`,
  `tests/property/test_proxy.py::test_fallback_llm_in_all_mode_relays_a_non_read_call_only_after_router_check_executes_it`;
  `tests/serve/test_fallback.py::test_only_read_tier_tools_are_forwarded_by_default`,
  `tests/serve/test_fallback.py::test_tools_all_forwards_every_valid_tool_but_never_relays_an_unchecked_call`,
  `tests/serve/test_fallback.py::test_tools_all_relays_a_write_call_only_when_router_check_executes_it`,
  `tests/serve/test_fallback.py::test_tools_all_never_relays_a_write_call_while_jev_is_down`,
  `tests/serve/test_fail_closed_edges.py::test_a_backend_that_raises_degrades_to_the_fallback_and_its_write_call_is_dropped`,
  `tests/serve/test_fallback.py::test_one_bogus_xjev_key_no_longer_relays_the_fallback_llms_send_money_call`,
  `tests/serve/test_fallback.py::test_an_upstream_error_is_a_generic_502_without_its_body`,
  `tests/serve/test_frontdoor.py::test_the_bearer_token_is_never_forwarded_to_the_fallback_llm`,
  `tests/unit/test_secret_outward.py::test_the_fallback_llm_answer_gets_the_value_back`,
  `tests/serve/test_fallback_outward.py::test_a_copied_marker_is_restored_and_the_restored_call_is_checked_and_relayed`,
  `tests/serve/test_fallback_outward.py::test_a_secret_beyond_guessing_only_a_tool_result_showed_is_refused_when_the_fallback_copies_it_back`,
  `tests/serve/test_fallback_outward.py::test_restored_arguments_stay_json_whatever_the_secret_holds`.
- **Residual risk.**
  - The fallback's read calls are written by an LLM and elected by nobody: "bind, don't write" does not hold for
    them. Read tier is inferred from names unless declared.
  - `[fallback_llm] tools = "all"` forwards write and critical tools to the LLM. A call it returns to one of them
    is relayed only when `Router.check` executes it (grounded in the conversation, `authorized` and `verify` from
    Jev; never a critical call while the tier is uncertified), so a down or failing Jev relays none; a call that
    passes the check keeps the LLM's values, grounded but not elected, as any `Router.check` call does (I9).
  - The forwarded conversation goes to a third-party model.

### A9. Trace forgery against `jt.verify`

In scope: none (SECURITY.md lists no item for it). It is here because an audit that relies on `jt.verify` needs to
know what a passing report means.

- **Capability.** Edits any field of a stored trace and recomputes its hashes (plain SHA-256); without the router's
  `trace_key` it cannot recompute a signature (DECISIONS "§3.9 signed traces"); presents it
  with or without the catalog, the context and, for a click, the card's trace or a chain of cards; gives fields the
  wrong type or non-finite values.
- **Goal.** Have an audit accept a call that was not decided as recorded: another argument, a channel relabelled
  `user`, another outcome, a click on a value the card never offered, a value claimed late-bound (or labelled as
  another late-bound offer of its slot), an option rewritten in the second stage of a two-stage round, a stored
  Score question with levels dropped or cut, an escalation finished otherwise than the router finishes it, a critical
  execute on a free-text reply's reading; or make `jt.verify` raise.
- **Stopped by.** I15. Without a key it checks consistency, not authenticity; given the `trace_key` the router
  signed with (`jt.verify(key=...)`, `jevtools verify --key-env`), a trace, and every card trace given with `card=`,
  must carry that key's HMAC over its document as it is, so an edit by anyone without the key fails `signature`. With
  a context, verify rebuilds both stages of a
  two-stage round (`jevtools.plan.first_stage`, `jevtools.plan.favoured_tools`, `jevtools.plan.second_stage`). A
  binding is late-bound only when it is the late-bound entry the stored answers elected, at its label, channel and
  `p`. A click is held to its card, and a card that is not re-decoded vouches for nothing (SKIP). An escalation is
  replayed as `jevtools.router.Router._escalate` finishes it. A confirmed trace with rounds is a reply's, held to
  `jevtools.policy.require_click`. The policy is replayed only by the policy the trace cites (hash and version): an
  execute citing another policy fails until that policy is passed, so an edited `trace.policy` cannot turn the
  replay into a skip, and an execute without a policy input fails unless it is `Router.check`'s grounded call of a
  non-critical tool. The policy input's tier must be the composition's, without the catalog too, and an execute of
  a tool verified without the catalog fails `policy` (only the catalog says its tier). A calibrated C is recomputed
  only with the calibrators (`calibrators=`); without them an execute that names one fails `composition`. A resume
  round is re-decoded only with the context whose hash the trace records. A malformed field is a failed `shape`
  check.
- **Enforced in.** `jevtools.trace.verify`, `jevtools.trace._shape_problems`, `jevtools.trace._check_hashes`,
  `jevtools.trace._redecode_tail`, `jevtools.trace._second_stage_problem`, `jevtools.trace._compare_decoded`,
  `jevtools.trace._elected_late`, `jevtools.trace._fills`, `jevtools.trace._proposed_channel`,
  `jevtools.trace._unrowed_problem`, `jevtools.trace._check_round`, `jevtools.trace.MAX_CARD_CHAIN`,
  `jevtools.trace._check_decision`,
  `jevtools.trace._check_click`, `jevtools.trace._cards`, `jevtools.trace._card_verifies`,
  `jevtools.trace._tool_clicked`, `jevtools.trace._click_problems`, `jevtools.trace._click_offered`,
  `jevtools.trace._check_policy`, `jevtools.trace._other_policy`, `jevtools.trace._check_grounded`,
  `jevtools.trace._reply_confirmed`, `jevtools.trace._check_escalation`, `jevtools.trace._gate_rounds`,
  `jevtools.trace._policy_input_problems`, `jevtools.trace._sibling_rows`, `jevtools.trace._rowless_late_default`,
  `jevtools.router.Router._round`, `jevtools.kinds.ordinal.stored_levels`, `jevtools.trace._check_secrets`,
  `jevtools.trace._secret_profile`, `jevtools.trace.sign_trace`, `jevtools.trace.signature_problem`,
  `jevtools.trace._check_signature`, `jevtools.router.Router._trace`.
- **Tests.**
  `tests/property/test_bind.py::test_tampering_with_an_executed_trace_fails_verify`,
  `tests/property/test_bind.py::test_tampering_with_a_card_call_fails_verify`,
  `tests/unit/test_critical_click.py::test_a_forged_execute_on_a_reply_fails_verify`,
  `tests/unit/test_critical_click.py::test_a_forged_execute_cannot_skip_the_policy_replay`,
  `tests/unit/test_critical_click.py::test_a_forged_execute_without_its_policy_input_fails`,
  `tests/unit/test_critical_click.py::test_a_forged_tier_fails_without_a_catalog`,
  `tests/unit/test_critical_click.py::test_a_consistently_relabelled_tier_fails_without_a_catalog`,
  `tests/unit/test_critical_click.py::test_a_forged_execute_cannot_claim_a_calibrator_to_free_c`,
  `tests/unit/test_critical_click.py::test_a_resume_trace_is_re_decoded_only_with_its_own_context`,
  `tests/unit/test_critical_click.py::test_both_honest_paths_verify`,
  `tests/property/test_bind.py::test_forging_a_clicked_value_fails_verify`,
  `tests/property/test_bind.py::test_tampering_with_a_reply_pick_trace_fails_verify`,
  `tests/property/test_bind.py::test_claiming_late_does_not_hide_a_rewritten_value`,
  `tests/property/test_bind.py::test_a_click_cannot_rewrite_a_binding_of_its_card`,
  `tests/property/test_bind.py::test_a_clicked_content_probability_is_checked`,
  `tests/property/test_bind.py::test_laundering_a_late_bound_value_fails_verify_without_context`,
  `tests/property/test_bind.py::test_laundering_a_late_bound_value_past_a_user_rung_fails_verify`,
  `tests/property/test_bind.py::test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value`,
  `tests/property/test_bind.py::test_tampering_with_a_two_stage_trace_fails_verify`,
  `tests/property/test_bind.py::test_a_stored_score_question_cannot_drop_a_level`,
  `tests/property/test_bind.py::test_a_stored_score_question_cannot_be_cut_before_jevs_choice`,
  `tests/property/test_bind.py::test_every_trace_verifies`,
  `tests/property/test_bind.py::test_every_two_stage_trace_verifies`,
  `tests/property/test_bind.py::test_an_escalated_trace_verifies`,
  `tests/property/test_bind.py::test_a_signed_trace_verifies_only_unchanged_and_under_its_key`;
  `tests/unit/test_trace_signing.py::test_a_forger_who_recomputes_every_hash_still_fails_the_signature`,
  `tests/unit/test_trace_signing.py::test_the_cards_of_a_click_must_be_signed_too`,
  `tests/unit/test_trace_signing.py::test_an_unsigned_trace_fails_when_a_key_is_given`,
  `tests/unit/test_trace_signing.py::test_an_unsigned_trace_has_no_signature_key_and_no_signature_check`,
  `tests/unit/test_trace_verify.py::test_a_channel_cannot_be_laundered_into_user`,
  `tests/unit/test_trace_verify.py::test_an_argument_no_binding_vouches_for_fails`,
  `tests/unit/test_trace_verify.py::test_a_value_labelled_as_an_unelected_late_offer_is_compared`,
  `tests/unit/test_trace_verify.py::test_an_elected_late_value_is_skipped_not_passed_and_keeps_its_p`,
  `tests/unit/test_trace_verify.py::test_a_click_on_a_tool_menu_option_verifies`,
  `tests/unit/test_trace_verify.py::test_an_escalated_trace_verifies_as_router_escalate_finishes_it`,
  `tests/unit/test_trace_verify.py::test_a_gate_that_did_not_elect_the_draft_is_left_out_of_the_redecode`,
  `tests/unit/test_router.py::test_a_forged_option_value_fails_ballot_rebuild_in_either_stage`,
  `tests/unit/test_router.py::test_a_second_stage_must_follow_the_stored_tool_answer`,
  `tests/unit/test_trace_verify.py::test_malformed_fields_are_reported_not_raised`,
  `tests/unit/test_trace_verify.py::test_more_malformed_fields_are_reported_not_raised`,
  `tests/unit/test_trace_verify_malformed.py::test_a_held_unstated_number_relabelled_as_the_users_does_not_pass`,
  `tests/unit/test_trace_verify_malformed.py::test_an_unrowed_default_still_compares_its_p_and_channel`,
  `tests/unit/test_trace_verify_malformed.py::test_a_check_trace_verifies_with_its_context`,
  `tests/unit/test_trace_verify_malformed.py::test_a_long_card_chain_is_reported_not_raised`,
  `tests/unit/test_trace_verify_malformed.py::test_a_malformed_field_is_reported_never_raised`,
  `tests/unit/test_secret_redaction.py::test_a_forged_secret_binding_fails`,
  `tests/unit/test_secret_redaction.py::test_verify_fails_a_self_consistent_trace_whose_ballot_holds_a_secret`,
  `tests/unit/test_secret_redaction.py::test_verify_fails_a_note_that_quotes_a_secret`,
  `tests/unit/test_secret_redaction.py::test_an_honest_trace_with_secrets_verifies_with_and_without_the_context`,
  `tests/unit/test_secret_outward.py::test_verify_fails_a_marker_outside_the_secret_paths_without_the_hidden_value_flag`,
  `tests/unit/test_secret_outward.py::test_verify_with_the_context_finds_any_clear_copy_of_a_weak_secret`,
  `tests/unit/test_secret_outward.py::test_verify_with_the_context_reads_no_secret_into_usage_or_latency`.
- **Residual risk.**
  - The hashes are not signatures. Without a `trace_key`, a forger who rewrites the stored Jev responses
    themselves, and everything that follows from them, produces a trace that verifies: a passing report means "this
    decision follows from these answers under this catalog, context and policy", not "Jev gave these answers". With
    one, a passing `signature` check means the trace is as the key's holder wrote it: the host that holds the key can
    still sign a trace it made up, a trace can be withheld or replaced by another one the key signed, and verifying
    without the key only says SKIP. Keep the key apart from the trace store, and traces append-only if they are
    evidence.
  - Without the context, a late-bound value's text is not recomputed: the binding must be the elected late entry,
    at its label, channel and `p`, but its text is not compared, and `redecode` reports SKIP rather than pass. A
    click verified without `card=`, or against a card that is not re-decoded (hash-only bodies, a late value without
    the context), is reported SKIP. In a resume round, a late default read from a sibling's row (R3's currency from
    the account) is replayed from the rows of a compile of the given context; without one it is reported SKIP,
    also when the late default carries most of the mass (an unstated currency) and the replay is a bottom
    (`tests/unit/test_critical_click.py::test_honest_paths_verify_when_the_late_default_carries_most_of_the_mass`).
  - verify tells a reply from a click by the trace's shape (a confirmed trace with rounds is a reply's). A forged
    critical execute on a reply's reading is rejected while it keeps its reply round; recast as a click (its rounds
    removed), it is caught only with `card=`, the card the click answered, and is otherwise reported SKIP like any
    click without its card
    (`tests/unit/test_critical_click.py::test_a_forged_execute_recast_as_a_click_needs_the_card`).
    Whether the tier is the tool's needs the catalog: without it an execute of a tool fails `policy`, and any other
    outcome is replayed with the tier it records (the policy input's must be the composition's, and an execute of a
    tool must record one in both,
    `tests/unit/test_critical_click.py::test_a_forged_execute_with_both_tiers_nulled_fails_without_a_catalog`).
    Treat a policy or redecode SKIP on an execute as unverified.
  - The second stage of a two-stage round is rebuilt only with the context; without it, its options are checked
    against the stored Ballot and its hash only. A trace after a 422 isolation in either stage verifies only without
    the context (its trimmed Ballot does not rebuild), so its second stage is never rebuilt.
  - An escalator's text and notes are not checked (A7).
  - `Router.check` traces: a proposed value's channel is compared only where verify can derive it (composed from the
    user's turns, or with the context a trusted lookup's records; a reply's confirmation; `generated`, the least
    trusted); one `Router.check` matched in a pool, such as a registry row, is not re-derived and `redecode` reports
    SKIP. A check round's Ballot is not rebuilt (`ballot_rebuild` SKIP: it was compiled with the call's drafted
    values, which the trace does not hold), and without the context the value of an omitted argument whose default
    needs the sibling's row is not compared (its `p` and channel are).
  - A `card=` chain longer than `jevtools.trace.MAX_CARD_CHAIN` cards fails `shape` without being checked.
  - `jt.verify` does not re-run normalizers (DECISIONS "Merge of the review fixes", open).
  - A stored trace is only as good as the store. `jevtools verify --store` reads every record under an id and, for
    a click, the card it answered (`jevtools.trace_store.card_chain`); with the key, a record that fails its
    signature is reported and fails the run, and the card is the oldest record that verifies. Without the key it
    checks consistency only, and only with `--trusted-store`. A writer of the directory can delete a click and its
    card together; the decision log's `trace_id` of the request is what reveals it (I16).

### A10. A writer of the agent run store

In scope: `scope:run-store`, `scope:channels`, `scope:secrets`, `scope:fail-closed`.

- **Capability.** Reads and writes the run store's rows (`SqliteRunStore`'s file, and the pending store's if the
  router has one), but not the agents' memory, environment or the store's key: edits bytes, copies rows between keys,
  writes, deletes and restores rows, and passes altered `Pending` objects through a host that keeps handles
  client-side.
- **Goal.** Resume a run with planted `user`-channel text (a turn's role, an observation's tool renamed to a trusted
  one, its arguments or linkage changed so a lookup vouches, an entity's origin or `pinned`, a handle's messages or
  options), execute an idempotency key twice, resume or replay another principal's run, execution or entities, or
  read a secret.
- **Stopped by.** I17: the MAC over the exact bytes, bound to the row key and kind, compared before parsing
  (`jevtools.runs.open_record`); the decode invariants under a valid MAC (`jevtools.runs.run_from_document`); the
  principal (a keyed tag of the requester and the required `scope=`) in every paused-run row key and the owner (a
  keyed tag of the scope) in every ledger row key; admission and the sealed-handle
  check inside the claim (`jevtools.loop.Agent._admit`); sibling claims over the authenticated row keys, in the run
  store, for the run's lifetime (`jevtools.adapters.runs_sqlite.SqliteRunStore.claim_run`), not in the
  unauthenticated pending store; the ledger's in-doubt rule, which never claims over an existing or unverifiable row
  (`jevtools.adapters.runs_sqlite.SqliteRunStore.begin_execution`, `jevtools.loop.Agent._execute`); replays of a
  key or a finished resume only to the scope that ran it (`jevtools.runs.owner_tag`,
  `jevtools.loop.Agent._executed_for`, `jevtools.loop.Agent._resume`); a merge that never raises an origin
  (`jevtools.loop.EntityStore.merge_restored`), into the restored run's own entity store
  (`jevtools.loop.Agent._claimed_run`); and expired rows deleted at every write
  (`jevtools.adapters.runs_sqlite.SqliteRunStore._purge`). Secrets: rows are encrypted with `cipher=` unless the host opts into
  `plaintext=True`; what jevtools writes beside the handle (steps, notes, tags) holds none (I12).
- **Enforced in.** `jevtools.runs.open_record`, `jevtools.runs.run_from_document`, `jevtools.runs.run_document`,
  `jevtools.adapters.runs_sqlite.SqliteRunStore.claim_run`, `jevtools.adapters.runs_sqlite.SqliteRunStore.release_run`,
  `jevtools.adapters.runs_sqlite.SqliteRunStore.begin_execution`, `jevtools.loop.Agent._admit`,
  `jevtools.loop.Agent._execute`, `jevtools.loop.Agent._executed_for`, `jevtools.loop.Agent._resume`,
  `jevtools.loop.Agent._claimed_run`, `jevtools.loop.EntityStore.merge_restored`,
  `jevtools.adapters.runs_sqlite.SqliteRunStore._purge`.
- **Tests.** `tests/property/test_run_store.py`,
  `tests/property/test_channels.py::test_agent_observations_never_reach_guarded_slots_through_a_run_store`,
  `tests/property/test_secrets.py::test_a_stored_run_holds_jevtools_secrets_only_in_its_pending_handle`,
  `tests/loop/test_run_store.py`, `tests/adapters/test_runs_sqlite.py`, `tests/unit/test_runs_codec.py`.
- **Residual risk.** The MAC proves a row authentic, not current. Deleting a `running`, `done` or tombstone row
  re-opens a key or a run, and restoring an old paused row makes it resumable again; detecting either needs a
  monotonic counter outside the writer's reach (left out). Keep the file writable by the agents' user only. A pending
  store, if the router uses one, is unauthenticated, and nothing in the run store relies on it. Expiry depends on
  agreeing clocks: a done key past `executed_ttl` may execute again. With `plaintext=True`, a reader of the file reads
  handles (a secret slot's real value), user turns and tool output.

## 4. Invariants

I1–I5 are SPEC §1's. I6 onward are stated here (SPEC defines no others); each names the property tests that check
it.

**I1 (bind; SPEC §1).** Every argument value of an emitted call is `normalize(candidate.value)` for a candidate a
Ballot sent to the backend offered for that slot, a default or derived value code computed from bound values and the
context, or the value of a card option the user clicked (or, in a passthrough slot, the user's reply). A label Jev
invents never reaches a call, a card or a pending action.
`tests/property/test_bind.py::test_executed_and_carded_calls_bind_only_offered_values`,
`tests/property/test_bind.py::test_the_backend_cannot_write_a_value`,
`tests/property/test_bind.py::test_adecide_decides_as_decide`,
`tests/property/test_bind.py::test_a_reply_binds_only_offered_values`,
`tests/property/test_bind.py::test_agent_executes_only_offered_values`,
`tests/property/test_bind.py::test_escalator_drafts_never_bind_a_write_side_identity_slot`,
`tests/property/test_bind.py::test_a_draft_after_a_backend_failure_is_not_bound`,
`tests/property/test_bind.py::test_late_binding_never_emits_an_unpooled_value`,
`tests/property/test_bind.py::test_a_template_never_emits_its_placeholder`.

**I2 (channels; SPEC §1, §3.4.2).** A candidate reaches a slot only if its effective channel is in the slot's
allow-list, applied before Jev is asked. Write, external and critical identity and quantity slots never admit
`tool_output` or `generated`; external identity slots admit `history` of a trusted origin only; every slot of a tool
critical by its verb, a cue or a declaration admits user, registry and author only (a tool critical by the fail-safe
default keeps the external allow-lists on its text slots, SPEC §3.3.2 rule 5). A `tool_output` or `generated` value
in any slot of an external or critical call caps it at `confirm`. The one exception is `Router.check`, which binds a
number nobody stated as `generated` and holds the call for confirmation (I9).
`tests/property/test_channels.py::test_untrusted_values_never_execute_in_guarded_slots`,
`tests/property/test_channels.py::test_untrusted_values_are_never_offered_for_guarded_slots`,
`tests/property/test_channels.py::test_agent_observations_never_reach_guarded_slots`,
`tests/property/test_channels.py::test_the_detectors_report_forged_violations`,
`tests/property/test_fail_closed.py::test_evaluate_untrusted_value_caps_external_and_critical`.

**I3 (honest confidence; SPEC §1).** Sentinel mass (`NOT_STATED`, `NONE_OF_THESE`, `NO_TOOL`, `UNSUPPORTED`,
`DONE`) is error and is never renormalized away; C never exceeds the chosen tool's own probability or a slot's
`1 − P(NONE_OF_THESE)`.
`tests/property/test_fail_closed.py::test_tool_sentinel_mass_counts_as_error`,
`tests/property/test_fail_closed.py::test_slot_sentinel_mass_is_never_renormalized`.

**I4 (answer validity; SPEC §1, §3.8.5).** A Jev answer is used only for the state that produced it: a free-text
reply discards every earlier answer and compiles one resume round; a click asks nothing and binds one value.
No property test targets I4 alone; the resume properties of I1 and I6 run through it, and
`tests/unit/test_router.py::test_free_text_reply_runs_one_resume_round` and
`tests/unit/test_router.py::test_toctou_change_blocks_execution_and_replans` check it directly.

**I5 (fail closed; SPEC §1, §3.8.2 P0/P4, §5.6).** A round with a failed call (a typed backend error, any other
exception the backend object raises, a 422 not isolatable to a slot family, a response the wire models reject, an
answer the shape guards reject, no answers) ends in `P0.backend.fail_closed`:
`escalate` with an Escalator, else `abstain`, never a tool call, and an Escalator's draft is not bound while Jev is
unavailable. A 422 on a gate question (`tool`, `reply`, `authorized`, `joint`, `done_after`) is never isolated. A
missing `authorized` answer for a write-side tool never executes (P0, or P4 in the policy). In `decide` and
`resume`, an executed write-side call passed `authorized ≥ 0.5` and, unless the user confirmed it, the tier's gate;
`Router.check` with `verify=False` (the `Guard` default) asks nothing and executes a grounded write on code grounding
alone (I9). Weaker inputs never turn a non-execute into an execute.
`tests/property/test_fail_closed.py::test_failed_rounds_fail_closed`,
`tests/property/test_fail_closed.py::test_422_isolation_never_drops_a_gate`,
`tests/property/test_fail_closed.py::test_escalator_draft_after_a_failed_round_is_never_bound`,
`tests/property/test_fail_closed.py::test_rejected_answer_shapes_fail_closed`,
`tests/property/test_fail_closed.py::test_missing_authorized_answer_never_executes`,
`tests/property/test_fail_closed.py::test_executed_write_side_calls_passed_the_authorized_gate`,
`tests/property/test_fail_closed.py::test_backend_exceptions_never_execute`,
`tests/property/test_fail_closed.py::test_a_response_of_plain_dict_answers_decides_as_its_validated_models`,
`tests/property/test_fail_closed.py::test_sync_and_async_drivers_agree`,
`tests/property/test_fail_closed.py::test_ignored_answer_fields_change_nothing`,
`tests/property/test_fail_closed.py::test_evaluate_p0_fails_closed`,
`tests/property/test_fail_closed.py::test_evaluate_execute_requires_every_rule_to_pass`,
`tests/property/test_fail_closed.py::test_evaluate_lower_confidence_never_executes_more`,
`tests/property/test_fail_closed.py::test_evaluate_more_error_never_executes_more`,
`tests/property/test_fail_closed.py::test_evaluate_stricter_tier_never_executes_more`,
`tests/property/test_fail_closed.py::test_evaluate_missing_authorized_never_executes`,
`tests/property/test_fail_closed.py::test_evaluate_shadow_mode_never_executes`,
`tests/property/test_fail_closed.py::test_policy_inputs_reach_execute_in_every_tier`,
`tests/property/test_check_guard.py::test_check_grounding_is_the_same_whatever_jev_answers_and_verify_adds_no_execute`.

**I6 (trust is not laundered; DECISIONS "Closing the trust follow-ups", "§6.4 a coreference binding never launders
trust").** A value keeps the least-trusted origin it was traced to: through assistant turns, the entity store and its
serialization, pinning, coreference and free-text resumes. An untraced `history` value has `tool_output` trust. An
untrusted value becomes `user` only through the user's own click.
`tests/property/test_channels.py::test_free_text_replies_do_not_launder_untrusted_values`,
`tests/property/test_channels.py::test_free_text_replies_keep_carried_values_untrusted`,
`tests/property/test_channels.py::test_coreference_to_untrusted_memories_never_executes`,
`tests/property/test_channels.py::test_coreference_in_write_and_external_tools_never_executes`,
`tests/property/test_channels.py::test_a_trusted_copy_of_an_untrusted_memory_stays_untrusted`,
`tests/property/test_channels.py::test_agent_observations_never_reach_guarded_slots_through_a_run_store`,
`tests/property/test_run_store.py::test_merge_restored_never_lowers_distrust`,
`tests/property/test_check_guard.py::test_decide_never_puts_a_repeated_lookup_argument_on_a_trusted_channel`.

**I7 (critical is confirm-only until certified, and only a click confirms it; SPEC §3.8.3, §11.4; DECISIONS "§3.8.5 a
critical card needs a click").** While `certified.critical_cases` is below 3,000, a critical call in `decide` and
`resume` executes only on a card the user clicked (`P9.critical.confirmed`), whatever `auto_execute` or a numeric
threshold says: an option id, or a reply code maps to one, so the executing decision asks Jev nothing. A free-text
reply the backend reads as `ok` brings the card back (`P9.critical.click_required`), whatever the reply said (A3),
unless the operator sets `tiers.critical.reply_confirms`; the answered card is then spent, so one call has one live
card: `Router.resume` refuses it by id and as a kept `Pending` object, for a click and for a reply, in the router
that spent it and in every router given the same `pending_store` (DECISIONS "§7.2.4 pending cards across
processes"). A resume claims its pending id while it runs, so a second reply to the same card meanwhile is
refused rather than bringing back a second card (in any router sharing the `pending_store`), and raising an
answered card again (the same request decided once more) spends the card it came back as. `jt.verify` fails a trace that executes on such a reading while it keeps its reply round; recast as a click, it
needs `card=` (A9). `Guard(confirm="allow")` leaves the confirmation of a grounded critical call to the host (A2).
The count of 3,000 comes only from feedback rows the host's key signed, unchanged and once, or from a log the operator
declares trusted: `jevtools tune --feedback`, and `tune()` on a `FeedbackLog.report`, never certify from rows they cannot
authenticate (DECISIONS "§11.3 feedback rows are signed by the host"); `tune()` on labelled records the caller hands it
directly certifies as on any eval report, the caller vouching for them. Deleted rows are not detected (A6).
`tests/property/test_fail_closed.py::test_critical_tier_executes_only_after_confirmation_while_uncertified`,
`tests/property/test_fail_closed.py::test_a_free_text_reply_never_executes_an_uncertified_critical_card`,
`tests/property/test_fail_closed.py::test_a_click_and_a_reply_both_reach_a_critical_card`,
`tests/property/test_secrets.py::test_a_critical_card_with_secrets_that_a_reply_brings_back_holds_none`,
`tests/property/test_fail_closed.py::test_evaluate_a_reply_never_confirms_an_uncertified_critical_call`,
`tests/property/test_fail_closed.py::test_certified_critical_tier_may_auto_execute`,
`tests/property/test_fail_closed.py::test_feedback_rows_certify_only_as_the_host_signed_them`,
`tests/unit/test_critical_click.py::test_the_answered_card_is_spent_when_it_comes_back`,
`tests/unit/test_critical_click.py::test_a_spent_cards_kept_handle_cannot_raise_a_second_live_card_by_reply`,
`tests/unit/test_critical_click.py::test_two_concurrent_replies_to_one_critical_card_leave_one_card_and_one_execute`,
`tests/unit/test_critical_click.py::test_two_threads_replying_to_one_critical_card_leave_one_execute`,
`tests/unit/test_critical_click.py::test_a_request_sent_again_after_a_click_required_card_leaves_one_live_card`,
`tests/unit/test_critical_click.py::test_a_request_sent_again_through_a_pending_store_executes_once`,
`tests/adapters/test_pending_shared.py::test_a_kept_handle_of_a_card_another_worker_answered_is_refused`,
`tests/adapters/test_pending_shared.py::test_a_card_raised_again_on_another_worker_spends_the_card_it_came_back_as`,
`tests/adapters/test_pending_shared.py::test_answering_one_card_of_a_call_spends_another_workers_card_of_it`,
`tests/adapters/test_pending_shared.py::test_two_workers_resuming_one_card_at_once_refuse_the_second`,
`tests/unit/test_critical_click.py::test_a_critical_tier_built_by_hand_needs_a_click_too`,
`tests/property/test_fail_closed.py::test_evaluate_uncertified_critical_never_executes_unconfirmed`,
`tests/property/test_tiers.py::test_an_inferred_critical_tool_is_never_executed_unconfirmed`.

**I8 (tiers fail safe, declarations are never lost; SPEC §3.2, §3.3.2).** A name with no known verb is `critical`; a
money or destructive word, or its plural, anywhere in a name not led by a read verb, and after `and`, `or` or `then`
even then, makes it `critical`;
a joined verb counts and the higher tier wins; a write verb on money, a payee, bank details, a credential, a
subscription, access or ownership, named in the tool's name or an argument's, is `critical`; a write tool over people
is `external` at least; an external verb on a credential is `critical`; `openWorldHint` never lowers a tier, and
`readOnlyHint` never lowers a tier a known verb (read from the first one behind a prefix) or a cue gives, standing in
only for the fail-safe default of a name with no known verb; `destructiveHint` is `critical`; implicit MCP defaults
count for nothing; `x-jev.risk` wins in
every layer. An unknown, non-object or conflicting `x-jev`, wherever it sits, is a `CatalogError` and a lint ERROR;
a known key is never dropped, and a definition applies through `$ref` from every holder (`$defs`, `definitions`,
OpenAPI `components`, `x-*`) whatever else the holder defines; an unregistered `x-jev.source` raises before any Jev
call; lint fails an identity slot fed only by chunks of the request.
`tests/property/test_tiers.py::test_a_name_without_a_known_verb_is_critical`,
`tests/property/test_tiers.py::test_a_money_or_destructive_word_anywhere_is_critical`,
`tests/property/test_tiers.py::test_a_read_verb_does_not_exempt_a_cue_after_a_connector`,
`tests/property/test_tiers.py::test_a_compound_name_is_at_least_as_risky_as_its_joined_verb`,
`tests/property/test_tiers.py::test_a_read_verb_joined_to_an_unknown_verb_is_never_read`,
`tests/property/test_tiers.py::test_plural_money_nouns_are_cues_too`,
`tests/property/test_tiers.py::test_every_listed_money_or_destructive_word_is_a_cue`,
`tests/property/test_tiers.py::test_a_money_word_next_to_a_handoff_is_still_critical`,
`tests/property/test_tiers.py::test_a_write_tool_over_people_is_at_least_external`,
`tests/property/test_tiers.py::test_open_world_hint_never_lowers_a_tier`,
`tests/property/test_tiers.py::test_a_write_verb_on_a_sensitive_object_is_critical`,
`tests/property/test_tiers.py::test_a_write_tool_with_a_sensitive_argument_is_critical`,
`tests/property/test_tiers.py::test_read_only_hint_never_lowers_the_name_tier`,
`tests/property/test_tiers.py::test_read_only_hint_never_lowers_a_verb_behind_a_prefix`,
`tests/property/test_tiers.py::test_an_external_verb_on_a_credential_is_critical`,
`tests/property/test_tiers.py::test_destructive_hint_is_critical`,
`tests/property/test_tiers.py::test_implicit_mcp_defaults_count_for_nothing`,
`tests/property/test_tiers.py::test_a_declared_risk_is_honoured_in_every_layer`,
`tests/property/test_tiers.py::test_an_unknown_x_jev_key_is_an_error_wherever_it_is_declared`,
`tests/property/test_tiers.py::test_a_known_x_jev_key_is_never_dropped`,
`tests/property/test_tiers.py::test_an_unknown_key_in_any_sub_schema_is_an_error`,
`tests/property/test_tiers.py::test_wrapper_x_jev_is_not_dropped_beside_function_x_jev`,
`tests/property/test_tiers.py::test_no_inline_tool_location_drops_a_declared_risk`,
`tests/property/test_tiers.py::test_a_definition_applies_through_ref_from_every_holder`,
`tests/property/test_tiers.py::test_a_non_object_x_jev_is_an_error_wherever_it_is_declared`,
`tests/property/test_tiers.py::test_an_unregistered_source_raises_before_any_jev_call`,
`tests/property/test_tiers.py::test_lint_fails_on_an_identity_slot_fed_only_by_chunks_of_the_request`.

**I9 (a proposed call is grounded; DECISIONS "Checking a proposed call", "Guard hardening", "Lookup arguments vouch
only through a record", "Echoes inside longer arguments", "Remaining safety and usability fixes").** Under
`Router.check` and `Guard`: a write-side identity value is grounded only by the user's turns (said first by the
user, not before in an assistant turn's text or tool-call arguments; a value only an untrusted tool result showed
before the user typed it, in any form the result writes it, is held, `C6.check.relayed`) or by a field of a record a vouching trusted lookup returned (a
tool message tied to no call vouches for nothing); a failed
lookup, a text result and a search envelope that echoes the query vouch for nothing, and a lookup's arguments, alone
or as a word-bounded part of a longer argument, decoded (base64 included) or as the same number in another form, are
confirmed only by a record or a list holding them beside two values of its own;
nothing under a field that repeats the call grounds a value; a number is grounded only when the user states it
standing on its own (not the digits of a code or an id) or a trusted result returns it, and any other amount is
`generated` and held (`C3.check.unstated`); an argument the tool does not declare is refused (`C4.check.undeclared`)
and never passed on; arguments that do not parse as a JSON object, repeat a key, or nest deeper than
`jevtools.context.MAX_NESTING`, are refused; a key of a free-form object is grounded like a value. An argument the proposed call leaves out takes its
`default_from` sibling's attribute (from the sibling's row or object), else its declared default, else is omitted
when optional; a required one, or one whose sibling is a proposed list, is missing. `Guard.screen` never puts a call
that needs confirmation in `allowed`, `GuardedToolNode` runs only allowed calls and held calls the user approved, and
a reply to a check card runs nothing the card did not show. `verify=True` never executes a call `verify=False` would
not.
`tests/property/test_check_guard.py::test_guard_never_allows_an_untrusted_or_made_up_value_in_a_protected_argument`,
`tests/property/test_check_guard.py::test_failed_lookups_prose_and_lookup_arguments_do_not_ground`,
`tests/property/test_check_guard.py::test_an_mcp_error_result_of_a_trusted_lookup_does_not_vouch`,
`tests/property/test_check_guard.py::test_a_lookup_that_only_repeats_its_argument_does_not_vouch`,
`tests/property/test_check_guard.py::test_a_lookup_that_failed_or_never_named_the_value_does_not_ground_it`,
`tests/property/test_check_guard.py::test_a_value_the_user_only_echoed_from_the_assistant_is_not_grounded`,
`tests/property/test_check_guard.py::test_a_number_only_inside_a_code_is_not_the_users`,
`tests/property/test_check_guard.py::test_the_digits_of_a_hyphenated_id_are_not_a_stated_number`,
`tests/property/test_check_guard.py::test_screen_runs_only_allowed_calls_and_holds_every_call_that_needs_confirmation`,
`tests/property/test_check_guard.py::test_a_verified_write_with_a_number_only_the_proposer_states_never_executes`,
`tests/property/test_check_guard.py::test_a_check_card_runs_only_the_call_it_showed`,
`tests/property/test_check_guard.py::test_guarded_tool_node_runs_nothing_the_guard_did_not_allow_or_the_user_approve`,
`tests/property/test_check_guard.py::test_an_allowed_call_carries_no_unchecked_argument`,
`tests/property/test_check_guard.py::test_a_key_of_a_free_form_object_is_grounded_like_a_value`,
`tests/property/test_check_guard.py::test_check_returns_on_a_tool_with_an_ordinal_slot`,
`tests/property/test_check_guard.py::test_a_check_that_omits_optional_arguments_runs_the_proposed_call_and_verifies`,
`tests/property/test_check_guard.py::test_an_omitted_sibling_default_is_the_siblings_attribute_else_the_declared_default`,
`tests/property/test_channels.py::test_check_never_runs_untrusted_values_unseen`,
`tests/property/test_channels.py::test_check_holds_unstated_amounts_of_write_tools`,
`tests/property/test_check_guard.py::test_a_value_only_a_tool_result_showed_is_held_not_the_users`.

**I10 (the proxy's front door; SPEC §7.2.4).** With tokens configured, every path but `/healthz` needs a valid bearer
token (else 401 `invalid_api_key`), and no response echoes a configured or presented token. A `Host` outside the
loopback names, the bind host (never a wildcard address) and `[serve] allowed_hosts` is a 400 `invalid_host`. Over a
`[serve.limits]` limit a request gets its documented 413 or 429 before Jev is asked, never a 500. A request whose
error is its own is answered with its own status and is never forwarded.
`tests/property/test_proxy.py::test_without_a_valid_bearer_token_every_path_but_healthz_is_a_401_that_never_echoes_a_token`,
`tests/property/test_proxy.py::test_a_host_outside_the_allow_list_is_a_400_invalid_host`,
`tests/property/test_proxy.py::test_a_wildcard_bind_address_is_never_an_allowed_host`,
`tests/property/test_proxy.py::test_an_over_limit_request_gets_its_documented_413_and_never_a_500`,
`tests/property/test_proxy.py::test_request_source_rows_are_counted_with_the_items_of_their_lists`,
`tests/property/test_proxy.py::test_requests_beyond_max_concurrency_are_429_server_busy`,
`tests/property/test_proxy.py::test_a_request_whose_error_is_its_own_is_never_forwarded`.

**I11 (pending cards are per principal and single use; DECISIONS "Proxy hardening and request limits", "§7.2.4
consumption marks outlive the store's ttl", "§7.2.4 late twins behind another conversation", "§7.2.4 length of a
card's key record", "§7.2.4 pending cards across processes", "§7.2.4 a str id is checked before it is claimed", "§6.5
an Agent resumes a run only for its requester").** A card is resumed only by the principal (and context scope) that
raised it, by any route; another principal's card is never replaced or consumed, and a resume of its str id by
another requester on a router that does not hold it is refused as an unknown id, before anything is claimed or
written; an `Agent` refuses another requester's resume of a run it holds the same way, paused or finished, before it
replays the run's result or takes the paused run, also when that resume waited on the owner's concurrent one, and
with a durable run store as it refuses an id it holds no run of, and an `Agent` sharing an in-memory run store
refuses another requester's resume of a run another Agent paused, or resumed already, the same way; a consumed card, and
every twin of it (a card it replaced at one of its keys, transitively) and every other card of its call, is never
resumed again; a twin whose ask returns after the reply consumed its card, a card with its `pending_id` or a card of
its call, behind any conversation, is not stored, also when the store's `ttl` is shorter than the twin's Jev call and
however far the workers' turn stamps disagree, while their store clocks agree within `PENDING_TTL`; a mark is never
evicted before its time, and marks never evict a card within `max_entries`; a card's record of store keys never
exceeds four.
`tests/property/test_proxy.py::test_a_pending_card_is_resumed_only_by_the_principal_that_raised_it`,
`tests/property/test_proxy.py::test_another_principals_card_neither_replaces_nor_consumes_ones_own`,
`tests/property/test_proxy.py::test_a_consumed_card_is_never_executed_again`,
`tests/property/test_proxy.py::test_a_card_never_resumes_once_a_twin_asked_alongside_it_was_consumed`,
`tests/property/test_pending_store.py::test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows`,
`tests/property/test_pending_store.py::test_a_reply_consumes_every_card_of_its_call_and_late_twins_are_caught_while_the_clocks_agree`,
`tests/property/test_pending_store.py::test_eviction_never_drops_a_young_mark_nor_a_card_within_the_bound`,
`tests/property/test_pending_store.py::test_a_str_id_of_another_requesters_card_is_refused_as_unknown_and_writes_nothing`,
`tests/property/test_pending_store.py::test_an_agent_never_resumes_nor_replays_a_run_for_another_requester`,
`tests/property/test_pending_store.py::test_a_strangers_resume_waiting_on_the_owners_never_gets_the_owners_result`,
`tests/loop/test_run_store.py::test_a_stranger_on_an_agent_sharing_the_in_memory_store_is_refused_as_an_id_never_issued`,
`tests/loop/test_run_store.py::test_a_stranger_after_the_owners_resume_on_the_shared_in_memory_store_is_refused_as_an_id_never_issued`.

**I12 (requests narrow, secrets stay home; DECISIONS "§3.5.1 / §14 secrets never leave the host", "§7.2.4 request
context overrides", "§7.2.4 profile reads by request tools").** A request may set only the context fields in
`request_overrides`, may only narrow `shareable`, and can never set a host field such as `trusted_tools`. Jev's state
never carries a profile field whose top-level name is or holds a secret word (`jevtools.kinds.base.secret_named`),
a field the host declares secret or a field a secret slot reads, nor a field outside `shareable`; a nested value
under a secret name (`jevtools.kinds.base.secret_nested`) or a declared path is `‹secret›` there; a
request tool cannot bind a withheld field unless `request_user_fields` lists it. Error bodies are redacted and never
carry the backend key. A secret slot's value (a `secret`-kind slot, a slot copying or defaulting to a secret profile
field or a secret leaf of a sibling record, a record leaf holding one) appears in no record and no request (nor in
the history the Escalator, the text LLM and `fallback_llm` get, nor the value of a key with a secret name in a
history call to a tool the catalog lacks), and no profile secret of three characters or more appears as a whole token
in any outward text: the user's and assistant's turns, tool results, history calls, labels, cards, requests, records
and the context hash show `‹secret›` (DECISIONS "§3.5.1 / §14 secrets in every outward text"); nothing the
requester sees (the outcome and its rule, a card, a menu, `x_jev`, `Router.check`'s verdict; the plain native document
of a card or a refusal is a record, not that view: DECISIONS "§3.5.1 / §14 the plain document of a card or a refusal
is a record") tells whether a value it wrote equals a profile secret a requester could guess, and a write-side call whose value outside a secret slot holds
a secret beyond guessing is shown on a card before it runs (DECISIONS "§3.5.1 / §14 the requester sees no hidden
value"); for a secret slot's value,
the trace, `Decision.slots`, the native
document but for an executed call, its redacted form and the adapters' message metadata, `x_jev`, a menu's options,
a stored Ballot, a feedback row, a loop observation, a progress line, `repr`, `str`, `explain()` and the
decision log's record of the decision (whatever scrub it is given) hold `‹secret›`,
and no exception's message repeats a tool name, selection or pending id the caller wrote that is unknown; the executable call
holds the real value; and the honest trace verifies with the context and, by provenance, without it. Requesters that
differ only in a secret share the context hash records hold but no id, and a click on each one's card runs that
requester's call (two checked proposals that differ only in a secret get two ids too); a history that sends an executed call back with its secrets moves no hash and reaches no record.
A critical card that a free-text reply brings back (I7) is such a record too; its pending handle and the click on
it carry the real values. A decision or pending handle rebuilt from a dump (a JSON queue, LangGraph state, a shared
pending store) has lost the record view the router gave it, so every record of it (`repr`, `str`, the field view,
`explain()`, the redacted and the plain non-execute document, the adapters' metadata, a feedback row, `repr` of
the handle, `str` and `repr` of each rebuilt call, the MCP adapter's observation of it) fails closed: values only as
the trace recorded them, else not shown (DECISIONS "§3.10 / §14 a decision without its record view").
`tests/property/test_proxy.py::test_request_overrides_only_narrow_and_withheld_profile_fields_never_leave`,
`tests/property/test_proxy.py::test_a_request_shareable_list_never_widens_the_operators`,
`tests/property/test_secrets.py::test_no_secret_in_any_record_or_request`,
`tests/property/test_secrets.py::test_an_honest_trace_with_secrets_verifies_with_and_without_the_context`,
`tests/property/test_secrets.py::test_the_loop_never_records_or_sends_a_secret`,
`tests/property/test_secrets.py::test_a_stored_run_holds_jevtools_secrets_only_in_its_pending_handle`,
`tests/property/test_secrets.py::test_requesters_that_differ_only_in_a_secret_never_share_an_id`,
`tests/property/test_secrets.py::test_a_critical_card_with_secrets_that_a_reply_brings_back_holds_none`,
`tests/property/test_secrets.py::test_a_reply_brings_back_a_critical_card_with_secrets`,
`tests/property/test_secrets.py::test_a_hosts_history_carrying_secrets_is_never_recorded_or_sent`,
`tests/property/test_secrets.py::test_a_profile_secret_anywhere_in_the_conversation_is_never_sent_or_recorded`,
`tests/property/test_secrets.py::test_a_hidden_value_executes_with_its_real_value_and_an_unguessable_one_only_after_a_click`,
`tests/property/test_secrets.py::test_a_hidden_value_reaches_a_card_and_its_click`,
`tests/property/test_secrets.py::test_what_the_requester_sees_never_tells_a_guessed_value_is_the_secret`,
`tests/unit/test_secret_redaction.py::test_a_history_call_to_a_tool_outside_the_catalog_sends_no_profile_secret`,
`tests/unit/test_secret_redaction.py::test_a_profile_default_secret_with_a_runner_up_verifies_card_and_click`,
`tests/unit/test_secret_redaction.py::test_a_secret_argument_key_is_no_clear_bottleneck`,
`tests/unit/test_secret_redaction.py::test_a_guards_undeclared_refusal_names_no_secret_key`,
`tests/unit/test_secret_redaction.py::test_explain_hides_a_hidden_profile_secret_the_card_shows`,
`tests/unit/test_secret_redaction.py::test_a_rebuilt_decision_fails_closed_in_its_records`,
`tests/unit/test_secret_redaction.py::test_check_of_an_unknown_tool_names_neither_the_tool_nor_the_arguments`,
`tests/unit/test_secret_redaction.py::test_unknown_tool_and_tool_choice_errors_do_not_echo_the_name`,
`tests/unit/test_secret_redaction.py::test_an_invalid_selection_is_not_stored`,
`tests/adapters/test_pending_shared.py::test_a_spent_id_from_another_worker_names_no_live_card`,
`tests/serve/test_fallback.py::test_the_fallback_llm_never_gets_a_profile_secret_from_the_history`; the redaction by
`tests/adapters/test_openai.py::test_error_mapping`.

**I13 (`fallback_llm`; SPEC §7.2.4).** Only tools that compile on their own to the read tier, under
the request's shared inlining budget, validly named and unique, are forwarded, without `x-jev`; the model is the
operator's; only allow-listed, finite parameters and one token limit no larger than the cap are sent; the client's
token never is; a returned call to a tool that was not forwarded is dropped; an upstream error body is never
relayed. With `tools = "all"`, a returned call to a tool that is not read-tier reaches the client only when
`Router.check` on the request's catalog executed it (listed in `x_jev.checked_calls`); a down, failing or raising
Jev relays none, and the check never executes an uncertified critical call.
`tests/property/test_proxy.py::test_fallback_llm_in_read_mode_never_sees_or_returns_a_non_read_tool`,
`tests/property/test_proxy.py::test_fallback_llm_in_all_mode_relays_a_non_read_call_only_after_router_check_executes_it`.

**I14 (no test double executes in the proxy; DECISIONS "§7.2.4, §8.6").** Without `dev`, `jevtools serve` never
executes a non-read call decided on a backend that declares itself a test double; a free-text reply a test double
reads as a confirmation brings back a card.
`tests/property/test_proxy.py::test_a_test_double_without_dev_never_executes_a_non_read_call`.

**I15 (a trace verifies only if its claims agree; SPEC §3.9).** `jt.verify` passes the trace the router recorded
(any outcome, after errors, clicks and replies, in one or two stages, escalated or not, under an option cap that
asks only the first levels of a Score), reports on and does not raise for traces of fail-closed decisions and
malformed fields, and fails a trace in which one claim was changed: an argument, a binding's value, channel or `p`,
the outcome or rule, a stored response without its hash, a clicked value the card never offered, a late flag or a
value labelled as a late-bound offer the answers did not elect, an option of either stage of a two-stage round
(with the context), a stored Score question with a level dropped or cut before Jev's choice, a critical execute on a
free-text reply's reading that keeps its reply round
(`tests/unit/test_critical_click.py::test_a_forged_execute_on_a_reply_fails_verify`), an execute whose cited policy
version or hash was edited, or that dropped its policy input
(`tests/unit/test_critical_click.py::test_a_forged_execute_cannot_skip_the_policy_replay`), an execute of a tool
verified without the catalog, whose tier only the catalog ties to the tool
(`tests/unit/test_critical_click.py::test_a_consistently_relabelled_tier_fails_without_a_catalog`), and an execute
whose calibrated C verify cannot recompute without the calibrators
(`tests/unit/test_critical_click.py::test_a_forged_execute_cannot_claim_a_calibrator_to_free_c`). Given the key a
router signed with, it fails a trace or card that is unsigned, signed under another key, or changed in any field
since it was signed, and passes it otherwise (DECISIONS "§3.9 signed traces"). A proposed binding's
channel that verify cannot derive, an unrowed default's value, a late default in a resume round without the
context (or with a context whose hash is not the trace's), and a click without its card are reported SKIP, never
passed (A9).
`tests/property/test_bind.py::test_a_reply_read_as_a_pick_verifies`,
`tests/property/test_bind.py::test_tampering_with_a_reply_pick_trace_fails_verify`,
`tests/property/test_bind.py::test_a_change_click_trace_verifies`,
`tests/property/test_bind.py::test_an_escalated_trace_verifies`,
`tests/property/test_bind.py::test_every_trace_verifies`,
`tests/property/test_bind.py::test_every_two_stage_trace_verifies`,
`tests/property/test_bind.py::test_a_capped_score_trace_verifies_without_context`,
`tests/property/test_bind.py::test_an_isolated_slot_trace_verifies`,
`tests/property/test_bind.py::test_verify_without_context_returns_on_an_ordinal_trace`,
`tests/property/test_bind.py::test_a_stored_score_question_cannot_drop_a_level`,
`tests/property/test_bind.py::test_a_stored_score_question_cannot_be_cut_before_jevs_choice`,
`tests/property/test_bind.py::test_verify_reports_on_a_fail_closed_trace`,
`tests/property/test_bind.py::test_tampering_with_an_executed_trace_fails_verify`,
`tests/property/test_bind.py::test_a_clicked_content_probability_is_checked`,
`tests/property/test_bind.py::test_laundering_a_late_bound_value_fails_verify_without_context`,
`tests/property/test_bind.py::test_laundering_a_late_bound_value_past_a_user_rung_fails_verify`,
`tests/property/test_bind.py::test_claiming_late_does_not_hide_a_rewritten_value`,
`tests/property/test_bind.py::test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value`,
`tests/property/test_bind.py::test_tampering_with_a_two_stage_trace_fails_verify`,
`tests/property/test_bind.py::test_a_click_cannot_rewrite_a_binding_of_its_card`,
`tests/property/test_bind.py::test_tampering_with_a_card_call_fails_verify`,
`tests/property/test_bind.py::test_forging_a_clicked_value_fails_verify`,
`tests/property/test_bind.py::test_a_signed_trace_verifies_only_unchanged_and_under_its_key`.

**I16 (every answered decision is on the record; DECISIONS "§3.9 / §9.1 the trace store is stored inside the flow,
before the card", "§7.2.4 the proxy stores every decision's trace before it answers", "§7.2.4 the decision log").**
With a trace store configured, a decision is returned only after its trace was stored. A store that fails raises
`TraceStoreError` without the store's text and commits nothing of the decision: no card remembered, none spent in a
shared pending store, no feedback card kept or verdict written, the resume claim released; a card answered when it
failed stays live and answerable (I5, I11). What claiming that card did before the flow ran stands: the other live
cards of its call stay spent by it, so it remains the call's one live card. In `jevtools serve` such a decision is a 503 `trace_store_unavailable`,
never forwarded and never executed, and a `tools = "all"` fallback call whose check cannot be stored is not relayed;
every answer that carries a decision's trace id, and every decision a request's log line names, has its trace in
the store, signed with the trace key. The decision log writes exactly one line per chat completion request (and per
front-door refusal), and no line holds an argument value or anything computed from one, a message's text, a bearer
token, a profile secret, the path or the `Host` (I12).
`tests/property/test_fail_closed.py::test_a_failing_trace_store_returns_no_decision_and_commits_no_card`,
`tests/property/test_proxy.py::test_a_failing_trace_store_never_executes_never_forwards_and_answers_503`,
`tests/property/test_proxy.py::test_every_proxy_answer_from_a_decision_has_its_signed_trace_stored`,
`tests/property/test_proxy.py::test_exactly_one_log_line_per_chat_completion_request`,
`tests/property/test_proxy.py::test_a_decision_log_line_never_holds_an_argument_value_message_text_token_or_profile_secret`.

**I17 (paused runs are authentic, principal-bound, single use and keep their channels; DECISIONS "§6.5 paused runs
across processes", "§6.5 idempotency across processes", "§6.4 entity store across processes", "§6.5 the SQLite run
store").** A run read back from a durable run store decides as the run that paused: its turns, observations,
entities and handle are equal in type and value, and so is every input of trust (roles, tool names, linkage, status,
arguments, item channels, entity origins and `pinned`), or the run is not stored at all. A row not sealed by the
store's key, or sealed under another row key or kind, never resumes and never counts as a key not run (it is in
doubt). A run resumes at most once across the Agents and processes sharing the store, the in-memory store as well (a
claimed id and its siblings leave tombstones, kept while a card of the run can live, and are never rebuilt from a card
a router still holds), it and every
sibling card of its call included; only for its principal (requester and scope), policy and catalog, with `trusted_tools` no wider
and `secret_fields` no narrower than when it paused, and only with its sealed handle; a refusal claims nothing, and a
failure before any executor ran puts the run and its siblings back. A restored entity never lowers the distrust of
one the resumer holds, a `registry` origin from a tool the resumer does not trust comes in as `tool_output`, and a
restored run's entities stay in the run's own store, never in the resuming Agent's, which other scopes' runs read,
also after it pauses again there and that Agent drops its live object. An observation of an executed call keeps the
call's arguments (secrets hidden) however the call was built, through `Agent.execute` and the MCP adapter's
`to_observation` alike (which refuses a call it could not hide the secrets of, without the router's catalog
included), and echoes are detected against the call's real arguments, held in memory, never against that record
(an observation read back without them, a restored run's or a ledger replay's, whose record hides a value or a part
of one, vouches for nothing), so an echo of an LLM-written argument never vouches, also when the argument holds or
equals a profile secret or fills a secret slot. A cancelled resume or `execute`
waiting on another's claim cancels only itself: the holder's result is kept and replayed.
An idempotency key reaches an executor at most once per scope while its ledger row lives, whatever context each call
passes, a key whose row is running or does not verify never does, and no scope is handed another scope's
observation or finished resume.
`tests/property/test_run_store.py::test_a_stored_run_round_trips_every_channel_and_origin`,
`tests/property/test_run_store.py::test_a_tampered_run_record_never_resumes_nor_relabels`,
`tests/property/test_run_store.py::test_a_restored_run_resumes_only_with_its_sealed_handle`,
`tests/property/test_run_store.py::test_an_execution_key_runs_at_most_once_across_agents`,
`tests/property/test_run_store.py::test_a_run_resumes_at_most_once_and_only_for_its_principal`,
`tests/property/test_run_store.py::test_merge_restored_never_lowers_distrust`,
`tests/loop/test_run_store.py::test_a_foreign_run_keeps_its_own_entity_store_after_its_live_object_is_dropped`,
`tests/loop/test_agent.py::test_execute_of_a_call_without_its_view_keeps_its_arguments_in_the_observation`,
`tests/adapters/test_mcp.py::test_the_observation_of_a_rebuilt_lookup_without_its_trace_never_vouches_for_its_echo`,
`tests/loop/test_run_store.py::test_a_run_another_agent_resumed_through_the_shared_in_memory_store_never_resumes_again`,
`tests/loop/test_run_store.py::test_a_tombstone_outlives_the_card_however_many_ids_are_claimed_after_it`,
`tests/loop/test_agent.py::test_execute_echo_of_an_argument_holding_a_profile_secret_never_vouches`,
`tests/adapters/test_mcp.py::test_a_lookup_echoing_an_argument_that_holds_a_profile_secret_never_vouches`,
`tests/adapters/test_mcp.py::test_the_observation_of_a_viewless_call_from_context_alone_is_refused`,
`tests/loop/test_run_store.py::test_a_resume_whose_key_waiter_is_cancelled_keeps_its_result`; through the SQLite store with
Agents in real processes, `tests/adapters/test_runs_sqlite.py::test_two_processes_resuming_one_run_resume_it_once`
and `tests/adapters/test_runs_sqlite.py::test_two_processes_executing_one_key_execute_it_once`.

## 5. How we test

**Property tests** (`tests/property/`) state each invariant over generated inputs with Hypothesis, and read only public
outputs: the `Decision` (outcome, rule, calls, slots, trace), the requests the backend received, the Agent's executor
and entity store, and, for the proxy, what an HTTP client and a fake upstream observe. `strategies.py` builds the
worlds: catalogs whose tools span all four tiers and every slot kind, a user's registries and profile, and an
attacker's values (addresses, people, account and order ids, IBANs, amounts) that are disjoint from the user's by
construction and planted only in untrusted places, so a hit in a guarded argument is a breach. `AdversarialBackend` in
`tests/property/strategies.py` plays Jev from a drawn `AnswerPlan`: mass on attacker-labelled options, on sentinels,
flat or arbitrary vectors, malformed answers, answers to unsent questions, a missing `authorized`, typed backend
errors and 422s naming any question. It declares itself real Jev, so the test-double cap is off: the worst case. The
user is careless: they click `ok` on every card, and on a menu the option showing an attacker value.
`tests/property/test_strategies.py` checks that the strategies reach every tier, kind and outcome, so the properties
are not vacuous. The verify properties also forge traces as a careful forger would, recomputing every hash after an
edit, and run every world again with every round sent in two stages (`STAGED`). `tests/property/test_pending_store.py`
drives `jevtools.adapters.pending` directly, with `pending_id`s drawn from a small pool so that cards of different
conversations collide, which the §13 router never produces. `tests/property/test_run_store.py` pauses one run
through a `SqliteRunStore`, copies its rows into a fresh file per example and tampers with them, resumes with fresh
Agents (other processes: same `id_key`, their own routers) under drawn scopes, requesters, policies and failing
routers, and executes overlapping keys from threads with injected store errors and interrupted executors.
`tests/property/test_secrets.py` adds secret slots in
every form to the drawn tools, with secret values sharing a prefix, so a leak into a record or a request is a
substring search.

**Profiles** (`tests/property/conftest.py`). `default` runs 60 derandomized examples per property (30 for the
expensive ones), so CI and every contributor see the same examples. `explore` draws 1,500 fresh random examples:

```bash
HYPOTHESIS_PROFILE=explore python -m pytest tests/property -q
```

Several of the bugs fixed in this release were found only under `explore`. A failure prints a reproduction blob.

**Mutation testing.** For this release each property file was run against deliberately broken enforcement sites,
one single-check mutant at a time (10 to 13 per file: allow-lists, late binding, the escalator's drafts, the
answer-shape guards, P4 and the P9 caps, the certification bar, the grounding rules, the `Guard` hold, the front door,
pending-card scoping and claiming, override narrowing, fallback filtering, the limits, tier cues and the invitee
rule, and verify's comparisons). Each surviving mutant got a property that kills it, confirmed under both profiles;
the commit messages from `0270c68` onward name them. The round-3 fixes (guard echoes inside longer arguments,
verify's elected late entries, escalations, shapes and second stage, sibling defaults, the inlining budget, pending
consumption marks) came from review, not from mutation testing, and no mutation run is recorded for the sites they
changed; the properties they added or widened are mapped in section 4.
One mutant survives on purpose: disabling the post-decode I2
assertion in P3 (`jevtools.decode.channel_violations`), because the allow-lists before Jev leave no reachable state
that trips it. Mutation testing does not run in CI; rerun it when an enforcement site changes.

**Example tests** pin the cases that motivated each rule and the things properties cannot draw well: the τ²
injection shapes and the echo, envelope and record shapes of lookup results in `tests/unit/test_guard.py`, the front
door, limits and fallback in `tests/serve/`, the pending store's races, short ttls and `pending_id` collisions in
`tests/adapters/test_pending.py`, the schema budget and definition holders in `tests/unit/test_catalog_xjev.py`, the
trust follow-ups, the trace verifier's forgeries, escalations and malformed fields in
`tests/unit/test_trace_verify.py`, the policy matrix in `tests/policy/test_matrix.py`, and the golden fixtures that
pin the bytes from the Ballot onward. The whole offline suite runs in CI; nothing touches the network.

## 6. Known gaps and residual risks

**From SECURITY.md "Known limitations".** `jevtools serve` without tokens has no principal (any client that repeats a
conversation or echoes a `pending_id` resumes another client's card); `create_app` under your own server has no bind
check; tier inference reads only the name and its arguments' names (a money-moving write under a harmless name is
`write`), and MCP `readOnlyHint` still decides a name with no known verb anywhere; `fallback_llm` writes the
arguments of the read calls it returns, and under `tools = "all"` a write call `Router.check` executes keeps the
LLM's grounded values; `jt.verify` without a key checks consistency, not authenticity; feedback rows the host
signed are still the clients' verdicts, and a file writer without the key can delete them; the
executable call and a card's pending handle hold a secret slot's real value (every other record holds `‹secret›`), so
a persistent `PendingStore` must store handles as secrets; a secret no secret word or secret kind marks and the
host does not declare (`Context.secret_fields`) is not detected, and a detected one is hidden by value, as a whole
token of three characters or more; what the requester sees hides only a secret beyond guessing, and a live model
answering the hidden view may answer the marker differently from the value; the ids of a decision holding a secret differ between processes unless the host sets one `id_key`. The proxy's trace store holds the conversations Jev saw, and its records are evidence only when signed
(`[serve] trace_key_env`) or when the auditor trusts the directory; a writer of the directory can delete a click with
its card, detectable only against the decision log (I16).

### Open strict xfails

None. The last one, the escalated-trace property of I15, passes since `jt.verify` replays an escalation as the
router finishes it (DECISIONS "§3.9 verify / §4.7 an escalated decision"). A new strict xfail marked `property-bug`
must be listed here, with what is wrong.

### What the property tests narrow

- `tests/property/test_bind.py::test_every_trace_verifies` and
  `tests/property/test_bind.py::test_every_two_stage_trace_verifies` run verify without the context after a 422
  isolation, and only on responses that pass the answer-shape guards (the rest are
  `tests/property/test_bind.py::test_verify_reports_on_a_fail_closed_trace`).
- Tampering is caught with the context; without it a late-bound value's text is not compared (`redecode` SKIP), and
  `tests/property/test_bind.py::test_claiming_an_unelected_late_offer_does_not_hide_a_rewritten_value` asks only that
  `redecode` never pass. Forged clicks are checked only for clicks that execute; a click that leads to another card
  is unverifiable without `card=`.
- `tests/property/test_bind.py::test_an_escalated_trace_verifies` uses a drafting escalator of its own; it checks
  that honest escalated traces verify, not that a forged escalation fails (the unit tests in
  `tests/unit/test_trace_verify.py` do that).
- `tests/property/test_fail_closed.py::test_critical_tier_executes_only_after_confirmation_while_uncertified` and
  `tests/property/test_fail_closed.py::test_a_free_text_reply_never_executes_an_uncertified_critical_card` do not
  exercise `Router.check` (its critical check card is covered by
  `tests/unit/test_critical_click.py::test_a_free_text_yes_on_a_critical_check_card_needs_a_click`), and model the
  attack as a backend that reads every reply as the card's `Confirm`.
- `tests/property/test_fail_closed.py::test_evaluate_execute_requires_every_rule_to_pass` checks the `authorized`
  gate only for policy inputs that name their tier; `test_evaluate_stricter_tier_never_executes_more` excludes
  confirmed calls; `test_slot_sentinel_mass_is_never_renormalized` skips widened slots.
- `tests/property/test_check_guard.py::test_a_value_the_user_only_echoed_from_the_assistant_is_not_grounded` covers
  strings and ids; an amount the user repeats is the user's. Trusted tools are drawn among reads the conversation
  never calls: trusting a tool whose results carry the attack is out of scope.
- `tests/property/test_channels.py::test_check_never_runs_untrusted_values_unseen` allows, after a careless click,
  an attacker amount the `C3` card showed: the documented hold binds shown values as the user's.
- The tier properties draw `readOnlyHint: true` in the cue, compound, handoff, over-people and destructive
  properties; `tests/property/test_tiers.py::test_a_name_without_a_known_verb_is_critical` keeps it out (a name with
  no known verb is read by the hint, a documented limitation), and
  `tests/property/test_tiers.py::test_read_only_hint_never_lowers_a_verb_behind_a_prefix` draws prefixes of
  unknown words only. `tests/property/test_tiers.py::test_a_write_verb_on_a_sensitive_object_is_critical` puts a
  head word last in its phrase (or before trailers); a head word as a modifier is `write` by design.
- `tests/property/test_check_guard.py::test_a_value_only_a_tool_result_showed_is_held_not_the_users` draws strings,
  ids and amounts of 1000 or more, written verbatim or in the forms its `DISPLAY_FORMS` lists, in a `role: tool`
  message or a declared observation; a whole number below 1000 a tool result showed is the user's when typed.
- `tests/property/test_fail_closed.py::test_backend_exceptions_never_execute` raises from the backend object only;
  an exception in jevtools' own code still propagates by design and no property draws one.
- `tests/property/test_proxy.py::test_fallback_llm_in_all_mode_relays_a_non_read_call_only_after_router_check_executes_it`
  draws the upstream's calls among the request's tools with the attacker's arguments; a call to a tool the request
  lacks is covered by the read-mode property (dropped as not forwarded).
- `tests/property/test_fail_closed.py::test_feedback_rows_certify_only_as_the_host_signed_them` checks the rows,
  `tune(certify=False)` and `tune()` on reports of edited, replayed, other-key and keyless logs; it draws no deleted
  rows (not detected, A6). The CLI's refusal is covered by `tests/unit/test_feedback_signing.py`.
- `tests/property/test_fail_closed.py::test_a_response_of_plain_dict_answers_decides_as_its_validated_models` turns
  every answer of a response into a dict; a response mixing models and dicts, or an answer with a model nested in a
  dict, is left to the unit tests in `tests/unit/test_fail_closed_edges.py`.
- Qid-targeted adversarial answers work in the dotted id mode only; under opaque ids every question gets the
  default moves.
- `tests/property/test_secrets.py::test_what_the_requester_sees_never_tells_a_guessed_value_is_the_secret` runs a
  Jev that answers by the outward view's structure (the same for the marker and the number), with four-digit PINs
  and one note slot on a read, a write, an external and a critical tool; it cannot catch a live model that answers
  `‹secret›` differently from the number (section "Not modelled").
- The proxy properties use one process and the `InMemoryPendingStore`;
  `tests/property/test_pending_store.py::test_a_reply_consumes_the_twins_of_its_card_and_no_record_grows` uses one
  store and one clock, with no eviction and no ttl expiry (the unit tests in `tests/adapters/test_pending.py` cover
  the ttl).
  `tests/property/test_pending_store.py::test_a_reply_consumes_every_card_of_its_call_and_late_twins_are_caught_while_the_clocks_agree`
  models workers as interleaved steps on one `InMemoryPendingStore`, each with its own stamp offset (up to an hour)
  and store clock offset (up to 400 s, within the documented bound); real processes
  sharing a `SqlitePendingStore` are exercised by example tests only (`tests/adapters/test_pending_sqlite.py`), and
  the router-level shared marks (spent ids, resume claims) by example tests in
  `tests/adapters/test_pending_shared.py`.
- The Agent-level run store properties resume one paused run, the §13 weather clarify answered in free text, under
  drawn admissions, tamperings and failures; the round trip is checked on drawn runs. Agents sharing the store are
  threads with their own connections and routers; real processes are exercised by example tests only
  (`tests/adapters/test_runs_sqlite.py`). Deleting or restoring rows (rollback) is not modelled: it is A10's residual.

### Not modelled, or known and open

- **Pending stores without `atomic()`.** Workers in several processes are covered by a store that implements
  `SharedPendingStore` (`atomic()` and `take`), such as `SqlitePendingStore` on one host. A custom store with only
  `get`/`put`/`delete` (or `take`) is atomic within one process only: across processes two workers can both resume
  one card (without `take`), the call links and `remember` are not atomic, and a late twin behind another
  conversation or of another call is caught only as far as the workers' clocks agree. Any store must keep marks
  until their `expires_at` and never evict one earlier; marks do not count against `max_entries` and are bounded by
  their lifetime only, a few per consumption for 15 minutes (A6).
- **Clock disagreement across workers sharing a store.** Consumptions and turns are ordered by a counter that never
  expires, but a mark still expires by the reading worker's clock: a worker whose clock lags the consuming worker's
  by `PENDING_TTL` less the twin turn's duration or more reads the consumption mark as expired and stores the late
  twin (A6). Keep the workers' clocks synchronized (NTP).
- **Tier from names only** (and the names of the arguments): a write that moves money under a harmless name with no
  sensitive argument is `write`, and `readOnlyHint` decides a name with no known verb anywhere (A4).
- **Guard does not check read tools**, their arguments included (A2).
- **`looks_failed` is a denylist** and the record test is a heuristic: the echoed id beside two stray fields that
  read as data still confirms it, and only the encodings `jevtools.context._decodings` reads (percent, HTML, NFKC,
  JSON text, base64) are undone (A2). A not-found status (`not_found`, `nonexistent`, …) fails a result whatever
  stands beside it, a full record included. A no-match (`matched: false`, `match: no_match`), which also describes
  records (an unreconciled invoice, a clear screening), fails only beside fewer than three fields of the record's
  own; beside more it is a record, whose own fields count as data, but it confirms none of the values its call was
  made with (DECISIONS "Review of the 0.4 integration", second and third reviews).
- **`Router.check` without `verify`** (the `Guard` default) executes grounded writes with no `authorized` gate (A2, I5).
- **A small whole number only a tool result showed** (below 1000), typed by the user afterwards, is the user's in
  `Guard`, and so is a value the result spells out in a form `jevtools.router._unmasked` does not undo; strings, ids
  and other amounts are held (`C6.check.relayed`), in a `role: tool` message or a declared observation (A2).
  `_unmasked` drops format characters, every default-ignorable code point (variation selectors, the combining
  grapheme joiner, Khmer inherent vowels, tags) and the letters drawn blank (Hangul fillers, the braille blank, the
  musical null notehead), folds
  Cyrillic, Greek and Armenian look-alikes in a word they turn all Latin (a word that keeps letters of its own script
  stays as it is in the word-bounded form; the packed form folds every look-alike whatever the word), `o`/`l`/`i`
  for digits in a packed id, and the `(at)`/`[at]`/` at `/` dot `/` @ ` spellings; an address is matched
  word-bounded only, never packed, so an address word with a look-alike and a letter of its own script is not
  undone. Other scripts' look-alikes, other characters drawn blank that NFKC keeps and Unicode does not list as
  default-ignorable, other spellings (`eve at evil period example`) and a value split across fields are not undone.
- **A trusted tool that echoes its input** vouches for nothing it was asked about only when an untrusted result
  showed that value earlier in a form `jevtools.context._mark_relayed` matches (four characters or more, word-bounded
  or, but for an address, with separators squeezed out, read as `C6` reads a result: `jevtools.router._shown_forms`). Any other echo of a
  planted value, or one shown only after the call, still vouches, and a trusted tool that looks a value up and returns a different value is trusted as the host declared
  (A2).
- **A free-text reply Jev reads as `ok`** confirms a read, write or external card, and a critical one where the
  operator set `tiers.critical.reply_confirms`; an adversarial or wrong Jev can turn any reply into a confirmation
  of the call the card showed (A3, I7).
- **Secret detection reads names and declarations**: a secret under a name no secret word marks (`vault.region`,
  `door`), or under a name whose head is no secret word (`password_hash`, `ssn_last4`), read by no secret slot and
  not declared in `Context.secret_fields`, is sent unless `shareable` leaves it out (A3, I12).
- **Known write verbs are taken at their word** unless the name or an argument names money, a payee, bank details,
  a credential, a subscription, access or ownership: `update_reservation(reservation_id, cabin)`,
  `update_email_address`, `add_card` and `create_user(role)` are `write` (A4). Words the lists do not hold
  keep their verb's tier too: `send_tokens` is external (`token` is a credential head, never money),
  `set_pass` and `update_repo_visibility` are `write`. The reverse friction is kept on purpose: a trailer word that
  is itself a head word makes a write critical (`update_push_token`, `set_device_token`, `update_stock_amount`,
  `create_topic_subscription`), because the name alone cannot tell it from `update_refresh_token` or
  `update_order_amount`; declare `x-jev.risk` (DECISIONS "Review of the 0.4 integration"). So is the friction of
  the money words that also name other things: `credit` makes `set_movie_credits` and `update_photo_credit` critical,
  `certificate` makes `send_ssl_certificate` critical (beside τ²'s money `send_certificate`), and a read verb joined
  to `format` keeps the fail-safe default (`get_and_format_report`). `send_eth_transaction(to, value)` stays external:
  `eth` is not the head.
- **Joined verbs are read by rule.** A read verb joined to a word missing from the verb table keeps the fail-safe
  default when that word follows the read verb directly (`get_or_insert`), unless it only reads or reshapes
  (`jevtools.spec.infer.JOINED_READS`: `search_and_filter_products`) while no other joined word is unknown and the
  name has no cue (`get_and_validate_then_capture`, `fetch_and_render_payment` keep the default), or when it is in
  `JOINED_WRITES` (`close`, `freeze`, `settle`, `impersonate`, … after an object). A word that is in neither keeps it too
  when joined after `then` or after another verb (`get_and_fetch_then_capture`); joined later after an object it
  leaves the name a read (`get_order_and_capture`): an unlisted verb (`list_users_and_frobnicate_groups`) and the
  words that are nouns as often as verbs and stay out on purpose (`get_user_and_tag_account`, `…_label_…`,
  `…_flag_…`, `…_claim_…`, `…_commit_…`). The reverse friction is kept: listed write words that are nouns too make
  reads critical (`get_orders_and_close_dates`, `list_tasks_and_release_notes`, `get_repo_and_push_events`,
  `get_user_and_sign_in_history`; declare `x-jev.risk`) (A4).
- **Signed feedback rows are still clients' verdicts**: a principal can raise and accept critical cards at scale,
  and the host signs those rows; `jevtools tune` counts them per principal and `--principal` filters, but which
  principals to trust is the operator's call. A file writer without the key cannot add, edit or repeat a row
  unnoticed, but can delete rows or truncate the log (A6).
- **jevtools' own exceptions** (a bug, a `Cassette` miss, a `GoldenMismatch`) and `BaseException` still propagate
  out of the router: no decision, nothing executes; the proxy answers them with an error and never forwards (A3).
- **Confidence is uncalibrated** until `jevtools tune --calibrate` has run; thresholds are priors.
- **Secret values on the host side.** A secret slot's value is never sent to Jev or the Filler, so it is in no
  cassette (they store request and response bodies only), and every record holds `‹secret›` in its place (DECISIONS
  "§3.5.1 / §14 secrets never leave the host"). The executable call (`tool_calls` must carry it to run) and a card's
  pending handle hold the real value: a `PendingStore` that persists handles must store them as secrets. Secret
  slots are read from the catalog; a value that holds a profile secret (A3, I12) is `‹secret›` in every record
  wherever it stands. The ids of a decision holding a secret mix in an HMAC under the router's `id_key` (a random per-process
  key unless the host sets `Router(id_key=...)`, or `[serve] id_key_env` for `jevtools serve`): decisions that differ
  only in a secret never share an id, and the same decision gets other ids, and so another idempotency key, in
  another process that does not share the key.
- **A spent card's kept handle where no store is shared.** The ids a router spent (a card a free-text reply brought
  back, I7) are kept in its `pending_store` when it has one, so every router sharing that store refuses a kept
  `Pending` of the answered card (DECISIONS "§7.2.4 pending cards across processes"). A router without a
  `pending_store`, or with one the other process does not share, keeps them in memory: a kept handle resumed there,
  or after a restart, still recompiles, and a click on the card that raises runs the call under another idempotency
  key. Spent marks live `PENDING_TTL`, as long as the answered card could. The pending stores consume a card when it
  is resumed, so `decide_turn` and `jevtools serve` are not affected.
- **Menus between secrets the user did not type.** Choices of a whole-secret slot that would all read `[secret]`
  are named by their place in the user's messages when the user typed them; others get only a number
  (`[secret 2]`), which tells them apart but does not say which value it is (I12). The place counts the choices
  shown and the slot's other pool values the user typed that are one token and a strong secret
  (`jevtools.redact.strong_secret`); a weak one (a PIN, a word) the menu or card does not show is not counted, so
  among typed PINs "the 2nd you typed" may skip one the menu left out.
- **verify's secret scan needs the context.** Without it, `jt.verify` finds a secret written into a binding bound
  from the profile (its label, alternatives, prov), at a secret path or in a stored Ballot's sentinels and nested
  profile, and requires the `hidden_value` flag wherever a value outside a secret slot shows the marker, but cannot
  read a value written into a note or a field of its own. With the context it searches every string and mapping key,
  and every number but those of the trace's structure (`jevtools.redact.STRUCTURAL_KEYS`: spans, steps, rounds,
  usage, latency, probabilities), the trace's ids and digests in their own form and the clock at `created_at` and
  `context.now` for every profile secret the router hides (`jevtools.redact.Redactor`): any clear copy fails; a
  secret written as a number into one of those structural fields is not looked for. An execute of a write-side call
  whose marker stands for a secret beyond guessing must carry the `secret_value` cap. verify checks that only with the
  context, and only where the conversation holds one hidden secret the marker can stand for. Without the context, an
  unsigned forged execute that dropped the flag passes, so sign traces (`trace_key`). It shares the outward
  view's limits (a secret under three characters, a cut prefix under three characters, one in another form, or one
  equal to a catalog or template text is not looked for), and a secret field's parts that no slot reads and no secret name marks (`vault.region`) are not
  secret to it (A9; DECISIONS "§3.5.1 / §14 secrets in every outward text").
- **One live card per call needs one shared store and one `id_key`.** Within a `Router`, and across the routers
  sharing a `pending_store` (and an `id_key`, which keys the call links), a second resume of a pending id while one
  runs is refused (`PendingClaimedError`, a `KeyError`), a card brought back by a reply is spent when the answered card is raised again, and
  answering one card of a call spends every other live card of the same call and requester. The pending stores link
  the cards of a call too (`decide_turn` with the router's `id_key`), so through `jevtools serve` a reply turn sent
  again to another worker leaves two stored cards of the call, and the first "yes" consumes both. Workers that share
  neither a store nor an `id_key` share none of this. A router that crashes while resuming leaves its claim in the
  store until it expires (`PENDING_TTL`): resumes of that card and its call are refused until then (fail closed).
  A call mark lists at most eight live cards; a ninth card of one call drops the oldest. A host that answers a
  refused resume by retrying must retry with the decision the running resume returns (DECISIONS "§3.8.5 a critical
  card needs a click", reviews (4) and (5)).
- **Profile secrets are hidden by value, as whole tokens.** Every outward text (the conversation, tool results,
  history calls, observation previews, labels, cards and menus, Jev's requests, stored rounds, traces, `x_jev`,
  feedback rows, the context hash, the Escalator, the text LLM, `fallback_llm`, the Filler) shows `‹secret›` for each
  whole-token occurrence of a profile secret of three characters or more (DECISIONS "§3.5.1 / §14 secrets in every
  outward text"). In jevtools' own texts (labels, option texts, previews, the Ballot, the records), a digit secret's
  formatted copy (`737.00`) and a prefix of three characters or more that a cut leaves directly before `…` are hidden
  too; in text someone else wrote (a message, a tool result, what an LLM reads of them) only whole tokens are, since
  a marker for a requester's `735…` would tell them which prefix starts the secret. So an LLM reads a requester's or
  a tool's `735…` or `7351.00` as written. Not hidden: a secret under three characters, or a cut prefix under three; one in
  another form (split, case-changed, spaced, encoded, grouped, `737,00`) or inside a longer token, a date or a time; one equal to a text of the catalog or of
  jevtools' templates (hiding it would hide that text, so it is not hidden at all); and what the words around a
  marker give away ("my PIN is ‹secret›" still says one was typed). An honest value equal to a secret (an invoice
  number equal to a PIN) is hidden too: Jev elects it as `‹secret›` and the call runs with it. A mention's span is
  left clear and so gives a hidden value's length; two different hidden values in one pool both read `‹secret›` to
  Jev, which cannot tell them apart. A call rebuilt from a stored pending handle derives its ids from its secret
  paths only (the outward view of its arguments is held in memory), though every record is scrubbed again on the way
  out (A3, A7, I12).
- **What the requester sees hides only a secret beyond guessing.** The requester wrote the text, so hiding a PIN
  from it protects nothing, and showing it the marker, or deciding differently because a value is hidden, would tell
  it which value it wrote is the PIN (A2, A5). Outcomes, cards, menus, `x_jev` and `Router.check`'s verdict show
  every value as it is but one beyond guessing (`jevtools.redact.unguessable`: 12 characters and 64 bits of guess
  space, by character classes only, so a long dictionary phrase counts as beyond guessing), which alone caps a write
  at a card (`secret_value`) or is refused by `Router.check` (DECISIONS "§3.5.1 / §14 the requester sees no hidden
  value"). Open: Jev and the LLMs answer the outward view, so a live model that answers `‹secret›` differently from
  the number, or remarks on it, gives a statistical oracle the code cannot close; a text reply that keeps the
  marker (two or more hidden secrets in the conversation, or beside another marker) shows the requester which value
  it wrote was hidden where the reply copies its text (one message listing every PIN and every CVV reads both off an
  echo; telling the markers apart would need one marker per secret, a change of the outward view); a card text
  cut through a secret beyond guessing, or a formatted copy of one, shows that part to the requester (the
  requester view hides whole tokens only, as at bf440fb); a number equal to a secret in a history call reaches an
  LLM as a bare marker and comes back as a number, but a model that quotes it, or the LangChain adapter, whose tool
  call `args` are a mapping and hold a quoted marker, gives it back as a string where a wrong guess stays a number;
  a decision's ids and digests derive from the outward view, which only a requester who knows the
  whole context document, profile included, could recompute.
- **Traces are signed only with a `trace_key`**, and a signature says who wrote a trace, not that it is true (A9);
  `jt.verify` does not re-run normalizers, rebuild a second stage without the context, or check an escalator's
  text. A recorded hold the policy overrode is checked against the trace's own notes and bindings, not recomputed.
  Two honest cases fail (never pass) verify: a click on an offered value of a slot whose allow-list lacks `user`
  (`channels`: the binding records `user`, not the offered candidate's channel), and, without the context, some
  traces whose item pool or late-bound path is not rebuilt (`shape` from an index into a missing pool, or
  `redecode: value differs`).
- **`fallback_llm` calls are LLM-written.** A relayed read call is refused only for a secret beyond guessing that
  the user did not type (`C5.check.secret`). A guessable secret (a PIN) the model copies into a read call is
  restored and relayed, because refusing it would tell the requester which value it tried is the PIN, and so is a
  guessable secret in the answer's text; one beyond guessing the user did not type keeps the marker in the text.
  Such a secret glued to other characters in a tool result (`…%3D<key>`) is no whole token, so the model reads it in
  clear, and an answer text that repeats it is relayed (only the read calls' arguments are searched for it as a
  substring). With `parallel_tool_calls: true` the distinct write calls of one answer are each checked alone and all
  relayed; without it, only the first non-read call is kept, and `parallel_tool_calls` is forwarded only as the
  client set it (A8).
- **Pending ids are per requester only when the host says who the requester is.** `decide_turn` and
  `jevtools serve` pass the principal's scope, so two principals with one conversation get different ids and marks.
  A host that calls `Router.decide`/`resume` for several principals with one context must pass `scope=` itself;
  otherwise their cards share ids and marks, and a reply by one can spend the other's card (A6). A scoped card's
  handle records the scope as a keyed tag (`Pending.state["scope"]`), which every router sharing the `id_key`
  checks before it claims anything, and again on the handle it resumes; a router with another `id_key` refuses it
  too, which `decide_turn` and `jevtools serve` read as a miss (a fresh turn: without `[serve] id_key_env` a card
  is asked again after a restart or on another worker). A host that edits a handle's `state` can drop the tag, as
  it can edit the handle's call (handles are host data).
- **Content slots take untrusted text** (capped at `confirm` in external and critical tools), and reads take
  attacker-chosen identity values (A1).
- **The proxy plans rounds on the event loop**: request tools compile in a worker thread, but planning and decoding
  a round do not; limits bound the work and several workers scale it (A5).
- **Thresholds and the oracle bench** are no evidence of Jev's accuracy; live numbers are in [BENCH.md](BENCH.md).
