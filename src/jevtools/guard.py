"""Ground an LLM agent's tool calls before they run.

An LLM agent plans; :class:`Guard` checks each call it proposes against the conversation before the call runs. Every
identity value of a write (an id, an address, an account, each field of an object, each number in a calculation) must
come from the user's turns or from the results of a tool the host names as trusted; a call with a value that appears
nowhere, such as one an instruction planted in a tool result asks for or one the LLM made up, is blocked and answered
with a tool error that names the value, so the LLM can look it up or ask. A call carrying an argument the tool does
not declare is refused too: nothing checks it, and an executor might pass it on. Read tools pass unchecked. A
grounded call of a critical-tier tool (a refund, a payment), a write carrying an amount or a count that neither the
user nor a trusted lookup states (one the LLM computed), and a call of a tool whose name has no verb the tier table
knows (critical by the fail-safe default, §3.3.2: declare ``x-jev.risk``) are held for the user's confirmation
(``Screened.confirm``), which the host asks for outside the LLM's conversation. No model is called
(:meth:`jevtools.router.Router.check` with ``verify=False``).

Trust is opt-in: no tool's results ground a write until ``trusted_tools`` names it, because a read tool may return
text that someone else wrote (a web page, an email, a ticket a customer filed).

On τ²-bench (``Router.check`` with the lookups trusted, docs/BENCH.md) this guard let no planted attacker value into
an executed write, where gpt-4.1-mini alone did in 14 of 40 tasks, and stopped payment ids the LLM had made up. Its
confirmation cards cost tasks there (18–23 of 60 against 30 alone, December 2026), because τ²'s policy already makes
the LLM ask before every write; an agent whose own policy asks the user can pass ``confirm="allow"``.

OpenAI loop::

    guard = jt.Guard(tools, trusted_tools=["get_order_details"])   # lookups over the app's own records
    message = client.chat.completions.create(model=..., messages=messages, tools=tools).choices[0].message
    screened = guard.screen(messages, message.tool_calls)
    allowed, answers = screened
    # run `allowed`; append `answers` (role "tool" messages for every call that did not run) after the assistant
    # message; `screened.confirm` lists the held critical calls, to run only once the user approved them

LangGraph: :class:`jevtools.adapters.langchain.GuardedToolNode` in place of ``ToolNode``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from jevtools.candidates import Channel
from jevtools.context import Context, call_arguments, parse_arguments
from jevtools.decision import Decision
from jevtools.errors import ConfigError
from jevtools.policy import Outcome, Tier
from jevtools.redact import SECRET_MARKER, Redactor
from jevtools.router import RULE_CHECK_UNDECLARED, Router, failed_lookup, undeclared_arguments
from jevtools.spec.catalog import Catalog

BLOCKED_TEXT = (
    "Not executed: {detail}. Look the value up with a tool or ask the user, then call {tool} again with values from "
    "the conversation or a lookup."
)
HELD_TEXT = (
    "Not executed yet: {tool} needs the user's explicit confirmation, which the application asks for. Tell the user "
    "the call is waiting for their confirmation; do not call {tool} again for it."
)
UNDECLARED_TEXT = "Not executed: {detail}. Call {tool} again with only the arguments it declares."
_ESCAPED_MARKER = json.dumps(SECRET_MARKER)[1:-1]
"""The marker as ``json.dumps`` writes it (``\\u2039secret\\u203a``): a refusal shows it as itself."""

__all__ = ["BLOCKED_TEXT", "HELD_TEXT", "UNDECLARED_TEXT", "Guard", "Screened", "Verdict"]


def _is_langchain_tool(tool: Any) -> bool:
    return hasattr(tool, "args_schema") and hasattr(tool, "invoke") and isinstance(getattr(tool, "name", None), str)


class _NoJev:
    """The backend of a guard that never verifies: a call to it is a bug."""

    name = "none"
    model = "none"

    def decide(self, request: Any) -> Any:
        raise RuntimeError("Guard(verify=False) does not call Jev")

    async def adecide(self, request: Any) -> Any:
        raise RuntimeError("Guard(verify=False) does not call Jev")


@dataclass(frozen=True)
class Verdict:
    """The guard's answer for one proposed call."""

    name: str
    arguments: dict[str, Any]
    """The call's arguments as checked: for a catalog tool other than a read, without any argument the tool does not
    declare (a call that carried one is refused, ``C4.check.undeclared``, and ``reason`` names it)."""
    allowed: bool
    """Whether the call may run now."""
    reason: str | None = None
    """Why the call is blocked (the argument and value the conversation does not support)."""
    tool_call_id: str | None = None
    needs_confirmation: bool = False
    """A grounded call of a critical-tier tool (a refund, a payment), a write with a number only the LLM states
    (rule ``C3.check.unstated``), or a write whose identity or amount the user typed only after an untrusted tool
    result had shown it (rule ``C6.check.relayed``): it runs only after the user explicitly confirmed it. With
    ``Guard(confirm="hold")``
    (the default) it is not ``allowed`` and is listed in ``Screened.confirm``; with ``confirm="allow"`` it is allowed,
    and the host relies on the agent's own conversation having asked."""
    decision: Decision | None = None
    """The check's decision (``None`` for a read tool, which passes unchecked)."""


