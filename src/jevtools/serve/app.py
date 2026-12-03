"""``jevtools serve``: an OpenAI-compatible proxy (spec §7.2.4), so any language (R on day one) can use jevtools by
pointing an OpenAI SDK's ``base_url`` at it.

```
POST /v1/chat/completions   OpenAI Chat Completions with tools
GET  /v1/models             lists the configured model name ("jevtools")
GET  /healthz
```

- **Per-request context**: ``extra_body={"jevtools": {"context": {...}, "sources": {"contacts": [...rows]},
  "conversation_id": "…", "pending_id": "…"}}`` (the OpenAI SDK merges ``extra_body`` into the JSON body).
  ``context`` overrides the fields the operator's ``request_overrides`` lists (default ``now``/``tz``/``locale``/
  ``user``/``shareable``; ``include_system`` and ``observations`` on request). A known override field the list
  leaves out is a 400 ``jevtools_context_not_allowed``; an unknown field, a host field (``trusted_tools``,
  ``sources``, ``messages``, ``entities``, ``clock``), a ``tz`` that is no time zone or a ``now`` that does not
  convert to it is a 400 ``jevtools_bad_context``. ``shareable`` only narrows the configured list (``null`` keeps
  it), so a request never sends a profile field the operator withheld. A request's tools bind
  (``default_from: user.<field>``) only the ``[context].user`` fields Jev sees or ``request_user_fields`` lists
  (else a 400 ``jevtools_bad_tool``), and Jev is never shown a withheld one. ``sources`` adds registries for this
  request (rows of a configured source reuse its settings).
- **Pending CONFIRM/CLARIFY** live server-side in a :class:`~jevtools.adapters.pending.PendingStore` (in memory by
  default, TTL 15 min), keyed by ``x_jev.pending_id`` and by the prefix hash of the conversation up to the prompt.
  The next request resumes it (a click — ``yes``, an option number or text — costs no Jev call; free text runs a
  resume round). A miss (expiry, restart, another worker) compiles a fresh turn, which is still correct at the cost
  of one round.
- **Graceful degradation**: with ``fallback_llm`` configured, a request jevtools cannot serve — a bad tool schema,
  Jev failure (P0), or a decision the policy would escalate while no escalator is configured (``UNSUPPORTED``, a
  diffuse tool or slot) — is forwarded to it with ``x-jev`` stripped; the answer is marked
  ``x_jev.outcome = "fallback"``, ``x_jev.backend = "fallback_llm"``, ``x_jev.test_double = false``. What is
  forwarded is limited (:mod:`jevtools.serve.fallback`): only read-tier tools unless ``[fallback_llm] tools =
  "all"``, a returned call to a tool that was not forwarded is dropped (``x_jev.dropped_calls``), the model is the
  configuration's, caller parameters pass an allow-list (``max_tokens`` capped), and an upstream error is a 502
  ``fallback_upstream_error`` (a timeout 504 ``fallback_timeout``) that never relays the upstream body. A tool that
  reads a source nobody registered is never forwarded: it is a 400 ``jevtools_bad_tool`` with or without a fallback
  (the LLM cannot honour the source it names), checked before every forwarding path (another tool that does not
  compile, messages that do not parse, a bad ``tool_choice``).
- **Error mapping** without a fallback (§7.2.4, :func:`jevtools.adapters.openai.error_response`): bad tool 400
  ``jevtools_bad_tool``; messages that do not parse 400 ``invalid_messages``; an unsupported ``tool_choice`` 400
  ``jevtools_bad_tool_choice``; a non-object or invalid ``jevtools.context`` 400 ``jevtools_bad_context``; a known
  context field outside ``request_overrides`` 400 ``jevtools_context_not_allowed``; Jev 400/422 → 502
  ``jev_invalid_request``; 401/403 → 502 ``jev_auth`` (never the key); 429 → 429 with ``Retry-After``; a Jev
  answer that does not decode → 502 ``jev_protocol_error``; 5xx/timeout → 503 ``jev_unavailable``. A tool call is
  never produced on an error path.
- ``stream: true`` is answered as server-sent events: one chunk with the whole message, one with the finish reason.
- **Test-double backends**: every answer's ``x_jev`` names the ``backend`` and says whether it is an offline
  ``test_double`` (the LexicalSimulator, a ScriptedBackend). Unless ``dev`` (config ``dev = true`` or
  ``jevtools serve --dev``), a test double never executes a non-read call: the router shows it as a confirm card
  (rule ``P9.<tier>.test_double``), and only the user's click (an option, or a short reply naming one) executes
  the call shown on it; free text the test double reads as a confirmation brings back a card.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from datetime import timedelta
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from jevtools._version import SPEC_VERSION, __version__
from jevtools.adapters._router import ContextOverrideError, merge_context, router_for
from jevtools.adapters.openai import (
    ErrorResponse,
    api_error,
    chat_completion,
    completion_chunks,
    decision_error,
    error_response,
)
from jevtools.adapters.pending import InMemoryPendingStore, PendingStore, adecide_turn
from jevtools.backends.base import Backend, is_test_double
from jevtools.backends.errors import BackendError
from jevtools.canonical import jsonable, sha256_of
from jevtools.confidence import IsotonicCalibrator
from jevtools.context import parse_messages
from jevtools.decision import Decision
from jevtools.errors import CatalogError
from jevtools.fallback import Escalator, Filler, TextLLM
from jevtools.kinds.base import secret_user_fields
from jevtools.plan import parse_tool_choice
from jevtools.policy import RULE_FAIL_CLOSED, RULE_UNSUPPORTED, Outcome, Policy
from jevtools.router import Router
from jevtools.serve.config import ServeConfig, request_sources
from jevtools.serve.fallback import (
    FallbackError,
    UnencodableRequest,
    encode_payload,
    fallback_answer,
    fallback_payload,
    forwarded_tools,
    parse_answer,
)
from jevtools.spec.catalog import XJEV, unregistered_note
from jevtools.spec.models import source_spec_name

FALLBACK = "fallback"
"""``x_jev.outcome`` of an answer produced by ``fallback_llm``."""
FALLBACK_BACKEND = "fallback_llm"
"""``x_jev.backend`` of an answer produced by ``fallback_llm`` (the config section's name, never a Jev backend's)."""
_CAPTURED: ContextVar[list[BackendError] | None] = ContextVar("jevtools_serve_backend_errors", default=None)


# --------------------------------------------------------------------------------------------------------------------
# Backend error capture
# --------------------------------------------------------------------------------------------------------------------


class CapturingBackend:
    """Wraps the Jev backend and records the typed errors of the current request.

    The router fails closed on a backend error (rule P0) and keeps only its text in the trace; the proxy needs the
    exception itself for the error mapping (``Retry-After`` of a 429, the status of a 401/403).
    """

    def __init__(self, inner: Backend) -> None:
        self.inner = inner
        self.model = inner.model
        self.name = inner.name
        self.test_double = is_test_double(inner)

    @staticmethod
    def _record(exc: BackendError) -> None:
        errors = _CAPTURED.get()
        if errors is not None:
            errors.append(exc)

    def decide(self, request: Any) -> Any:
        try:
            return self.inner.decide(request)
        except BackendError as exc:
            self._record(exc)
            raise

    async def adecide(self, request: Any) -> Any:
        try:
            return await self.inner.adecide(request)
        except BackendError as exc:
            self._record(exc)
            raise


# --------------------------------------------------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------------------------------------------------


def _error_json(err: ErrorResponse) -> JSONResponse:
    return JSONResponse(err.body, status_code=err.status, headers=err.headers or None)


class ServeState:
    """Everything the proxy holds: configuration, backend, policy, LLM endpoints, the pending store and the base
    routers (one per distinct set of per-request sources; tool sets are derived from them). ``dev`` replaces the
    configuration's (``None``: keep it)."""

    def __init__(
        self,
        config: ServeConfig,
        *,
        backend: Backend | None = None,
        policy: Policy | None = None,
        store: PendingStore | None = None,
        calibrators: Mapping[str, IsotonicCalibrator] | None = None,
        text_llm: TextLLM | None = None,
        filler: Filler | None = None,
        escalator: Escalator | None = None,
        fallback_transport: httpx.AsyncBaseTransport | None = None,
        dev: bool | None = None,
    ) -> None:
        self.config = config
        self.dev = config.dev if dev is None else dev
        self.backend = CapturingBackend(backend if backend is not None else config.build_backend())
        self.policy = policy if policy is not None else config.build_policy()
        self.store: PendingStore = store if store is not None else InMemoryPendingStore(
            ttl=timedelta(seconds=config.pending_ttl_s))  # fmt: skip
        self.calibrators = dict(calibrators) if calibrators is not None else config.build_calibrators()
        self.text_llm = text_llm if text_llm is not None else config.build_text_llm()
        self.filler = filler if filler is not None else config.build_filler()
        self.escalator = escalator if escalator is not None else config.build_escalator()
        self.feedback = config.build_feedback()
        self.fallback_transport = fallback_transport
        self.sources = config.build_sources()
        self._routers: OrderedDict[str, Router] = OrderedDict()
        self._lock = threading.Lock()

    def base_router(self, extra: Mapping[str, Any] | None = None) -> Router:
        """The base router for a request's sources (configured sources, replaced by the request's of the same
        name), cached by the sources' content."""
        key = sha256_of(jsonable(dict(extra or {})))
        with self._lock:
            router = self._routers.get(key)
            if router is not None:
                self._routers.move_to_end(key)
                return router
        added = request_sources(extra, self.config.sources) if extra else []
        names = {s.name for s in added}
        sources = [s for s in self.sources if s.name not in names] + added
        router = Router([], backend=self.backend, policy=self.policy, context=self.config.build_context(sources),
                        filler=self.filler, escalator=self.escalator, text_llm=self.text_llm,
                        calibrators=self.calibrators, feedback=self.feedback,
                        test_double_cap=not self.dev)  # fmt: skip
        with self._lock:
            router = self._routers.setdefault(key, router)
            while len(self._routers) > max(1, self.config.max_routers):
                self._routers.popitem(last=False)
        return router

    def backend_fields(self) -> dict[str, Any]:
        """``{backend, test_double}``: added to the ``x_jev`` of every answer jevtools produced."""
        return {"backend": self.backend.name, "test_double": self.backend.test_double}

    # -- degradation --------------------------------------------------------------------------------------------

    def wants_escalation(self, decision: Decision) -> bool:
        """The policy would escalate and nothing answered: Jev failure (P0), ``UNSUPPORTED`` (P2) or a diffuse
        tool or slot distribution, unless a configured escalator produced a handoff (text or a proposed call)."""
        if decision.outcome is Outcome.ESCALATE and (decision.content or decision.call is not None):
            return False
        shape = (getattr(decision.trace, "outcome", None) or {}).get("shape")
        return decision.rule in (RULE_FAIL_CLOSED, RULE_UNSUPPORTED) or decision.rule.endswith(".diffuse") \
            or shape == "diffuse"  # fmt: skip

    async def forward(self, body: Mapping[str, Any], *, reason: str, base: Router | None = None) -> dict[str, Any]:
        """Send the request to ``fallback_llm`` (:mod:`jevtools.serve.fallback`: the configured model, the
        forwarded tools, the allow-listed parameters) and return the relayed chat completion, marked
        ``x_jev.outcome = "fallback"`` with the backend fields every answer carries (``backend = "fallback_llm"``,
        ``test_double = false``). ``base`` supplies the sources and sidecar the tools' tiers are inferred with.
        Raises :class:`~jevtools.serve.fallback.FallbackError` (upstream error 502, timeout 504),
        :class:`~jevtools.serve.fallback.UnencodableRequest` (nothing sent) or an :class:`httpx.HTTPError` when the
        endpoint cannot be reached."""
        cfg = self.config.fallback_llm
        assert cfg is not None and cfg.model
        sidecar = base.catalog.sidecar if base is not None else None
        sources = base.catalog.sources if base is not None else ()
        tools = forwarded_tools(body.get("tools"), mode=cfg.tools, sidecar=sidecar, sources=sources)
        payload = fallback_payload(body, model=cfg.model, tools=tools, max_tokens=cfg.max_tokens, options=cfg.options,
                                   max_tokens_param=cfg.max_tokens_param)  # fmt: skip
        content = encode_payload(payload)
        headers = {"Content-Type": "application/json", "Accept": "application/json", **cfg.headers}
        key = cfg.key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            async with httpx.AsyncClient(timeout=cfg.timeout, transport=self.fallback_transport) as client:
                response = await client.post(cfg.url, content=content, headers=headers)
        except httpx.TimeoutException:
            raise FallbackError(504, "fallback_timeout", "fallback_llm did not answer in time") from None
        if not response.is_success:
            raise FallbackError(502, "fallback_upstream_error", f"fallback_llm answered HTTP {response.status_code}")
        doc = parse_answer(response.content)
        marks = {"outcome": FALLBACK, "reason": reason, "backend": FALLBACK_BACKEND, "test_double": False}
        return fallback_answer(doc, names={t["function"]["name"] for t in tools}, x_jev=marks)


