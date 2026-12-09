"""MCP interop (spec §7.1): the MCP client still executes; jevtools decides.

Ingest lives in :meth:`Catalog.from_mcp <jevtools.spec.catalog.Catalog.from_mcp>` (a ``tools/list`` result as JSON
or ``mcp`` objects; only *explicitly present* annotation hints count, §3.3.2) and
:meth:`Catalog.afrom_mcp_session <jevtools.spec.catalog.Catalog.afrom_mcp_session>`. This module emits:

- :func:`call_decision`: ``await session.call_tool(name, arguments, meta={"jevtools/idempotency_key": …})`` for an
  executed decision (duck-typed over any object shaped like ``mcp.ClientSession``; no ``mcp`` dependency);
- :func:`result_content` / :func:`to_observation`: a ``CallToolResult`` as the content of a loop observation
  (§6.3, through :func:`jevtools.loop.ingest_observation`), so the next decision can bind values found in it
  (``tool_output`` channel). The Agent's MCP executor path shares the same helpers (``result_content`` *is* the
  observation's content, :func:`jevtools.sources.toolsource.result_data`; ``is_error`` is the loop's error test)
  and ``_meta`` key.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from jevtools.canonical import jsonable
from jevtools.decision import Decision, ToolCall
from jevtools.errors import NotExecutableError, UsageError
from jevtools.context import _with_call_arguments
from jevtools.loop import IDEMPOTENCY_META_KEY, LoopObservation, ingest_observation, mcp_is_error
from jevtools.sources.toolsource import result_data

if TYPE_CHECKING:
    from jevtools.context import Context
    from jevtools.spec.models import ToolSpec


def _call(decision: Decision, index: int) -> ToolCall:
    if not decision.tool_calls:
        raise NotExecutableError(
            f"decision {decision.decision_id} has no tool call to execute (outcome {decision.outcome.value}, rule "
            f"{decision.rule}); only an executed decision may reach the MCP server",
            decision_id=decision.decision_id, outcome=decision.outcome.value, rule=decision.rule,
        )  # fmt: skip
    return decision.tool_calls[index]


def call_arguments(decision: Decision, index: int = 0) -> dict[str, Any]:
    """The keyword arguments of ``session.call_tool`` for ``decision.tool_calls[index]``:
    ``{"name", "arguments", "meta": {"jevtools/idempotency_key": …}}``."""
    call = _call(decision, index)
    return {"name": call.name, "arguments": jsonable(call.arguments),
            "meta": {IDEMPOTENCY_META_KEY: call.idempotency_key}}  # fmt: skip


async def call_decision(session: Any, decision: Decision, *, index: int = 0) -> Any:
    """Execute an executed decision on an MCP client session and return its ``CallToolResult``.

    Raises ``ValueError`` when the decision carries no tool call (confirm, clarify, abstain…): nothing but an
    ``execute`` outcome ever reaches a server. A synchronous session (``call_tool`` returning the result) works too.
    """
    result = session.call_tool(**call_arguments(decision, index))
    return await result if inspect.isawaitable(result) else result


def result_content(result: Any) -> Any:
    """The useful content of a ``CallToolResult`` (dict or ``mcp`` object), exactly as a loop observation holds it:
    ``structuredContent`` when present, else the text blocks joined by newlines, parsed as JSON when they are JSON
    (:func:`jevtools.sources.toolsource.result_data`; non-text blocks are left out)."""
    return result_data(result)


def is_error(result: Any) -> bool:
    """``isError`` of a ``CallToolResult`` (:func:`jevtools.loop.mcp_is_error`)."""
    return mcp_is_error(result)


def to_observation(
    decision: Decision, result: Any, *, step: int, index: int = 0, catalog: Iterable[ToolSpec] | None = None,
    context: Context | None = None, **kw: Any,
) -> LoopObservation:  # fmt: skip
    """The loop observation of an executed call and its ``CallToolResult`` (:func:`jevtools.loop.ingest_observation`:
    ``structuredContent`` first, ``isError`` → status ``error``, typed items and entities for the next pools).
    Keywords (``request`` for the preview ranking, ``emits``, ``output_schema``, ``preview_chars``…) go to
    ``ingest_observation``.

    The observation is a record and keeps the call's arguments, every secret the marker: an echo is detected against
    them. A call of a decision rebuilt from a dump has lost its view; its arguments come from the trace, and when the
    trace is gone (or the call is another emitted call than ``decision.call``) from the call itself, hidden with
    ``catalog`` (the router's) and ``context`` (the profile it decided under). Without both such a call raises
    :class:`~jevtools.errors.UsageError`: an observation with no arguments would let a trusted lookup that only
    echoed an LLM-written value vouch for it (DECISIONS "§6.4 an executed call without its record view keeps its
    arguments"), and without the catalog a secret slot filled from a nested profile field stays in clear (DECISIONS
    "§6.4 an observation without its call's view needs the catalog"). Echoes are detected against the call's own
    arguments, held in memory beside the record (DECISIONS "§6.4 echoes are read from the real arguments")."""
    call = _call(decision, index)
    arguments = decision._call_record_arguments(call, catalog, context)
    if arguments is None:
        raise UsageError("to_observation of a call without its record view and its trace needs context= and the "
                         "router's catalog=: the profile and the secret slots its observation hides")  # fmt: skip
    observation = ingest_observation(result, call.name, step, arguments=jsonable(arguments), call_id=call.id, **kw)
    return _with_call_arguments(observation, call.arguments)


__all__ = [
    "IDEMPOTENCY_META_KEY",
    "call_arguments",
    "call_decision",
    "is_error",
    "result_content",
    "to_observation",
]