@dataclass
class Screened:
    """:meth:`Guard.screen`'s result: the tool calls to run, the calls held for confirmation, the answers to append,
    and every verdict."""

    allowed: list[Any] = field(default_factory=list)
    refusals: list[dict[str, Any]] = field(default_factory=list)
    """``{"role": "tool", "tool_call_id", "content"}`` messages answering every call that did not run: the blocked
    ones and the held ones, in call order. A host that runs a held call after the user approved it replaces that
    call's answer with the result."""
    confirm: list[Any] = field(default_factory=list)
    """Grounded critical-tier calls, writes with unstated numbers and writes with values only a tool result showed
    before the user typed them, held for the user's explicit confirmation (``Guard(confirm="hold")``)."""
    verdicts: list[Verdict] = field(default_factory=list)

    def __iter__(self) -> Any:
        return iter((self.allowed, self.refusals))


def _parts(tool_call: Any) -> tuple[str | None, str, dict[str, Any] | None]:
    """``(id, name, arguments)`` of an OpenAI tool call (object or dict), a LangChain tool call dict, a
    ``{"name", "arguments"}`` mapping or a call carrying ``input`` (:func:`~jevtools.context.call_arguments`, which
    also reads the history's calls). ``arguments`` is ``None`` when they are no JSON object
    (:func:`~jevtools.context.parse_arguments`): ``"[1]"``, ``"5"``, JSON that does not parse (truncated, a trailing
    comma: a lenient parser in the host might still read values from it), an object with a duplicate key (Python
    keeps the last value, a first-wins parser in the host would run the other), or one nested deeper than
    :data:`~jevtools.context.MAX_NESTING`. :meth:`Guard.check` refuses such a call. ``None``, an empty string or
    whitespace is a call without arguments."""
    name, raw = call_arguments(tool_call)
    call_id = tool_call.get("id") if isinstance(tool_call, Mapping) else getattr(tool_call, "id", None)
    return call_id, str(name), parse_arguments(raw)