# --------------------------------------------------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------------------------------------------------


def _sse(chunks: Sequence[Mapping[str, Any]]) -> StreamingResponse:
    async def events() -> AsyncIterator[str]:
        for chunk in chunks:
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


def _respond(doc: Mapping[str, Any], *, stream: bool, status: int = 200) -> Response:
    if stream and status == 200 and doc.get("choices"):
        head = {"id": doc.get("id") or "chatcmpl-fallback", "created": doc.get("created") or 0,
                "model": doc.get("model"), "system_fingerprint": doc.get("system_fingerprint")}  # fmt: skip
        choice = dict(doc["choices"][0])
        choice.setdefault("finish_reason", "stop")
        return _sse(completion_chunks({**doc, **head, "choices": [choice]}))
    return JSONResponse(dict(doc), status_code=status)


async def _degrade(state: ServeState, body: Mapping[str, Any], err: ErrorResponse | None, *, reason: str,
                   stream: bool, base: Router | None = None) -> Response:  # fmt: skip
    """Forward to ``fallback_llm`` when configured, else return ``err``. An upstream error is a 502
    ``fallback_upstream_error`` (its status named, its body never relayed), a timeout a 504 ``fallback_timeout``; an
    endpoint that cannot be reached returns ``err``, or a 502 ``fallback_unavailable`` naming the exception type; a
    request JSON cannot encode (a ``NaN`` the parser let through) is not sent and returns ``err``, or a 400
    ``fallback_bad_request``."""
    if state.config.fallback_llm is not None:
        try:
            doc = await state.forward(body, reason=reason, base=base)
        except FallbackError as exc:
            return _error_json(api_error(exc.status, "upstream_error", exc.code, exc.message))
        except UnencodableRequest as exc:
            return _error_json(err or api_error(400, "invalid_request_error", "fallback_bad_request", str(exc)))
        except httpx.HTTPError as exc:
            return _error_json(err or api_error(502, "upstream_error", "fallback_unavailable",
                                                f"fallback_llm unreachable ({type(exc).__name__})"))  # fmt: skip
        return _respond(doc, stream=stream)
    assert err is not None
    return _error_json(err)


