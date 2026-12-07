"""What the proxy sends to ``fallback_llm`` and what it relays back (spec §7.2.4 graceful degradation).

The fallback LLM writes its tool calls itself: nothing in them was nominated or elected, so the proxy limits what it
may call instead of checking the call.

- **Tools.** A tool is forwarded only as a well-formed OpenAI function tool: a name matching
  :data:`TOOL_NAME`, a parameters schema that is an object (``type`` absent or ``"object"``), ``x-jev`` stripped.
  A name the request carries twice is never forwarded. With ``tools = "read"`` (the default) a tool is forwarded
  only when its inferred tier (§3.3.2, the same catalog compiler and inference the router uses) is read; a tool
  that does not compile has no known tier and is not forwarded. ``tools = "all"`` forwards every valid tool, but a
  returned call to a tool that is not read-tier is relayed only when ``Router.check`` (grounding plus one Jev round:
  the ``authorized`` and ``verify`` Nouls) on the request's compiled catalog returns ``execute``
  (:func:`checked_answer`; DECISIONS "§7.2.4 graceful degradation, ``tools = "all"`` relays only checked calls").
- **Parameters.** The model is the configuration's. Of the caller's parameters only :data:`FORWARDED_PARAMS` pass
  (each type-checked; a value of the wrong type, or a number that is not finite, is dropped), and
  ``tool_choice``/``parallel_tool_calls`` only when tools are forwarded (a named ``tool_choice`` only when it names a
  forwarded tool). Exactly one token limit is sent, under the configured parameter name (``max_tokens`` or
  ``max_completion_tokens``): the smallest of the configured cap and the caller's ``max_tokens`` and
  ``max_completion_tokens``. Everything else (``n``, ``logprobs``, ``user``, ``logit_bias``, ``response_format``,
  provider routing such as OpenRouter's ``models``/``provider``…) is dropped. The operator's ``options`` apply last
  (a token limit among them replaces the cap). A request JSON cannot encode (a ``NaN`` in a message) is
  :class:`UnencodableRequest` and is not sent.
- **Answer.** Only a chat completion is relayed, rebuilt from its known fields, each of its expected type
  (:data:`ANSWER_FIELDS`, :data:`USAGE_FIELDS`). A tool call naming a tool that was not forwarded, a call that is
  not a function call or whose arguments are not a JSON object or string, and the legacy ``function_call`` are
  dropped and listed in ``x_jev.dropped_calls``; a message left with no call and no text gets :data:`DROPPED_TEXT`.
  Upstream errors are never relayed: a non-2xx answer or a body that is not a chat completion (not strict JSON —
  ``NaN``, nesting too deep — or not a completion) is :class:`FallbackError` 502 ``fallback_upstream_error`` (the
  upstream status named, its body not), a timeout 504 ``fallback_timeout``.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from jevtools.context import Redact, redacted_turn
from jevtools.policy import Tier
from jevtools.spec.catalog import Catalog, strip_xjev, to_raw
from jevtools.spec.schema import InlineBudget

TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
"""A tool name the proxy forwards (OpenAI's function-name rule)."""

INVALID_NAME = "<invalid name>"
"""How ``x_jev.dropped_calls`` lists a dropped call whose name does not match :data:`TOOL_NAME`."""

DROPPED_TEXT = (
    "I can't do that here: the fallback model asked for an action this service does not forward to it, so nothing "
    "was run."
)
"""The content of a fallback answer whose every tool call was dropped and that carried no text (a fixed template)."""


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _stop(value: Any) -> bool:
    return isinstance(value, str) or (
        isinstance(value, list) and 1 <= len(value) <= 4 and all(isinstance(v, str) for v in value)
    )


FORWARDED_PARAMS: dict[str, Callable[[Any], bool]] = {
    "temperature": _number,
    "top_p": _number,
    "presence_penalty": _number,
    "frequency_penalty": _number,
    "seed": _int,
    "stop": _stop,
}
"""Caller parameters forwarded as they are (with their type check); ``max_tokens``, ``max_completion_tokens``,
``tool_choice`` and ``parallel_tool_calls`` are forwarded under the rules of the module docstring."""

TOKEN_LIMITS = ("max_tokens", "max_completion_tokens")
"""The caller's token limits; the smallest, capped, is sent under the configured name."""

ANSWER_FIELDS: dict[str, Callable[[Any], bool]] = {
    "id": lambda v: isinstance(v, str),
    "object": lambda v: isinstance(v, str),
    "created": _int,
    "model": lambda v: isinstance(v, str),
    "system_fingerprint": lambda v: isinstance(v, str),
}
"""Top-level fields of the upstream chat completion that are relayed (with their type check), besides ``choices``
and ``usage``."""

USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
"""The ``usage`` counts that are relayed (integers only)."""


class FallbackError(Exception):
    """The fallback LLM failed in a way the caller sees as a generic upstream error (never its body)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class UnencodableRequest(ValueError):
    """The request cannot be encoded as JSON (a non-finite number, which Starlette's parser accepts), so it is not
    forwarded."""


def not_a_completion() -> FallbackError:
    return FallbackError(502, "fallback_upstream_error", "fallback_llm answered with a document that is not a chat "
                         "completion")  # fmt: skip


# --------------------------------------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------------------------------------


def openai_tool(tool: Any) -> dict[str, Any] | None:
    """``tool`` (an OpenAI function tool or an MCP tool) as the OpenAI function tool that is forwarded, ``x-jev``
    stripped; ``None`` when its name or schema is invalid or it is not a function tool."""
    if not isinstance(tool, Mapping):
        return None
    if "inputSchema" in tool:
        name, description, parameters, strict = tool.get("name"), tool.get("description"), tool["inputSchema"], None
    elif tool.get("type", "function") == "function" and isinstance(tool.get("function"), Mapping):
        function = tool["function"]
        name, description = function.get("name"), function.get("description")
        parameters, strict = function.get("parameters"), function.get("strict")
    else:
        return None
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        return None
    if parameters is None:
        parameters = {"type": "object", "properties": {}}
    if not isinstance(parameters, Mapping) or parameters.get("type", "object") != "object":
        return None
    out: dict[str, Any] = {"name": name}
    if isinstance(description, str):
        out["description"] = description
    out["parameters"] = strip_xjev(dict(parameters))
    if isinstance(strict, bool):
        out["strict"] = strict
    return {"type": "function", "function": out}


def tool_tier(
    tool: Any, *, sidecar: Any = None, sources: Sequence[Any] = (), budget: InlineBudget | None = None
) -> Tier | None:
    """The tier the catalog compiler infers for ``tool`` alone (§3.3.2), ``None`` when it does not compile.
    ``budget`` is shared with the other tools compiled for the same request, so many tools cannot add up to a stall."""
    try:
        return Catalog([to_raw(tool)], sidecar=sidecar, sources=sources, budget=budget).tools[0].tier
    except Exception:  # noqa: BLE001 - a tool that does not compile has no known tier
        return None


def _forwardable(tool: Any) -> dict[str, Any] | None:
    """:func:`openai_tool`, ``None`` when its schema is too deep to copy (a bad tool's compile failed the same way;
    the encoder could not send it either)."""
    try:
        return openai_tool(tool)
    except RecursionError:
        return None


def forwarded_tools(tools: Any, *, mode: str, sidecar: Any = None, sources: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """The request's tools the fallback LLM may see (see the module docstring), in request order. A tool whose
    schema cannot be copied (nested deeper than the recursion limit) is never forwarded. The tools are compiled one
    by one under one :class:`~jevtools.spec.schema.InlineBudget`, as one catalog's would be: a tool compiled after it
    is spent, if a ``$ref`` of it copies anything, does not compile and is not forwarded."""
    return [ft for ft, _ in tiered_tools(tools, mode=mode, sidecar=sidecar, sources=sources)]


def tiered_tools(
    tools: Any, *, mode: str, sidecar: Any = None, sources: Sequence[Any] = ()
) -> list[tuple[dict[str, Any], Tier | None]]:
    """:func:`forwarded_tools` with the tier each forwarded tool compiles to on its own (``None``: it does not
    compile). In ``read`` mode every tier is :attr:`Tier.READ`; in ``all`` mode the tiers say which returned calls
    :func:`checked_answer` must have judged."""
    budget = InlineBudget()
    pairs = [(tool, _forwardable(tool)) for tool in (tools if isinstance(tools, list) else [])]
    counts = Counter(ft["function"]["name"] for _, ft in pairs if ft is not None)
    out: list[tuple[dict[str, Any], Tier | None]] = []
    for tool, ft in pairs:
        if ft is None or counts[ft["function"]["name"]] > 1:
            continue
        tier = tool_tier(tool, sidecar=sidecar, sources=sources, budget=budget)
        if mode != "all" and tier is not Tier.READ:
            continue
        out.append((ft, tier))
    return out


# --------------------------------------------------------------------------------------------------------------------
# Request
# --------------------------------------------------------------------------------------------------------------------


def _tool_choice(choice: Any, names: set[str]) -> Any:
    """The ``tool_choice`` forwarded with ``names`` (``None``: none)."""
    if choice in ("auto", "none", "required"):
        return choice
    if isinstance(choice, Mapping) and choice.get("type") == "function" and isinstance(choice.get("function"), Mapping):
        name = choice["function"].get("name")
        if isinstance(name, str) and name in names:
            return {"type": "function", "function": {"name": name}}
    return None


def fallback_payload(body: Mapping[str, Any], *, model: str, tools: list[dict[str, Any]], max_tokens: int,
                     options: Mapping[str, Any], max_tokens_param: str = "max_tokens",
                     redact: Redact | None = None,
                     scrub: Callable[[Any], Any] | None = None) -> dict[str, Any]:  # fmt: skip
    """The ``chat/completions`` body sent to ``fallback_llm``: the configured ``model``, the messages with
    ``x_jev`` stripped (and, with ``redact(tool, arguments)``, the arguments of the tool calls the history carries
    redacted, as the Escalator gets them: ``jevtools.redact.Redactor.of(catalog, profile).arguments``; with ``scrub``,
    every message then passed through it: ``Redactor.scrub``, every profile secret in the user's text, the tool
    results and the assistant's turns the marker, DECISIONS "§3.5.1 / §14 secrets in every outward text"), the
    forwarded ``tools``, the allow-listed caller parameters and one token limit (sent as ``max_tokens_param``), then
    ``options``. With tools, ``parallel_tool_calls`` is forwarded when the client set it (:func:`single_calls`
    keeps one non-read call of an answer unless it is ``true``)."""
    payload: dict[str, Any] = {"model": model}
    messages = [{k: v for k, v in m.items() if k not in ("x_jev", "x-jev")} if isinstance(m, Mapping) else m
                for m in body.get("messages") or []]  # fmt: skip
    messages = [redacted_turn(m, redact) for m in messages] if redact is not None else messages
    payload["messages"] = [scrub(m) for m in messages] if scrub is not None else messages
    for key, valid in FORWARDED_PARAMS.items():
        if key in body and valid(body[key]):
            payload[key] = body[key]
    if tools:
        payload["tools"] = tools
        choice = _tool_choice(body.get("tool_choice"), {t["function"]["name"] for t in tools})
        if choice is not None:
            payload["tool_choice"] = choice
        # forwarded only as the client set it: an upstream that rejects the key would fail every tool request, and
        # single_calls keeps one non-read call of an answer whatever the upstream made
        if isinstance(body.get("parallel_tool_calls"), bool):
            payload["parallel_tool_calls"] = body["parallel_tool_calls"]
    if not any(key in options for key in TOKEN_LIMITS):
        limits = [body[key] for key in TOKEN_LIMITS if _int(body.get(key)) and body[key] >= 1]
        payload[max_tokens_param] = min([max_tokens, *limits])
    payload.update(options)
    return payload


def encode_payload(payload: Mapping[str, Any]) -> bytes:
    """``payload`` as strict JSON; raises :class:`UnencodableRequest` when it holds a non-finite number."""
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError:
        raise UnencodableRequest("the request carries a number JSON cannot encode (NaN or Infinity)") from None


# --------------------------------------------------------------------------------------------------------------------
# Answer
# --------------------------------------------------------------------------------------------------------------------


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_answer(content: bytes) -> Any:
    """The upstream body as strict JSON; raises :class:`FallbackError` (``fallback_upstream_error``) when it is not
    (``NaN``/``Infinity``, invalid UTF-8, nesting too deep for the parser)."""
    try:
        return json.loads(content, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise not_a_completion() from None


def _call_name(call: Any) -> Any:
    function = call.get("function") if isinstance(call, Mapping) else None
    return function.get("name") if isinstance(function, Mapping) else call.get("name") if isinstance(
        call, Mapping) else None  # fmt: skip


def _listed(name: Any) -> str:
    return name if isinstance(name, str) and TOOL_NAME.fullmatch(name) else INVALID_NAME


def _kept_call(call: Any, names: set[str], index: int) -> dict[str, Any] | None:
    if not isinstance(call, Mapping) or call.get("type", "function") != "function":
        return None
    function = call.get("function")
    if not isinstance(function, Mapping):
        return None
    name = function.get("name")
    if not isinstance(name, str) or name not in names:
        return None
    arguments = function.get("arguments")
    if isinstance(arguments, Mapping):
        arguments = json.dumps(arguments, ensure_ascii=False)
    if not isinstance(arguments, str):
        return None
    call_id = call.get("id")
    return {"id": call_id if isinstance(call_id, str) and call_id else f"call_{index}", "type": "function",
            "function": {"name": name, "arguments": arguments}}  # fmt: skip


def fallback_answer(doc: Any, *, names: set[str], x_jev: Mapping[str, Any]) -> dict[str, Any]:
    """The chat completion relayed to the caller: ``doc`` rebuilt from its known fields, tool calls kept only when
    they name a forwarded tool (``names``), every message marked with ``x_jev``. Raises :class:`FallbackError` when
    ``doc`` is not a chat completion."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("choices"), list) or not doc["choices"]:
        raise not_a_completion()
    out: dict[str, Any] = {k: doc[k] for k, valid in ANSWER_FIELDS.items() if valid(doc.get(k))}
    out.setdefault("object", "chat.completion")
    if isinstance(doc.get("usage"), Mapping):
        out["usage"] = {k: doc["usage"][k] for k in USAGE_FIELDS if _int(doc["usage"].get(k))}
    choices: list[dict[str, Any]] = []
    for i, choice in enumerate(doc["choices"]):
        message = choice.get("message") if isinstance(choice, Mapping) else None
        if not isinstance(message, Mapping):
            raise not_a_completion()
        calls = message.get("tool_calls") or []
        calls = calls if isinstance(calls, list) else [calls]
        kept: list[dict[str, Any]] = []
        dropped: list[str] = []
        for call in calls:
            ok = _kept_call(call, names, len(kept))
            if ok is not None:
                kept.append(ok)
            else:
                dropped.append(_listed(_call_name(call)))
        if message.get("function_call") is not None:
            dropped.append(_listed(_call_name(message["function_call"])))
        content = message.get("content") if isinstance(message.get("content"), str) else None
        if dropped and not kept and not content:
            content = DROPPED_TEXT
        marks = dict(x_jev)
        if dropped:
            marks["dropped_calls"] = dropped
        relayed: dict[str, Any] = {"role": "assistant", "content": content}
        if kept:
            relayed["tool_calls"] = kept
        if isinstance(message.get("refusal"), str):
            relayed["refusal"] = message["refusal"]
        relayed["x_jev"] = marks
        finish = choice.get("finish_reason")
        if kept:
            finish = "tool_calls"
        elif dropped or finish in ("tool_calls", "function_call") or not isinstance(finish, str):
            finish = "stop"
        index = choice.get("index")
        choices.append({"index": index if isinstance(index, int) and not isinstance(index, bool) else i,
                        "message": relayed, "finish_reason": finish})  # fmt: skip
    out["choices"] = choices
    return out


def relayed_calls(answer: Mapping[str, Any]) -> list[tuple[int, int, dict[str, Any]]]:
    """``(choice index, call index, call)`` of every tool call a :func:`fallback_answer` relays, in order."""
    out: list[tuple[int, int, dict[str, Any]]] = []
    for i, choice in enumerate(answer.get("choices") or []):
        for j, call in enumerate(choice["message"].get("tool_calls") or []):
            out.append((i, j, call))
    return out


def checked_answer(answer: dict[str, Any], verdicts: Mapping[tuple[int, int], Mapping[str, Any]]) -> dict[str, Any]:
    """``answer`` (a :func:`fallback_answer`) after ``Router.check`` judged the calls ``verdicts`` names (by choice
    and call index; ``{"name", "outcome", "rule"}``, outcome ``execute`` or anything else): a judged call whose
    outcome is not ``execute`` is dropped and listed in ``x_jev.dropped_calls``, every judged call is listed in
    ``x_jev.checked_calls``, and a message left with no call and no text gets :data:`DROPPED_TEXT`."""
    for i, choice in enumerate(answer["choices"]):
        message = choice["message"]
        calls = message.get("tool_calls") or []
        judged = [(j, verdicts[(i, j)]) for j in range(len(calls)) if (i, j) in verdicts]
        if not judged:
            continue
        marks = message["x_jev"]
        marks["checked_calls"] = [dict(v) for _, v in judged]
        refused = {j for j, v in judged if v.get("outcome") != "execute"}
        kept = [c for j, c in enumerate(calls) if j not in refused]
        dropped = [calls[j]["function"]["name"] for j in sorted(refused)]
        if dropped:
            marks["dropped_calls"] = [*marks.get("dropped_calls", []), *dropped]
        if kept:
            message["tool_calls"] = kept
            continue
        message.pop("tool_calls", None)
        if not message.get("content"):
            message["content"] = DROPPED_TEXT
        choice["finish_reason"] = "stop"
    return answer


def single_calls(answer: dict[str, Any], reads: set[str], *, parallel: bool) -> dict[str, Any]:
    """``answer`` (a :func:`fallback_answer`, after :func:`checked_answer`) with each message's calls cut to what a
    client may run once each: an exact copy of an earlier call (same name, same arguments as canonical JSON, keys in
    any order) is dropped, and unless the request set ``parallel_tool_calls`` to ``true`` only the first call to a
    tool that is not read-tier (``reads``) stays, as jevtools' own decide makes one call. Each judged call was
    checked alone, so two copies of one write would both pass, and the relayed calls carry no idempotency key: a
    client running both makes the write twice. A dropped call is listed in ``x_jev.dropped_calls``; a message left
    with no call and no text gets :data:`DROPPED_TEXT`."""
    from jevtools.canonical import canonical_str

    def ordered(value: Any) -> Any:  # canonical_str keeps key order; a copy with its keys reordered is still a copy
        if isinstance(value, Mapping):
            return {k: ordered(value[k]) for k in sorted(value, key=str)}
        if isinstance(value, list):
            return [ordered(v) for v in value]
        return value

    for choice in answer["choices"]:
        message = choice["message"]
        calls = message.get("tool_calls") or []
        if len(calls) < 2:
            continue
        seen: set[tuple[str, str]] = set()
        kept: list[dict[str, Any]] = []
        dropped: list[str] = []
        writes = 0
        for call in calls:
            name, raw = call["function"]["name"], call["function"].get("arguments")
            try:
                key = canonical_str(ordered(json.loads(raw) if isinstance(raw, str) else raw))
            except (ValueError, RecursionError, TypeError):
                key = str(raw)
            write = name not in reads
            if (name, key) in seen or (write and writes and not parallel):
                dropped.append(name)
                continue
            seen.add((name, key))
            writes += write
            kept.append(call)
        if not dropped:
            continue
        marks = message["x_jev"]
        marks["dropped_calls"] = [*marks.get("dropped_calls", []), *dropped]
        message["tool_calls"] = kept
    return answer


__all__ = [
    "ANSWER_FIELDS",
    "DROPPED_TEXT",
    "FORWARDED_PARAMS",
    "INVALID_NAME",
    "TOKEN_LIMITS",
    "TOOL_NAME",
    "USAGE_FIELDS",
    "FallbackError",
    "UnencodableRequest",
    "checked_answer",
    "encode_payload",
    "fallback_answer",
    "fallback_payload",
    "forwarded_tools",
    "openai_tool",
    "parse_answer",
    "relayed_calls",
    "single_calls",
    "tiered_tools",
    "tool_tier",
]