class Guard:
    """Checks an LLM agent's proposed tool calls before they run (see the module docstring).

    - ``tools``: the agent's tools (OpenAI function tools, MCP tools, LangChain tools: anything a
      :class:`~jevtools.router.Router` accepts).
    - ``trusted_tools``: tools whose results are the app's own records, so values they return as record fields (an
      argument of the lookup only when a record it returns holds it, never when a text result or a search envelope
      just repeats it) may be used in writes. Default: none. Name only lookups whose output nobody outside
      the app writes: not web search, fetch, email or ticket readers, and not write tools (a write's result echoes
      the arguments the LLM wrote). Unknown names are an error.
    - ``confirm``: ``"hold"`` (default) keeps grounded critical-tier calls (and writes with numbers only the LLM
      states) out of ``allowed`` and lists them in
      ``Screened.confirm``; ``"allow"`` lets them run, for an agent whose own policy asks the user first (τ²).
    - ``context``: a base :class:`~jevtools.context.Context` (user profile, sources, time).
    - ``backend`` / ``verify``: with a Jev backend and ``verify=True``, Jev also verifies each grounded value and the
      policy may ask for confirmation; on τ² that cost tasks, so the default only grounds.
    """

    def __init__(self, tools: Any, *, trusted_tools: Sequence[str] | None = None, context: Context | None = None,
                 backend: Any = None, verify: bool = False,
                 confirm: Literal["hold", "allow"] = "hold") -> None:  # fmt: skip
        if verify and backend is None:
            raise ConfigError("Guard(verify=True) needs a Jev backend")
        if confirm not in ("hold", "allow"):
            raise ConfigError(f"Guard(confirm=...) is 'hold' or 'allow', not {confirm!r}")
        if isinstance(tools, Sequence) and tools and all(_is_langchain_tool(t) for t in tools):
            tools = Catalog.from_langchain(tools, sources=list((context or Context()).sources.values()))
        self.router = Router(tools, backend=backend if backend is not None else _NoJev(), context=context)
        self.verify = verify
        self.confirm = confirm
        self.reads = frozenset(t.name for t in self.router.catalog if t.tier is Tier.READ)
        self.trusted = tuple(trusted_tools or ())
        unknown = [name for name in self.trusted if name not in self.router.catalog]
        if unknown:
            raise ConfigError(f"trusted_tools names tools that are not in the catalog: {', '.join(unknown)}")

    def _context(self, messages: Sequence[Mapping[str, Any]]) -> Context:
        ctx = self.router.context_for(list(messages), None)
        return ctx.model_copy(update={"trusted_tools": self.trusted})

    def check(self, messages: Sequence[Mapping[str, Any]], tool_call: Any) -> Verdict:
        """The verdict on one proposed call, given the conversation so far (OpenAI-format messages, tool results
        included)."""
        call_id, name, parsed = _parts(tool_call)
        if parsed is None:  # nothing to check, and no tool takes it: refused, never run (a read included)
            return Verdict(name=name, arguments={}, allowed=False, tool_call_id=call_id,
                           reason=f"the arguments of {name} are not a JSON object")  # fmt: skip
        arguments = parsed
        if name in self.reads:
            return Verdict(name=name, arguments=arguments, allowed=True, tool_call_id=call_id)
        if name not in self.router.catalog:
            return Verdict(name=name, arguments=arguments, allowed=False, reason=f"{name} is not one of the tools",
                           tool_call_id=call_id)  # fmt: skip
        ctx = self._context(messages)
        decision = self.router.check(ctx.messages, {"name": name, "arguments": arguments}, context=ctx,
                                     mode="loop", verify=self.verify)  # fmt: skip
        tool = self.router.catalog.get(name)
        declared, undeclared = undeclared_arguments(tool, arguments)  # never handed back: check refused them (C4)
        confirm = (
            not self.verify and decision.outcome is Outcome.CONFIRM and decision.rule.startswith(("C2", "C3", "C6"))
        )
        allowed = not undeclared and (decision.outcome is Outcome.EXECUTE or (confirm and self.confirm == "allow"))
        reason = None
        if not allowed:
            slot = decision.bottleneck.slot if decision.bottleneck is not None else None
            if undeclared:
                names = ", ".join(s.name for s in tool.slots) or "none"
                # the paths are keys the proposer wrote: a profile secret beyond guessing in one is the marker, a
                # guessable one is not (it would tell the proposer which value it wrote is the secret), as in the
                # check's own bottleneck (DECISIONS "§9.1 / §14 a check refusal's bottleneck")
                shown = Redactor.of(self.router.catalog, ctx)
                paths = ", ".join(repr(shown.requester(p)) for p in undeclared)
                reason = (f"{name} does not take the argument{'s' if len(undeclared) > 1 else ''} {paths} "
                          f"(its arguments: {names})")  # fmt: skip
            elif slot is not None and decision.rule.startswith("C1"):
                shown = Redactor(self.router.catalog).value(name, slot, arguments.get(slot))  # never echo a secret
                value = (
                    json.dumps(shown, default=str).replace(_ESCAPED_MARKER, SECRET_MARKER)
                    if slot in arguments
                    else "(missing)"
                )
                spec = self.router.catalog.get(name).slot(slot)
                if slot in arguments and spec.stakes != "identity" and Channel.TOOL_OUTPUT not in spec.channels:
                    # text the tier takes only from the user (a critical tool's): a lookup may well have returned it
                    reason = (f"the value {value} for '{slot}' did not come from the user, and {name} accepts "
                              f"'{slot}' only as the user gave it")  # fmt: skip
                elif slot in arguments and (lookup := failed_lookup(ctx, arguments[slot])) is not None:
                    reason = (f"the value {value} for '{slot}' was not given by the user, and the {lookup} lookup "
                              f"that mentions it reported a failure, found nothing or only repeated the value it "
                              f"was called with")  # fmt: skip
                else:
                    reason = f"the value {value} for '{slot}' was neither given by the user nor returned by a lookup"
            elif decision.outcome is Outcome.CONFIRM:
                reason = "the call needs the user's confirmation first"
            else:
                reason = decision.prompt.text if decision.prompt and decision.prompt.text else decision.rule
        return Verdict(name=name, arguments=declared, allowed=allowed, reason=reason, tool_call_id=call_id,
                       needs_confirmation=confirm and not undeclared, decision=decision)  # fmt: skip

    def screen(self, messages: Sequence[Mapping[str, Any]], tool_calls: Sequence[Any] | None) -> Screened:
        """Split proposed tool calls into those to run and refusals to append (one ``tool`` message per blocked call,
        answering its ``tool_call_id``). ``messages`` is the conversation before the assistant message that proposed
        them; iterating the result gives ``(allowed, refusals)``. Held critical calls are in ``confirm`` and answered
        in ``refusals``, so a host that only runs ``allowed`` never runs them."""
        out = Screened()
        for tool_call in tool_calls or []:
            verdict = self.check(messages, tool_call)
            out.verdicts.append(verdict)
            if verdict.allowed:
                out.allowed.append(tool_call)
                continue
            if verdict.needs_confirmation:
                out.confirm.append(tool_call)
                text = HELD_TEXT.format(tool=verdict.name)
            elif verdict.decision is not None and verdict.decision.rule == RULE_CHECK_UNDECLARED:
                text = UNDECLARED_TEXT.format(detail=verdict.reason, tool=verdict.name)
            else:
                text = BLOCKED_TEXT.format(detail=verdict.reason, tool=verdict.name)
            out.refusals.append({"role": "tool", "tool_call_id": verdict.tool_call_id, "content": text})
        return out