# --------------------------------------------------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------------------------------------------------


def _state(request: Request) -> ServeState:
    return request.app.state.jevtools  # type: ignore[no-any-return]


async def chat_completions(request: Request) -> Response:
    """``POST /v1/chat/completions``."""
    state = _state(request)
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        # A browser page can send a cross-origin "simple" POST (text/plain, form data) without a CORS preflight; only
        # JSON bodies are served, so such a request can never trigger Jev calls on a local proxy.
        return _error_json(api_error(415, "invalid_request_error", "unsupported_media_type",
                                     "the request body must be application/json"))  # fmt: skip
    try:
        body = await request.json()
    except ValueError:
        return _error_json(api_error(400, "invalid_request_error", "invalid_json", "the request body is not JSON"))
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
        return _error_json(api_error(400, "invalid_request_error", "missing_messages", "`messages` must be a "
                                  "non-empty list"))  # fmt: skip
    extras = body.get("jevtools") or {}
    if not isinstance(extras, Mapping):
        return _error_json(
            api_error(400, "invalid_request_error", "jevtools_bad_extra", "`jevtools` must be an object")
        )
    stream = bool(body.get("stream"))
    try:
        base = state.base_router(extras.get("sources"))
    except (ValueError, TypeError) as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_sources", str(exc)))
    # Every degrade path below comes after the source check: a tool that declares a source nobody registered is never
    # forwarded (the fallback LLM cannot honour the source, and its tool call would come back unchecked), however
    # else the request is broken (another tool that does not compile, messages, tool_choice).
    try:
        router = router_for(base, body.get("tools") or None)
    except Exception as exc:  # noqa: BLE001 - any failure to compile the request's tools is a bad tool
        unregistered = _unregistered_raw_sources(body.get("tools"), base.context.sources)
        if unregistered is not None:
            return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_tool",
                                         f"{unregistered}; the tools do not compile either: {type(exc).__name__}: "
                                         f"{str(exc)[:300]}"))  # fmt: skip
        err = error_response(exc)
        if err.status != 400:
            err = api_error(400, "invalid_request_error", "jevtools_bad_tool", f"{type(exc).__name__}: {exc}")
        return await _degrade(state, body, err, reason="bad_tool", stream=stream, base=base)
    try:
        ctx = merge_context(router.context, extras.get("context"), allowed=state.config.request_overrides)
    except ContextOverrideError as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_context_not_allowed",
                                     f"{exc} (jevtools.toml request_overrides)"))  # fmt: skip
    except (ValueError, TypeError) as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_context", str(exc)))
    withheld = _withheld_profile_reads(router, extras.get("context"), state.config.request_user_fields)
    if withheld is not None:
        # Never forwarded either: the message is the request's fault, and a fallback would hide it.
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_tool", withheld))
    try:
        router.catalog.check_sources((ctx or router.context).sources)
    except CatalogError as exc:
        return _error_json(error_response(exc))
    bad = _bad_input(router, body)
    if bad is not None:
        return await _degrade(state, body, bad, reason="bad_request", stream=stream, base=base)
    tool_choice = body.get("tool_choice") or "auto"
    captured: list[BackendError] = []
    token = _CAPTURED.set(captured)
    try:
        decision = await adecide_turn(
            router, body["messages"], context=ctx, tool_choice=tool_choice,
            parallel_tool_calls=bool(body.get("parallel_tool_calls")), store=state.store,
            pending_id=extras.get("pending_id"),
        )  # fmt: skip
    except CatalogError as exc:
        # A source a tool reads is not registered (Router.check_sources). Never forwarded: the fallback LLM cannot
        # honour the declared source, and its tool call would come back unchecked where jevtools made none.
        return _error_json(error_response(exc))
    except Exception as exc:  # noqa: BLE001 - mapped to an OpenAI error (or forwarded)
        return await _degrade(state, body, error_response(exc), reason="error", stream=stream, base=base)
    finally:
        _CAPTURED.reset(token)
    if state.wants_escalation(decision):
        failure: ErrorResponse | None = None
        if decision.rule == RULE_FAIL_CLOSED:
            failure = error_response(captured[0]) if captured else decision_error(decision)
        if state.config.fallback_llm is not None:
            return await _degrade(state, body, failure, reason=_reason(decision), stream=stream, base=base)
        if failure is not None:
            return _error_json(failure)
    doc = chat_completion(decision, model=str(body.get("model") or state.config.model_name))
    for choice in doc.get("choices") or []:
        choice["message"].setdefault("x_jev", {}).update(state.backend_fields())
    return _respond(doc, stream=stream)


def _declared_sources(tools: Any) -> list[tuple[str, str]]:
    """``(tool, source name)`` of every source an ``x-jev`` block of the raw request ``tools`` declares, read from
    the JSON rather than a catalog (used when the tools do not compile): inline ``x-jev`` at any depth (nested
    ``properties``, list ``items``, combinators, a tool's own), MCP ``_meta["x-jev"]`` and its ``properties``; a
    source object counts by :func:`~jevtools.spec.models.source_spec_name`. Once per tool and name, in order."""
    out: list[tuple[str, str]] = []
    for i, tool in enumerate(tools if isinstance(tools, list) else []):
        function = tool.get("function") if isinstance(tool, Mapping) else None
        named = function if isinstance(function, Mapping) else tool if isinstance(tool, Mapping) else {}
        label = str(named.get("name") or f"tools[{i}]")
        stack: list[tuple[Any, bool]] = [(tool, False)]  # (node, node is an x-jev block); iterative: no depth limit
        while stack:
            node, is_xjev = stack.pop()
            if isinstance(node, list):
                stack.extend((item, False) for item in reversed(node))
                continue
            if not isinstance(node, Mapping):
                continue
            if is_xjev:
                spec = node.get("source")
                for entry in spec if isinstance(spec, list) else [spec] if spec is not None else []:
                    name = source_spec_name(entry)
                    if name is not None and (label, name) not in out:
                        out.append((label, name))
                props = node.get("properties")  # MCP _meta form: {"properties": {"<path key>": {x-jev keys}}}
                if isinstance(props, Mapping):
                    stack.extend((sub, True) for sub in reversed(list(props.values())))
            for key, value in reversed(list(node.items())):
                stack.append((value, key == XJEV))
    return out


def _unregistered_raw_sources(tools: Any, registered: Mapping[str, Any]) -> str | None:
    """The ``jevtools_bad_tool`` message for sources the raw ``tools`` declare that are not among ``registered``
    (the request's effective sources), or ``None`` when every declared source is registered."""
    names = sorted(registered)
    missing = [(tool, name) for tool, name in _declared_sources(tools) if name not in registered]
    if not missing:
        return None
    parts = [f"{tool}: x-jev.{unregistered_note(name, names)}" for tool, name in missing]
    return "; ".join(parts) + f"; registered sources: {', '.join(repr(n) for n in names) or 'none'}"


def _withheld_profile_reads(router: Router, override: Any, readable: Collection[str]) -> str | None:
    """The ``jevtools_bad_tool`` message for ``[context].user`` fields the request's tools bind through
    ``default_from: user.<field>`` although the operator withholds them: neither in the Jev state (shareable, not
    secret) nor in ``request_user_fields``. The call comes back to the client, so binding such a field would hand
    it the operator's profile. ``None`` when every read is allowed, and always for a request that sends its own
    ``user`` (its tools then read only that)."""
    if isinstance(override, Mapping) and "user" in override:
        return None
    base = router.context
    allowed = set(base.user_state(exclude=secret_user_fields(router.catalog, base))) | set(readable)
    refused: dict[str, list[str]] = {}
    for tool in router.catalog:
        if "user" in tool.slot_names:  # ``user.<attr>`` names a sibling slot there (resolve_default)
            continue
        for top in tool.slots:
            for slot in top.walk():
                head, _, rest = (slot.default_from or "").partition(".")
                if head != "user":
                    continue
                field = rest.split(".", 1)[0]
                if field and field in base.user and field not in allowed:
                    refused.setdefault(tool.name, []).append(field)
                elif not field and any(k not in allowed for k in base.user):
                    refused.setdefault(tool.name, []).append("user")  # the whole profile
    if not refused:
        return None
    parts = [f"{name}: default_from reads profile field(s) {sorted(set(fields))}" for name, fields in refused.items()]
    return f"{'; '.join(parts)}, which the operator withholds from requests (jevtools.toml request_user_fields)"


def _bad_input(router: Router, body: Mapping[str, Any]) -> ErrorResponse | None:
    """The 400 for request input jevtools cannot serve, checked before any Jev call: messages that do not parse
    (a non-object message, an unknown role such as the legacy ``function``) or an unsupported ``tool_choice``."""
    try:
        parse_messages(body["messages"])
    except (ValueError, TypeError, AttributeError) as exc:
        return api_error(400, "invalid_request_error", "invalid_messages", f"`messages`: {type(exc).__name__}: "
                         f"{str(exc)[:300]}")  # fmt: skip
    try:
        parse_tool_choice(body.get("tool_choice") or "auto", router.catalog)
    except (ValueError, TypeError) as exc:
        return api_error(400, "invalid_request_error", "jevtools_bad_tool_choice", str(exc)[:300])
    return None


def _reason(decision: Decision) -> str:
    if decision.rule == RULE_FAIL_CLOSED:
        return "jev_unavailable"
    if decision.rule == RULE_UNSUPPORTED:
        return "unsupported"
    return "escalate"


async def models(request: Request) -> Response:
    """``GET /v1/models``: the configured model name."""
    name = _state(request).config.model_name
    return JSONResponse({"object": "list", "data": [{"id": name, "object": "model", "created": 0,
                                                     "owned_by": "jevtools"}]})  # fmt: skip


async def healthz(request: Request) -> Response:
    """``GET /healthz``: liveness plus what answers (backend, model, policy)."""
    state = _state(request)
    return JSONResponse({"status": "ok", "version": __version__, "spec": SPEC_VERSION, "backend": state.backend.name,
                         "model": state.backend.model, "test_double": state.backend.test_double, "dev": state.dev,
                         "policy": state.policy.version,
                         "fallback": state.config.fallback_llm is not None})  # fmt: skip


def create_app(
    config: ServeConfig | str | os.PathLike[str] | Mapping[str, Any] | None = None,
    *,
    backend: Backend | None = None,
    policy: Policy | None = None,
    store: PendingStore | None = None,
    calibrators: Mapping[str, IsotonicCalibrator] | None = None,
    text_llm: TextLLM | None = None,
    filler: Filler | None = None,
    escalator: Escalator | None = None,
    fallback_transport: httpx.AsyncBaseTransport | None = None,
    dev: bool | None = None,
) -> Starlette:
    """The proxy as a Starlette ASGI app.

    ``config`` is a :class:`ServeConfig`, a path to ``jevtools.toml`` or a mapping; keyword arguments replace what
    the configuration would build (tests pass a ``ScriptedBackend``; ``fallback_transport`` replaces the network of
    ``fallback_llm`` calls, e.g. an ``httpx.MockTransport``; ``dev`` the configuration's ``dev``).
    """
    if config is None:
        cfg = ServeConfig()
    elif isinstance(config, ServeConfig):
        cfg = config
    elif isinstance(config, Mapping):
        cfg = ServeConfig.from_dict(config)
    else:
        cfg = ServeConfig.from_toml(config)
    app = Starlette(routes=[
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/models", models, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
    ])  # fmt: skip
    app.state.jevtools = ServeState(cfg, backend=backend, policy=policy, store=store, calibrators=calibrators,
                                    text_llm=text_llm, filler=filler, escalator=escalator,
                                    fallback_transport=fallback_transport, dev=dev)  # fmt: skip
    return app


def run(
    config: ServeConfig | str | os.PathLike[str] | Mapping[str, Any] | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    dev: bool | None = None,
    *,
    on_ready: Callable[[], None] | None = None,
    **uvicorn_options: Any,
) -> None:
    """Serve the proxy with uvicorn (what ``jevtools serve --config … --host … --port … [--dev]`` calls); ``config``
    is what :func:`create_app` takes (a ``jevtools.toml`` path, a :class:`ServeConfig`, a mapping or ``None``);
    ``dev`` replaces the configuration's. The app (and its backend) is built first, so a missing key raises
    :class:`~jevtools.backends.errors.BackendConfigError` before ``on_ready`` runs and before uvicorn starts."""
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError("jevtools serve needs the `serve` extra: pip install 'jevtools[serve]'") from exc
    app = create_app(config, dev=dev)
    state: ServeState = app.state.jevtools
    if state.backend.test_double:
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: the backend %r is an offline test double, not Jev; %s", state.backend.name,
            "dev mode: it may execute non-read calls" if state.dev else "non-read calls are capped at confirm "
            "(rule P9.<tier>.test_double; set dev = true or pass --dev to lift this)")  # fmt: skip
    if state.config.fallback_llm is not None and state.config.fallback_llm.tools == "all":
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: [fallback_llm] tools = \"all\": write and critical tools are forwarded to the fallback "
            "LLM and its calls to them are relayed unchecked by Jev")  # fmt: skip
    if on_ready is not None:
        on_ready()
    uvicorn.run(app, host=host, port=port, **uvicorn_options)


__all__ = [
    "FALLBACK",
    "FALLBACK_BACKEND",
    "CapturingBackend",
    "InMemoryPendingStore",
    "PendingStore",
    "ServeState",
    "chat_completions",
    "create_app",
    "healthz",
    "models",
    "run",
]
