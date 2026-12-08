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
  resume round). A card resumes once: the reply that resumes it (a click, a cancel, free text) claims it and deletes
  it under both keys before the resume runs, whichever key found it, together with a twin card of the same
  conversation asked twice; a twin whose request was still waiting on Jev then is not stored, so a retried reply is a
  fresh turn. Cards of one call are linked, so answering one consumes the others. Workers sharing a ``store`` get
  all of this across processes when the store defines ``atomic()``
  (:class:`~jevtools.adapters.pending.SharedPendingStore`, e.g.
  :class:`~jevtools.adapters.pending_sqlite.SqlitePendingStore` on one host); the routers keep their spent ids and
  resume claims in it too. A miss (expiry, restart, another worker, a consumed card) compiles a fresh turn, which is
  still correct at the cost of one round.
- **Graceful degradation**: with ``fallback_llm`` configured, a request jevtools cannot serve — a bad tool schema,
  Jev failure (P0), or a decision the policy would escalate while no escalator is configured (``UNSUPPORTED``, a
  diffuse tool or slot) — is forwarded to it with ``x-jev`` stripped; the answer is marked
  ``x_jev.outcome = "fallback"``, ``x_jev.backend = "fallback_llm"``, ``x_jev.test_double = false``. What is
  forwarded is limited (:mod:`jevtools.serve.fallback`): only read-tier tools unless ``[fallback_llm] tools =
  "all"``, a returned call to a tool that was not forwarded is dropped (``x_jev.dropped_calls``), the model is the
  configuration's, caller parameters pass an allow-list (``max_tokens`` capped), and an upstream error is a 502
  ``fallback_upstream_error`` (a timeout 504 ``fallback_timeout``) that never relays the upstream body. A request
  whose error is its own is never forwarded, with or without a fallback (§7.2.4 error mapping, "never"): what the
  front door, the body checks and ``[serve.limits]`` reject, request sources that do not build
  (``jevtools_bad_sources``), a context outside ``request_overrides`` (``jevtools_context_not_allowed``) or invalid
  (``jevtools_bad_context``), a tool whose ``default_from`` reads a withheld profile field, and a tool that reads a
  source nobody registered (both 400 ``jevtools_bad_tool``). The LLM cannot honour a source it names, so the source
  check comes before every forwarding path (another tool that does not compile, messages that do not parse, a bad
  ``tool_choice``).
- **Error mapping** without a fallback (§7.2.4, :func:`jevtools.adapters.openai.error_response`): bad tool 400
  ``jevtools_bad_tool``; messages that do not parse 400 ``invalid_messages``; an unsupported ``tool_choice`` 400
  ``jevtools_bad_tool_choice``; a non-object or invalid ``jevtools.context`` 400 ``jevtools_bad_context``; a known
  context field outside ``request_overrides`` 400 ``jevtools_context_not_allowed``; Jev 400/422 → 502
  ``jev_invalid_request``; 401/403 → 502 ``jev_auth`` (never the key); 429 → 429 with ``Retry-After``; a Jev
  answer that does not decode → 502 ``jev_protocol_error``; 5xx/timeout → 503 ``jev_unavailable``. A tool call is
  never produced on an error path.
- **Front door** (:class:`FrontDoor`, before every route): a ``Host`` outside ``localhost``, ``127.0.0.1``,
  ``[::1]``, the bind host and ``[serve] allowed_hosts`` is a 400 ``invalid_host`` (DNS rebinding). With bearer
  tokens (``JEVTOOLS_SERVE_TOKENS`` or ``[serve.auth] tokens_env``; never in the TOML), every path but ``/healthz``
  needs ``Authorization: Bearer <token>`` (401 ``invalid_api_key``), and the token's name is the principal mixed
  into the pending scope: another client never resumes a card, by prefix or by ``pending_id``. ``[serve.limits]``:
  body bytes (413, enforced while reading), messages, tools, request sources and their rows counted together
  (413; built in a worker thread), requests in flight (429 ``server_busy``). :func:`run` refuses a non-loopback
  bind without tokens unless ``insecure_no_auth``.
- ``stream: true`` is answered as server-sent events: one chunk with the whole message, one with the finish reason.
- **Test-double backends**: every answer's ``x_jev`` names the ``backend`` and says whether it is an offline
  ``test_double`` (the LexicalSimulator, a ScriptedBackend). Unless ``dev`` (config ``dev = true`` or
  ``jevtools serve --dev``), a test double never executes a non-read call: the router shows it as a confirm card
  (rule ``P9.<tier>.test_double``), and only the user's click (an option, or a short reply naming one) executes
  the call shown on it; free text the test double reads as a confirmation brings back a card.
- **Records**: with ``[serve.traces]`` every decision's trace (each ``Router.check`` of a fallback call too) is
  stored before the answer leaves, signed with the key ``[serve] trace_key_env`` names (a key of its own: refused at
  startup when the id key, the feedback key or a token equals it or either is a prefix of the other); a store that
  fails answers 503
  ``trace_store_unavailable``, never forwarded, and drops a fallback call it could not check. Every chat completion
  request and every front-door refusal writes one decision-log line (``[serve.log]``,
  :mod:`jevtools.serve.records`), named by the ``x-request-id`` every answer carries.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterable, AsyncIterator, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

import anyio.to_thread
import httpx
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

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
from jevtools.adapters.pending import InMemoryPendingStore, PendingStore, adecide_turn, pending_scope
from jevtools.backends.base import Backend, is_test_double
from jevtools.backends.errors import BackendError, BackendFault
from jevtools.canonical import jsonable, sha256_of
from jevtools.confidence import IsotonicCalibrator
from jevtools.context import Context, parse_messages
from jevtools.decision import Decision
from jevtools.errors import CatalogError, ConfigError, TraceStoreError
from jevtools.fallback import Escalator, Filler, TextLLM
from jevtools.feedback import FeedbackLog, FeedbackRecord, Label
from jevtools.kinds.base import secret_user_fields
from jevtools.plan import parse_tool_choice
from jevtools.policy import RULE_FAIL_CLOSED, RULE_UNSUPPORTED, Outcome, Policy, Tier
from jevtools.redact import Redactor, holds_marker, redact_value, secret_pattern
from jevtools.router import RULE_CHECK_SECRET, Router
from jevtools.serve.config import (
    LOOPBACK_HOSTS,
    LimitsConfig,
    ServeConfig,
    ServeConfigError,
    distinct_trace_key,
    host_name,
    is_loopback_host,
    parse_tokens,
    request_sources,
)
from jevtools.serve.fallback import (
    FallbackError,
    UnencodableRequest,
    checked_answer,
    encode_payload,
    fallback_answer,
    fallback_payload,
    parse_answer,
    relayed_calls,
    single_calls,
    tiered_tools,
)
from jevtools.serve.records import (
    _ENTRY,
    REQUEST_ID_HEADER,
    DecisionLog,
    LogEntry,
    ServedTraceStore,
    Sink,
    backend_failure,
    check_record,
    current_entry,
    decision_record,
    failed_record,
)
from jevtools.spec.catalog import XJEV, unregistered_note
from jevtools.spec.models import source_spec_name
from jevtools.trace_store import DirectoryTraceStore, TraceStore, TraceStoreUnsafe

FALLBACK = "fallback"
"""``x_jev.outcome`` of an answer produced by ``fallback_llm``."""
FALLBACK_BACKEND = "fallback_llm"
"""``x_jev.backend`` of an answer produced by ``fallback_llm`` (the config section's name, never a Jev backend's)."""
_CAPTURED: ContextVar[list[BackendError] | None] = ContextVar("jevtools_serve_backend_errors", default=None)
_PRINCIPAL: ContextVar[str | None] = ContextVar("jevtools_serve_principal", default=None)
"""The principal of the request being served (the bearer token's name; ``None`` without tokens)."""


class ServedFeedbackLog(FeedbackLog):
    """The proxy's ``feedback_log``: the router logs the verdict on a confirm card it served when the card is resumed
    (the proxy writes every row itself; no endpoint takes rows from clients), and each row records the principal of
    the request that answered it, signed with the host's feedback key when ``[serve] feedback_key_env`` names one
    (DECISIONS "§11.3 feedback rows are signed by the host")."""

    def add(self, decision: Decision, label: Label, *, at: datetime | None = None,
            principal: str | None = None) -> FeedbackRecord | None:  # fmt: skip
        return super().add(decision, label, at=at, principal=principal if principal is not None else _PRINCIPAL.get())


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
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised for the router (which fails closed)
            self._record(exc if isinstance(exc, BackendError) else BackendFault.of(exc))
            raise

    async def adecide(self, request: Any) -> Any:
        try:
            return await self.inner.adecide(request)
        except Exception as exc:  # noqa: BLE001 - as in decide
            self._record(exc if isinstance(exc, BackendError) else BackendFault.of(exc))
            raise


# --------------------------------------------------------------------------------------------------------------------
# The front door: Host allow-list, bearer tokens, limits
# --------------------------------------------------------------------------------------------------------------------

PRINCIPAL_SCOPE_KEY = "jevtools.principal"
"""ASGI scope key holding the authenticated principal (the bearer token's name; ``None`` without auth)."""
OPEN_PATHS = frozenset({"/healthz"})
"""Paths served without a token when auth is on (``/healthz`` then reports only ``{"status": "ok"}``)."""


class BearerAuth:
    """The configured bearer tokens. :meth:`principal` compares the presented token with every configured one in
    constant time (SHA-256 digests through :func:`hmac.compare_digest`, no early exit) and returns its name."""

    def __init__(self, tokens: Iterable[tuple[str, str]]) -> None:
        self._entries = [(name, hashlib.sha256(token.encode("utf-8")).digest()) for name, token in tokens]
        if not self._entries:
            raise ConfigError("BearerAuth needs at least one token")

    @property
    def principals(self) -> list[str]:
        """The configured names, in order, once each."""
        return list(dict.fromkeys(name for name, _ in self._entries))

    def principal(self, authorization: str | None) -> str | None:
        """The name of the token in an ``Authorization: Bearer <token>`` header, or ``None``."""
        scheme, _, token = (authorization or "").strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        found: str | None = None
        for name, expected in self._entries:
            if hmac.compare_digest(expected, digest) and found is None:
                found = name
        return found


class Gate:
    """The per-process bound on chat completions in flight (``[serve.limits] max_concurrency``). Saturated, a request
    is refused at once (429) rather than queued: OpenAI SDKs retry a 429 with backoff, and a queue would hold read
    bodies and open connections while hiding the overload. Thread-safe, bound to no event loop."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0
        self._lock = threading.Lock()

    def enter(self) -> bool:
        """Take a slot; ``False`` when all are taken."""
        with self._lock:
            if self.active >= self.limit:
                return False
            self.active += 1
            return True

    def leave(self) -> None:
        """Give a slot back."""
        with self._lock:
            self.active = max(0, self.active - 1)


def allowed_hosts(configured: Iterable[str], bind_host: str | None = None) -> frozenset[str] | None:
    """The normalized Host names the proxy answers: :data:`LOOPBACK_HOSTS`, the bind host (unless a wildcard
    address) and ``configured`` (``[serve] allowed_hosts``); ``None`` (any Host) when ``configured`` holds ``"*"``."""
    names = [h.strip() for h in configured]
    if "*" in names:
        return None
    extra = [bind_host] if bind_host and host_name(bind_host) not in ("0.0.0.0", "[::]", "") else []
    return frozenset(host_name(h) for h in (*LOOPBACK_HOSTS, *extra, *names) if host_name(h))


class FrontDoor:
    """ASGI middleware run before every route: a request whose ``Host`` is not allowed is a 400 ``invalid_host``
    (DNS rebinding: a page on an attacker's name that resolves to 127.0.0.1 still sends its own name as Host); with
    tokens configured, every path except :data:`OPEN_PATHS` needs a valid bearer token (else 401
    ``invalid_api_key``, the same answer for a missing and a wrong token). The token's name goes into the scope under
    :data:`PRINCIPAL_SCOPE_KEY`.

    With a ``log`` (:class:`~jevtools.serve.records.DecisionLog`), every HTTP response carries ``x-request-id``, and
    each chat completion request (the route handler marks it) and each refusal here writes one line. An exception out
    of the app before a response started is answered here (500 ``jevtools_internal``, with ``x-request-id``), logged
    and re-raised to the server."""

    def __init__(self, app: ASGIApp, *, hosts: frozenset[str] | None, auth: BearerAuth | None,
                 log: DecisionLog | None = None) -> None:  # fmt: skip
        self.app = app
        self.hosts = hosts
        self.auth = auth
        self.log = log
        self._refused_logged = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.log is None:
            await self._serve(scope, receive, send, None)
            return
        log = self.log
        entry = log.start(scope)
        token = _ENTRY.set(entry)
        started = False
        header = (REQUEST_ID_HEADER.encode("latin-1"), entry.request_id.encode("latin-1"))

        async def sending(message: Any) -> None:
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
                entry.status = int(message.get("status") or 0) or None
                message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        try:
            await self._serve(scope, receive, sending, entry)
        except Exception as exc:
            entry.error = {"type": type(exc).__name__}
            entry.event = "error"
            if not started:
                await _error_json(api_error(500, "server_error", "jevtools_internal", "internal error"))(
                    scope, receive, sending)  # fmt: skip
            raise
        finally:
            _ENTRY.reset(token)
            entry.finished = time.monotonic()
            if entry.status is None:
                entry.status = 500
            if entry.chat or entry.event == "refused":
                log.emit(entry)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, entry: LogEntry | None) -> None:
        headers = Headers(scope=scope)
        if self.hosts is not None:
            host = headers.getlist("host")
            if len(host) != 1 or host_name(host[0]) not in self.hosts:
                self._log_refused(host)
                if entry is not None:
                    entry.event = "refused"
                err = api_error(400, "invalid_request_error", "invalid_host", "the Host header is not allowed")
                await _error_json(err)(scope, receive, send)
                return
        principal: str | None = None
        if self.auth is not None:
            authorization = headers.getlist("authorization")
            principal = self.auth.principal(authorization[0]) if len(authorization) == 1 else None
            if principal is None and scope.get("path") not in OPEN_PATHS:
                if entry is not None:
                    entry.event = "refused"
                    entry.auth = _auth_failure(authorization)
                # No word may follow "bearer" in this text: api_error's redaction masks it as a credential.
                err = api_error(401, "invalid_request_error", "invalid_api_key",
                                "a valid token is required in the Authorization header (scheme Bearer)",
                                {"WWW-Authenticate": "Bearer"})  # fmt: skip
                await _error_json(err)(scope, receive, send)
                return
        if entry is not None and self.log is not None:
            entry.principal = self.log.label(principal)
        scope[PRINCIPAL_SCOPE_KEY] = principal
        await self.app(scope, receive, send)

    def _log_refused(self, host: Sequence[str]) -> None:
        """Say once per app why a Host was refused: an app served by the caller's own server (``create_app``
        under uvicorn or gunicorn) answers only the loopback names until ``[serve] allowed_hosts`` lists more."""
        if self._refused_logged:
            return
        self._refused_logged = True
        shown = ", ".join(repr(h[:100]) for h in host) if host else "none"
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: refused Host %s (400 invalid_host; logged once): accepted are %s; list the names clients "
            "use in [serve] allowed_hosts", shown, ", ".join(sorted(self.hosts or ())))  # fmt: skip


def _auth_failure(authorization: Sequence[str]) -> str:
    """Why a token was refused, as a line says it: ``missing`` (no header), ``malformed`` (several headers or another
    scheme than Bearer) or ``invalid``. Never the token, its length or a prefix."""
    if not authorization:
        return "missing"
    scheme, _, token = authorization[0].strip().partition(" ")
    if len(authorization) > 1 or scheme.lower() != "bearer" or not token.strip():
        return "malformed"
    return "invalid"


async def read_capped(chunks: AsyncIterable[bytes], limit: int, *, declared: str | None) -> bytes | None:
    """The request body, or ``None`` when it is larger than ``limit`` bytes: refused unread when ``Content-Length``
    (``declared``) says so, else as soon as the chunks read so far pass the limit (the rest is never read)."""
    if declared is not None and declared.strip().isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in chunks:
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


def _nested_items(values: Iterable[Any]) -> int:
    """Every list item and mapping entry inside ``values``, at any depth (iterative: no recursion limit)."""
    count = 0
    stack = list(values)
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            count += len(node)
            stack.extend(node)
        elif isinstance(node, Mapping):
            count += len(node)
            stack.extend(node.values())
    return count


def _row_items(rows: list[Any]) -> int:
    """A list of rows: one item per row, plus every list item and mapping entry inside a row's values (a row's own
    fields are the row; a list of 150,000 aliases in one row is 150,000 items)."""
    return len(rows) + sum(_nested_items(row.values() if isinstance(row, Mapping) else [row]) for row in rows)


def _source_items(value: Any) -> int:
    """The list items one request-supplied source carries: a bare list's rows, or every list of a spec (``rows``,
    ``paths``, ``match``, ``provides``, ``attrs``, ``list_fields``) plus each ``synonyms`` word and its synonyms,
    and in both every list item and mapping entry inside a row. Whatever a spec's validation later keeps or drops,
    the items were sent, parsed and may be built."""
    if isinstance(value, list):
        return _row_items(value)
    if not isinstance(value, Mapping):
        return 0
    count = 0
    for field in value.values():
        if isinstance(field, list):
            count += _row_items(field)
        elif isinstance(field, Mapping):
            count += _nested_items([field])
    return count


def _over_limit(body: Mapping[str, Any], extras: Mapping[str, Any], limits: LimitsConfig) -> ErrorResponse | None:
    """The 413 for a request beyond ``[serve.limits]``: messages (``jevtools.context.observations`` count with
    them), tools, the number of request-supplied sources and their rows (every list item of every request source,
    rows' own lists included, counted together: splitting rows over many sources or moving them into ``paths``,
    ``synonyms`` or a row's list values does not get past the limit)."""
    if len(body["messages"]) > limits.max_messages:
        return api_error(413, "invalid_request_error", "too_many_messages",
                         f"`messages` holds more than {limits.max_messages} messages")  # fmt: skip
    context = extras.get("context")
    observations = context.get("observations") if isinstance(context, Mapping) else None
    if isinstance(observations, list) and len(body["messages"]) + len(observations) > limits.max_messages:
        # request observations are tool results, as ``role: tool`` messages are: each is parsed and planned over
        return api_error(413, "invalid_request_error", "too_many_observations", "`messages` and `jevtools.context."
                         f"observations` hold more than {limits.max_messages} items together")  # fmt: skip
    tools = body.get("tools")
    if isinstance(tools, list) and len(tools) > limits.max_tools:
        return api_error(413, "invalid_request_error", "too_many_tools", f"`tools` holds more than {limits.max_tools} "
                         "tools")  # fmt: skip
    sources = extras.get("sources")
    if not isinstance(sources, Mapping):
        return None
    if len(sources) > limits.max_request_sources:
        return api_error(413, "invalid_request_error", "too_many_sources",
                         f"`jevtools.sources` names more than {limits.max_request_sources} sources")  # fmt: skip
    if sum(_source_items(value) for value in sources.values()) > limits.max_source_rows:
        return api_error(413, "invalid_request_error", "too_many_source_rows",
                         f"`jevtools.sources` hold more than {limits.max_source_rows} rows in all")  # fmt: skip
    return None


# --------------------------------------------------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------------------------------------------------


def _error_json(err: ErrorResponse) -> JSONResponse:
    entry = current_entry()
    if entry is not None:
        entry.code = err.code
    return JSONResponse(err.body, status_code=err.status, headers=err.headers or None)


class ServeState:
    """Everything the proxy holds: configuration, backend, policy, LLM endpoints, the pending store, the base
    routers (one per distinct set of per-request sources; tool sets are derived from them), the bearer tokens
    (``auth``, ``None`` without tokens) and the concurrency :class:`Gate`. ``dev`` replaces the configuration's
    (``None``: keep it); ``tokens`` replaces the configured tokens (``None``: read ``[serve.auth]``'s variable)."""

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
        tokens: Iterable[tuple[str, str]] | None = None,
        trace_store: TraceStore | None = None,
        decision_log: Sink | None = None,
    ) -> None:
        self.config = config
        self.dev = config.dev if dev is None else dev
        loaded = list(tokens) if tokens is not None else config.serve.auth.load_tokens()
        self.auth = BearerAuth(loaded) if loaded else None
        self.id_key = config.serve.load_id_key()  # None: a per-process key (each worker's ids of secrets differ)
        self.trace_key = config.serve.load_trace_key()
        """The key every stored trace is signed with (``[serve] trace_key_env``; ``None``: traces are unsigned)."""
        # the feedback key is loaded (and an unset or short one refused) only for a feedback log, as in 0.4.0; without
        # one, a trace key is still compared with the key the variable holds, if it holds one
        feedback_key = config.serve.load_feedback_key() if config.feedback_log else None
        unused: str | None = None
        if not config.feedback_log and self.trace_key:
            with contextlib.suppress(ServeConfigError):
                unused = config.serve.load_feedback_key()
        distinct_trace_key(self.trace_key, {"id key": self.id_key, "feedback key": feedback_key or unused},
                           [token for _, token in loaded])  # fmt: skip
        inner = trace_store if trace_store is not None else config.build_trace_store()
        if isinstance(inner, DirectoryTraceStore):
            try:
                for warning in inner.check(create=True):
                    logging.getLogger("jevtools.serve").warning("jevtools serve: [serve.traces] %s", warning)
            except TraceStoreUnsafe as exc:
                raise ServeConfigError(f"[serve.traces] path: {exc}") from None
        self.traces: ServedTraceStore | None = ServedTraceStore(inner) if inner is not None else None
        """The trace store every decision is recorded in before it is answered (``None``: none configured)."""
        self.log = DecisionLog(decision_log if decision_log is not None else config.decision_sink(),
                               principal=config.serve.log.principal, tokens=[t for _, t in loaded])  # fmt: skip
        """The decision log (``[serve.log]``; :mod:`jevtools.serve.records`)."""
        self.gate = Gate(config.serve.limits.max_concurrency)
        self.backend = CapturingBackend(backend if backend is not None else config.build_backend())
        self.policy = policy if policy is not None else config.build_policy()
        self.store: PendingStore = store if store is not None else InMemoryPendingStore(
            ttl=timedelta(seconds=config.pending_ttl_s))  # fmt: skip
        self.calibrators = dict(calibrators) if calibrators is not None else config.build_calibrators()
        self.text_llm = text_llm if text_llm is not None else config.build_text_llm()
        self.filler = filler if filler is not None else config.build_filler()
        self.escalator = escalator if escalator is not None else config.build_escalator()
        self.feedback = ServedFeedbackLog(config.resolve(config.feedback_log), key=feedback_key) \
            if config.feedback_log else None  # fmt: skip
        self.fallback_transport = fallback_transport
        self.sources = config.build_sources()
        self._routers: OrderedDict[str, Router] = OrderedDict()
        self._lock = threading.Lock()

    def base_router(self, extra: Mapping[str, Any] | None = None) -> Router:
        """The base router for a request's sources (configured sources, replaced by the request's of the same
        name), cached by the sources' content. Raises :class:`TypeError` when ``extra`` is not a mapping."""
        if extra is not None and not isinstance(extra, Mapping):
            raise TypeError(f"request sources must be an object (name → rows or spec), not {type(extra).__name__}")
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
                        test_double_cap=not self.dev, id_key=self.id_key, pending_store=self.store,
                        trace_store=self.traces, trace_key=self.trace_key)  # fmt: skip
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

    async def forward(self, body: Mapping[str, Any], *, reason: str, base: Router | None = None,
                      redact: Redactor | None = None, router: Router | None = None,
                      context: Context | None = None) -> dict[str, Any]:  # fmt: skip
        """Send the request to ``fallback_llm`` (:mod:`jevtools.serve.fallback`: the configured model, the
        forwarded tools, the allow-listed parameters) and return the relayed chat completion, marked
        ``x_jev.outcome = "fallback"`` with the backend fields every answer carries (``backend = "fallback_llm"``,
        ``test_double = false``). ``base`` supplies the sources and sidecar the tools' tiers are inferred with (the
        tools are compiled in a worker thread, off the event loop). ``redact``: the outward view the messages are
        forwarded in (the history's tool calls redacted, every profile secret the marker;
        :func:`~jevtools.serve.fallback.fallback_payload`); a marker the model copied into its answer is restored
        first (:func:`_restored_answer`). With ``tools = "all"``, a returned call to a tool that is not read-tier is
        then relayed only when ``router.check`` (``router``: the request's compiled router, with the request's
        ``context``) executes it as restored, the call the requester would run (:meth:`_judged`); without ``router``
        (the tools did not compile) it is dropped. Raises :class:`~jevtools.serve.fallback.FallbackError` (upstream
        error 502, timeout 504),
        :class:`~jevtools.serve.fallback.UnencodableRequest` (nothing sent) or an :class:`httpx.HTTPError` when the
        endpoint cannot be reached."""
        cfg = self.config.fallback_llm
        assert cfg is not None and cfg.model
        sidecar = base.catalog.sidecar if base is not None else None
        sources = base.catalog.sources if base is not None else ()
        tiered = await anyio.to_thread.run_sync(
            functools.partial(tiered_tools, body.get("tools"), mode=cfg.tools, sidecar=sidecar, sources=sources)
        )
        tools = [ft for ft, _ in tiered]
        reads = {ft["function"]["name"] for ft, tier in tiered if tier is Tier.READ}
        entry = current_entry()
        logged = entry.fallback if entry is not None else None
        if logged is not None:
            logged["tools_forwarded"] = len(tools)
        payload = fallback_payload(body, model=cfg.model, tools=tools, max_tokens=cfg.max_tokens, options=cfg.options,
                                   max_tokens_param=cfg.max_tokens_param,
                                   redact=redact.outward_arguments if redact is not None else None,
                                   scrub=redact.outward_text if redact is not None else None)  # fmt: skip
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
        answer = fallback_answer(doc, names={t["function"]["name"] for t in tools}, x_jev=marks)
        if redact is not None and redact.secrets:
            # the model read the outward view; the requester gets the values a marker it copied stands for, and the
            # check below judges the call as restored, the one the requester would run
            # the marker shown for another reason than a profile secret (a secret slot path of a history call):
            # read with no profile secrets, as Redactor.restore_in reads it, or a PIN in a call's argument would set it
            slots = Redactor(redact.tools, (), declared=redact.declared)
            shown = fallback_payload(body, model=cfg.model, tools=[], max_tokens=cfg.max_tokens, options={},
                                     redact=slots.arguments)["messages"]  # fmt: skip
            answer = _restored_answer(answer, redact, body.get("messages"), marked=holds_marker(shown),
                                      untyped=_untyped_unguessable(redact, body.get("messages")))  # fmt: skip
        # a read-tier call is relayed unjudged, but never with a secret beyond guessing the user did not type
        # (C5.check.secret, as Router.check refuses it in a write): the restore above may have put it back into an
        # argument the model chose (a URL the client fetches)
        verdicts = _secret_read_verdicts(answer, reads, redact, body.get("messages"))
        if logged is not None:
            # refused read calls (C5.check.secret): no decision was made, so no ids
            logged["checks"] += [check_record(v["name"] if router is not None and v["name"] in router.catalog else None,
                                              v, None, {}, entry.scrub if entry is not None else None,
                                              store=self.traces is not None) for v in verdicts.values()]  # fmt: skip
        unread = [(i, j, call) for i, j, call in relayed_calls(answer) if call["function"]["name"] not in reads]
        for i, j, call in unread:
            verdicts[(i, j)] = await self._judged(call, body, router, context)
        if verdicts:
            answer = checked_answer(answer, verdicts)
        relayed = single_calls(answer, reads, parallel=body.get("parallel_tool_calls") is True)
        if logged is not None:
            messages = [choice.get("message") or {} for choice in relayed.get("choices") or []]
            logged["calls"] = sum(len(m.get("tool_calls") or []) for m in messages)
            logged["dropped_calls"] = sum(len((m.get("x_jev") or {}).get("dropped_calls") or []) for m in messages)
        return relayed

    async def _judged(self, call: Mapping[str, Any], body: Mapping[str, Any], router: Router | None,
                      context: Context | None) -> dict[str, Any]:  # fmt: skip
        """The verdict on a call the fallback LLM made to a tool that is not read-tier (``tools = "all"``):
        ``router.check`` with verification (grounding, then the ``authorized`` and ``verify`` Nouls; run in a worker
        thread) on the request's conversation. ``{"name", "outcome", "rule"}``; only outcome ``execute`` relays the
        call. A call ``router`` cannot check (no compiled router, a tool its catalog lacks, arguments that are no
        JSON object) has outcome ``unchecked``; a check that raises, ``error``. Nothing here forwards or executes."""
        name = call["function"]["name"]
        entry = current_entry()
        known = router is not None and name in router.catalog

        def logged(
            verdict: dict[str, Any], decision: Decision | None = None, *, failed: bool = False
        ) -> dict[str, Any]:
            # the decision log's own record of the check (the verdict itself is what x_jev.checked_calls lists)
            if entry is not None and entry.fallback is not None:
                entry.fallback["checks"].append(check_record(name if known else None, verdict, decision, entry.stored,
                                                             entry.scrub, store=self.traces is not None,
                                                             failed=failed))  # fmt: skip
            return verdict

        if router is None or not known:
            return logged({"name": name, "outcome": "unchecked", "rule": None})
        try:
            arguments = json.loads(call["function"]["arguments"])
        except (ValueError, RecursionError):
            arguments = None
        if not isinstance(arguments, dict):
            return logged({"name": name, "outcome": "unchecked", "rule": None})
        proposed = {"name": name, "arguments": arguments}
        try:
            decision = await anyio.to_thread.run_sync(
                functools.partial(router.check, body["messages"], proposed, context=context)
            )
        except TraceStoreError as exc:  # the check's trace was not stored: nothing relayed, no traceback
            logging.getLogger("jevtools.serve").warning(
                "jevtools serve: checking a fallback call failed: the trace store failed (%s)", exc.cause_type
            )
            return logged({"name": name, "outcome": "error", "rule": None}, failed=True)
        except Exception:  # noqa: BLE001 - a check that fails relays nothing
            logging.getLogger("jevtools.serve").warning("jevtools serve: checking a fallback call to %r failed", name,
                                                        exc_info=True)  # fmt: skip
            return logged({"name": name, "outcome": "error", "rule": None})
        executes = decision.outcome is Outcome.EXECUTE and bool(decision.tool_calls)
        verdict = {"name": name, "outcome": "execute" if executes else decision.outcome.value, "rule": decision.rule}
        return logged(verdict, decision)


def _user_said(messages: Any) -> str:
    """The text of the user's own turns of a request's ``messages`` (string content, or its text parts)."""
    texts: list[str] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts += [part["text"] for part in content
                      if isinstance(part, Mapping) and isinstance(part.get("text"), str)]  # fmt: skip
    return "\n".join(texts)


def _untyped_unguessable(redact: Redactor | None, messages: Any) -> list[str]:
    """The profile secrets beyond guessing (:attr:`jevtools.redact.Redactor.unguessable`) that the user's own turns of
    ``messages`` do not hold as a whole token: only a tool result (or nothing) showed them to the fallback model."""
    if redact is None or not redact.unguessable:
        return []
    said = _user_said(messages)
    return [t for t in sorted(redact.unguessable) if not secret_pattern(t).search(said)]


def _holds_any(value: Any, texts: Sequence[str]) -> bool:
    """Whether a string or key of ``value`` holds one of ``texts`` anywhere, glued to other characters too
    (``k=x<secret>``, ``<secret>0``): a restored marker is replaced wherever it stands, so a whole-token search would
    miss the copy an injected instruction glued to a letter. ``texts`` are secrets beyond guessing (twelve characters
    or more), which no honest text holds by chance."""
    if isinstance(value, str):
        return any(t in value for t in texts)
    if isinstance(value, Mapping):
        return any(_holds_any(str(k), texts) or _holds_any(v, texts) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_holds_any(v, texts) for v in value)
    return False


def _secret_read_verdicts(answer: Mapping[str, Any], reads: set[str], redact: Redactor | None,
                          messages: Any) -> dict[tuple[int, int], dict[str, Any]]:  # fmt: skip
    """The verdicts on the relayed read-tier calls of a ``fallback_llm`` answer that carry a profile secret beyond
    guessing (:attr:`jevtools.redact.Redactor.unguessable`) the user's own turns do not hold, outside the tool's
    secret paths: refused (``C5.check.secret``), as ``Router.check`` refuses such a copy in any other call. Only a
    tool result showed it, and the model read it as the marker; jevtools would otherwise write it into an argument an
    untrusted model chose. A guessable secret is not looked for (the refusal would tell a requester which value it
    tried is the secret; DECISIONS "§3.5.1 / §14 the requester sees no hidden value")."""
    kept = _untyped_unguessable(redact, messages)
    if redact is None or not kept:
        return {}
    out: dict[tuple[int, int], dict[str, Any]] = {}
    for i, j, call in relayed_calls(answer):
        name = call["function"]["name"]
        if name not in reads:
            continue
        raw = call["function"].get("arguments")
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, RecursionError):
            arguments = raw
        shown = redact_value(arguments, redact.paths(name)) if isinstance(arguments, dict) else arguments
        if _holds_any(shown, kept):
            out[(i, j)] = {"name": name, "outcome": Outcome.REFUSE.value, "rule": RULE_CHECK_SECRET}
    return out


def _restored_answer(answer: dict[str, Any], redact: Redactor, source: Any, *, marked: bool,
                     untyped: Sequence[str] = ()) -> dict[str, Any]:  # fmt: skip
    """A relayed ``fallback_llm`` answer with each message's text (``content`` and ``refusal``) and each tool call's
    arguments restored (:meth:`jevtools.redact.Redactor.restore`): the model read the messages with every profile secret
    the marker, and a marker it copied into its answer would tell the requester which value they wrote is the secret
    (DECISIONS "§3.5.1 / §14 the requester sees no hidden value"). A marker that may stand for more than one value
    stays. A call's arguments are restored as the JSON they encode, so a marker the model escaped
    (``\\u2039secret\\u203a``) is found, and a value with quotes or backslashes stays JSON; arguments that parse are
    always re-encoded, so their form never tells whether a marker was restored. Under ``tools = "all"`` the restored
    call is the one ``Router.check`` judges. ``untyped``: secrets beyond guessing the user did not type
    (:func:`_untyped_unguessable`); a text the requester reads keeps the marker rather than get one of them back (a
    markdown image URL the client fetches would carry it out), which tells the requester nothing they could guess."""

    def back(value: Any) -> Any:
        return redact.restore(value, source, marked=marked)[0] if isinstance(value, str) else value

    def back_text(value: Any) -> Any:
        restored = back(value)
        return value if _holds_any(restored, untyped) and not _holds_any(value, untyped) else restored

    def back_args(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            value = back(value)  # a marker written bare for a number (context._canonical_shown) is restored as text
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                return value
        # re-encoded alike whether a marker was restored or not: the form never tells which value was the secret
        restored = redact.restore(parsed, source, marked=marked)[0] if holds_marker(parsed) else parsed
        return json.dumps(restored, ensure_ascii=False)

    choices = []
    for choice in answer.get("choices") or []:
        message = dict(choice.get("message") or {})
        for key in ("content", "refusal"):  # every text the requester reads
            if key in message:
                message[key] = back_text(message[key])
        if isinstance(message.get("tool_calls"), list):
            message["tool_calls"] = [
                {**call, "function": {**call["function"], "arguments": back_args(call["function"].get("arguments"))}}
                if isinstance(call, dict) and isinstance(call.get("function"), dict) else call
                for call in message["tool_calls"]
            ]  # fmt: skip
        choices.append({**choice, "message": message})
    return {**answer, "choices": choices}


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
                   stream: bool, base: Router | None = None, redact: Redactor | None = None,
                   router: Router | None = None, context: Context | None = None) -> Response:  # fmt: skip
    """Forward to ``fallback_llm`` when configured, else return ``err`` (``router`` and ``context``: what a call to a
    tool that is not read-tier is checked with under ``tools = "all"``, :meth:`ServeState.forward`). An upstream
    error is a 502
    ``fallback_upstream_error`` (its status named, its body never relayed), a timeout a 504 ``fallback_timeout``; an
    endpoint that cannot be reached returns ``err``, or a 502 ``fallback_unavailable`` naming the exception type; a
    request JSON cannot encode (a ``NaN`` the parser let through), or that fails to forward in any other way (logged),
    is not sent and returns ``err``, or a 400 ``fallback_bad_request``. ``redact``: the outward view the messages are
    forwarded in (the request's catalog and the requester's profile secrets, never sent in clear: the history's tool
    calls redacted, every profile secret in any message the marker)."""
    if state.config.fallback_llm is not None:
        entry = current_entry()
        if entry is not None:
            entry.event = "fallback"
            entry.backend, entry.test_double = FALLBACK_BACKEND, False
            entry.fallback = {"reason": reason, "tools_forwarded": 0, "calls": 0, "dropped_calls": 0, "checks": []}
        try:
            doc = await state.forward(body, reason=reason, base=base, redact=redact, router=router, context=context)
        except FallbackError as exc:
            return _error_json(api_error(exc.status, "upstream_error", exc.code, exc.message))
        except UnencodableRequest as exc:
            return _error_json(err or api_error(400, "invalid_request_error", "fallback_bad_request", str(exc)))
        except httpx.HTTPError as exc:
            return _error_json(err or api_error(502, "upstream_error", "fallback_unavailable",
                                                f"fallback_llm unreachable ({type(exc).__name__})"))  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - backstop: a request the fallback cannot send is never a 500
            logging.getLogger("jevtools.serve").warning("jevtools serve: request not forwarded to fallback_llm (%s)",
                                                        type(exc).__name__, exc_info=True)  # fmt: skip
            return _error_json(err or api_error(400, "invalid_request_error", "fallback_bad_request",
                                                f"the request cannot be forwarded ({type(exc).__name__})"))  # fmt: skip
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
    entry = current_entry()
    if entry is not None:
        entry.chat = True  # one line per chat completion request, whatever path or root_path reached this route
    state = _state(request)
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        # A browser page can send a cross-origin "simple" POST (text/plain, form data) without a CORS preflight; only
        # JSON bodies are served, so such a request can never trigger Jev calls on a local proxy.
        return _error_json(api_error(415, "invalid_request_error", "unsupported_media_type",
                                     "the request body must be application/json"))  # fmt: skip
    limits = state.config.serve.limits
    raw = await read_capped(request.stream(), limits.max_body_bytes, declared=request.headers.get("content-length"))
    if raw is None:
        return _error_json(api_error(413, "invalid_request_error", "request_too_large",
                                     f"the request body is larger than {limits.max_body_bytes} bytes"))  # fmt: skip
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: nesting deeper than the parser's recursion limit
        return _error_json(api_error(400, "invalid_request_error", "invalid_json", "the request body is not JSON"))
    if entry is not None and isinstance(body, dict):
        entry.stream = bool(body.get("stream"))
        entry.raw_model = body.get("model") if isinstance(body.get("model"), str) else None
        entry.backend, entry.test_double = state.backend.name, state.backend.test_double
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
        return _error_json(api_error(400, "invalid_request_error", "missing_messages", "`messages` must be a "
                                  "non-empty list"))  # fmt: skip
    extras = body.get("jevtools") or {}
    if not isinstance(extras, Mapping):
        return _error_json(
            api_error(400, "invalid_request_error", "jevtools_bad_extra", "`jevtools` must be an object")
        )
    sources = extras.get("sources")
    if sources is not None and not isinstance(sources, Mapping):
        # Refused before the limits (which count a mapping's sources) and the gate: a list of pairs is not a spec.
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_sources", "`jevtools.sources` must "
                                     f"be an object (name → rows or spec), not {type(sources).__name__}"))  # fmt: skip
    too_big = _over_limit(body, extras, limits)
    if too_big is not None:
        return _error_json(too_big)
    if not state.gate.enter():
        return _error_json(api_error(429, "rate_limit_error", "server_busy", "too many requests in flight; retry "
                                     "shortly", {"Retry-After": "1"}))  # fmt: skip
    try:
        return await _complete(state, body, extras, principal=request.scope.get(PRINCIPAL_SCOPE_KEY))
    finally:
        state.gate.leave()


async def _complete(state: ServeState, body: dict[str, Any], extras: Mapping[str, Any], *,
                    principal: str | None) -> Response:  # fmt: skip
    """A chat completion past the front door: compile the request's tools, decide (or resume the pending card of
    the same requester and ``principal``), answer or degrade."""
    stream = bool(body.get("stream"))
    sources = extras.get("sources")
    try:
        # Request-supplied sources build their registries (up to max_source_rows rows) in a worker thread, inside the
        # gate: the event loop keeps answering other requests meanwhile. The configured sources' router is cached.
        base = await anyio.to_thread.run_sync(state.base_router, sources) if sources else state.base_router(sources)
    except (ValueError, TypeError) as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_sources", str(exc)))
    # The request's own faults are answered before any degrade path, so a fallback never hides them: the context
    # override (fields outside request_overrides, host fields, a bad value), and for tools that do not compile, the
    # sources they declare and the withheld profile fields they read, both scanned in the raw JSON. A tool that declares
    # a source nobody registered is never forwarded (the fallback LLM cannot honour the source, and its tool call
    # would come back unchecked), however else the request is broken (messages, tool_choice).
    override = extras.get("context")
    try:  # derived routers share the base router's context (derive_router)
        ctx = merge_context(base.context, override, allowed=state.config.request_overrides)
    except ContextOverrideError as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_context_not_allowed",
                                     f"{exc} (jevtools.toml request_overrides)"))  # fmt: skip
    except (ValueError, TypeError) as exc:
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_context", str(exc)))
    profile = ctx or base.context
    redact = Redactor.of(base.catalog, profile)  # what a forwarded history shows (fallback_llm)
    entry = current_entry()
    configured = Redactor.of(base.catalog, base.context)  # the operator's own profile secrets are never logged either
    if entry is not None:
        entry.scrub = state.log.scrubber(redact, configured)  # client strings are logged from here on, scrubbed, capped
    tools = body.get("tools") or None
    try:
        # the request's tools compile in a worker thread (inside the gate): a slow catalog never stalls the loop
        router = await anyio.to_thread.run_sync(router_for, base, tools) if tools else base
    except Exception as exc:  # noqa: BLE001 - any failure to compile the request's tools is a bad tool
        unregistered = _unregistered_raw_sources(body.get("tools"), base.context.sources)
        if unregistered is not None:
            return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_tool",
                                         f"{unregistered}; the tools do not compile either: {type(exc).__name__}: "
                                         f"{str(exc)[:300]}"))  # fmt: skip
        withheld = _withheld_raw_reads(body.get("tools"), base.context, override, state.config.request_user_fields)
        if withheld is not None:
            return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_tool",
                                         f"{withheld}; the tools do not compile either: {type(exc).__name__}: "
                                         f"{str(exc)[:300]}"))  # fmt: skip
        err = error_response(exc)
        if err.status != 400:
            err = api_error(400, "invalid_request_error", "jevtools_bad_tool", f"{type(exc).__name__}: {exc}")
        return await _degrade(state, body, err, reason="bad_tool", stream=stream, base=base, redact=redact)
    redact = Redactor.of(router.catalog, profile)
    if entry is not None:
        entry.scrub = state.log.scrubber(redact, Redactor.of(router.catalog, base.context))
    withheld = _withheld_profile_reads(router, override, state.config.request_user_fields)
    if withheld is not None:
        # Never forwarded either: the message is the request's fault, and a fallback would hide it.
        return _error_json(api_error(400, "invalid_request_error", "jevtools_bad_tool", withheld))
    try:
        router.catalog.check_sources((ctx or router.context).sources)
    except CatalogError as exc:
        return _error_json(error_response(exc))
    bad = _bad_input(router, body)
    if bad is not None:
        return await _degrade(state, body, bad, reason="bad_request", stream=stream, base=base, redact=redact,
                              router=router, context=ctx)  # fmt: skip
    tool_choice = body.get("tool_choice") or "auto"
    captured: list[BackendError] = []
    token = _CAPTURED.set(captured)
    who = _PRINCIPAL.set(principal)
    try:
        decision = await adecide_turn(
            router, body["messages"], context=ctx, tool_choice=tool_choice,
            parallel_tool_calls=bool(body.get("parallel_tool_calls")), store=state.store,
            pending_id=extras.get("pending_id"), scope=pending_scope(router, ctx, principal=principal),
        )  # fmt: skip
    except TraceStoreError as exc:
        # The decision's trace could not be stored: not answered, never forwarded, nothing executed (DECISIONS
        # "§7.2.4 the proxy stores every decision's trace before it answers"); the router logged the cause's type.
        if entry is not None:
            entry.event = "error"
            entry.decision = failed_record(exc)
        return _error_json(error_response(exc))
    except CatalogError as exc:
        # A source a tool reads is not registered (Router.check_sources). Never forwarded: the fallback LLM cannot
        # honour the declared source, and its tool call would come back unchecked where jevtools made none.
        return _error_json(error_response(exc))
    except Exception as exc:  # noqa: BLE001 - mapped to an OpenAI error, never forwarded
        # A backend's own exceptions are failed rounds (P0 decisions, never raised). What is raised here is jevtools'
        # own (a bug, a replay cassette's miss, a card resumed twice at once): answered, logged, and never forwarded,
        # so a fallback LLM never writes a call for a turn jevtools failed on (DECISIONS "§8.4 a backend that raises
        # or returns garbage").
        logging.getLogger("jevtools.serve").warning("jevtools serve: the decision raised %s", type(exc).__name__,
                                                    exc_info=True)  # fmt: skip
        if entry is not None:
            entry.event = "error"
            entry.error = {"type": type(exc).__name__}
        return _error_json(error_response(exc))
    finally:
        _CAPTURED.reset(token)
        _PRINCIPAL.reset(who)
        if entry is not None:
            entry.backend_failures = [backend_failure(e) for e in captured]
    if entry is not None:
        entry.decision = decision_record(decision, stored=entry.stored, store=state.traces is not None,
                                         scrub=entry.scrub)  # fmt: skip
    if state.wants_escalation(decision):
        failure: ErrorResponse | None = None
        if decision.rule == RULE_FAIL_CLOSED:
            failure = error_response(captured[0]) if captured else decision_error(decision)
        if state.config.fallback_llm is not None:
            return await _degrade(state, body, failure, reason=_reason(decision), stream=stream, base=base,
                                  redact=redact, router=router, context=ctx)  # fmt: skip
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
    for label, block in _xjev_blocks(tools):
        spec = block.get("source")
        for entry in spec if isinstance(spec, list) else [spec] if spec is not None else []:
            name = source_spec_name(entry)
            if name is not None and (label, name) not in out:
                out.append((label, name))
    return out


def _xjev_blocks(tools: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """``(tool label, block)`` of every ``x-jev`` block of the raw request ``tools``, in document order: inline
    ``x-jev`` at any depth (nested ``properties``, list ``items``, combinators, a tool's own), MCP
    ``_meta["x-jev"]`` and each entry of its ``properties``. Iterative: no depth limit."""
    for i, tool in enumerate(tools if isinstance(tools, list) else []):
        function = tool.get("function") if isinstance(tool, Mapping) else None
        named = function if isinstance(function, Mapping) else tool if isinstance(tool, Mapping) else {}
        label = str(named.get("name") or f"tools[{i}]")
        stack: list[tuple[Any, bool]] = [(tool, False)]  # (node, node is an x-jev block)
        while stack:
            node, is_xjev = stack.pop()
            if isinstance(node, list):
                stack.extend((item, False) for item in reversed(node))
                continue
            if not isinstance(node, Mapping):
                continue
            if is_xjev:
                yield label, node
                props = node.get("properties")  # MCP _meta form: {"properties": {"<path key>": {x-jev keys}}}
                if isinstance(props, Mapping):
                    stack.extend((sub, True) for sub in reversed(list(props.values())))
            for key, value in reversed(list(node.items())):
                stack.append((value, key == XJEV))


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
        sibling = "user" in tool.slot_names  # ``user.<attr>`` names a sibling slot there (resolve_default)
        for top in tool.slots:
            for slot in top.walk():
                if sibling and slot.kind not in ("derived", "secret"):
                    continue  # a late default from the sibling; derived and secret reads are checked whatever
                _refuse_profile_read(refused, tool.name, slot.default_from, base.user, allowed)
    return _withheld_message(refused)


def _refuse_profile_read(refused: dict[str, list[str]], tool: str, default_from: Any, user: Mapping[str, Any],
                         allowed: Collection[str]) -> None:  # fmt: skip
    """Add to ``refused[tool]`` the profile field ``default_from`` reads when it is a ``user`` field not ``allowed``
    (``"user"`` for a read of the whole profile)."""
    head, _, rest = (default_from if isinstance(default_from, str) else "").partition(".")
    if head != "user":
        return
    field = rest.split(".", 1)[0]
    if field and field in user and field not in allowed:
        refused.setdefault(tool, []).append(field)
    elif not field and any(k not in allowed for k in user):
        refused.setdefault(tool, []).append("user")  # the whole profile


def _withheld_message(refused: Mapping[str, list[str]]) -> str | None:
    if not refused:
        return None
    parts = [f"{name}: default_from reads profile field(s) {sorted(set(fields))}" for name, fields in refused.items()]
    return f"{'; '.join(parts)}, which the operator withholds from requests (jevtools.toml request_user_fields)"


def _withheld_raw_reads(tools: Any, base: Context, override: Any, readable: Collection[str]) -> str | None:
    """:func:`_withheld_profile_reads` for raw request ``tools`` that do not compile (read from the JSON, as
    :func:`_declared_sources` does): every ``x-jev`` ``default_from: user.<field>`` at any depth is checked, a
    sibling slot named ``user`` or not, and a field a ``secret`` block reads is never in the Jev state. Fails closed:
    such a request is refused rather than forwarded to the fallback LLM."""
    if isinstance(override, Mapping) and "user" in override:
        return None
    blocks = list(_xjev_blocks(tools))
    secret = {
        block["default_from"][len("user."):].split(".", 1)[0]
        for _, block in blocks
        if block.get("kind") == "secret" and str(block.get("default_from")).startswith("user.")
    }  # fmt: skip
    allowed = set(base.user_state(exclude=secret_user_fields((), base) | secret)) | set(readable)
    refused: dict[str, list[str]] = {}
    for label, block in blocks:
        _refuse_profile_read(refused, label, block.get("default_from"), base.user, allowed)
    return _withheld_message(refused)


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
    """``GET /healthz``: liveness plus what answers (backend, model, policy). With tokens configured, a request
    without a valid one gets only ``{"status": "ok"}``."""
    state = _state(request)
    if state.auth is not None and request.scope.get(PRINCIPAL_SCOPE_KEY) is None:
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "ok", "version": __version__, "spec": SPEC_VERSION, "backend": state.backend.name,
                         "model": state.backend.model, "test_double": state.backend.test_double, "dev": state.dev,
                         "policy": state.policy.version, "fallback": state.config.fallback_llm is not None,
                         "auth": state.auth is not None, "traces": state.traces is not None,
                         "traces_signed": state.traces is not None and state.trace_key is not None,
                         "decision_log": state.log.kind, "decision_log_dropped": state.log.dropped})  # fmt: skip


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
    tokens: Mapping[str, str | Sequence[str]] | Iterable[tuple[str, str]] | None = None,
    bind_host: str | None = None,
    trace_store: TraceStore | None = None,
    decision_log: Sink | None = None,
) -> Starlette:
    """The proxy as a Starlette ASGI app.

    ``config`` is a :class:`ServeConfig`, a path to ``jevtools.toml`` or a mapping; keyword arguments replace what
    the configuration would build (tests pass a ``ScriptedBackend``; ``fallback_transport`` replaces the network of
    ``fallback_llm`` calls, e.g. an ``httpx.MockTransport``; ``dev`` the configuration's ``dev``; ``tokens`` the
    bearer tokens of ``[serve.auth]``, as ``{name: token | [tokens]}`` or ``(name, token)`` pairs, empty for none).
    ``bind_host`` is added to the Host allow-list (:func:`run` passes the host it binds). ``trace_store`` replaces
    ``[serve.traces]`` (any :class:`~jevtools.trace_store.TraceStore`; a put-only one will do) and ``decision_log``
    the ``[serve.log]`` sink (a callable given each line's document).

    Served by your own uvicorn or gunicorn (several workers sharing a ``store``), the app gets none of :func:`run`'s
    startup checks: list the Host names clients use in ``[serve] allowed_hosts`` (or pass ``bind_host``), since
    only ``localhost``, ``127.0.0.1`` and ``[::1]`` are accepted otherwise (the first refusal is logged), and
    configure bearer tokens whenever the app is reachable from another machine (nothing refuses the bind).
    """
    cfg = _config(config)
    pairs: list[tuple[str, str]] | None = None
    if tokens is not None:  # validated as the environment variable is
        grouped: dict[str, list[Any]] = {}
        for name, value in tokens.items() if isinstance(tokens, Mapping) else tokens:
            grouped.setdefault(name, []).extend([value] if isinstance(value, str) else list(value))
        pairs = parse_tokens(json.dumps(grouped), source="tokens") if grouped else []
    state = ServeState(cfg, backend=backend, policy=policy, store=store, calibrators=calibrators, text_llm=text_llm,
                       filler=filler, escalator=escalator, fallback_transport=fallback_transport, dev=dev,
                       tokens=pairs, trace_store=trace_store, decision_log=decision_log)  # fmt: skip

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(state.log.close)

    app = Starlette(lifespan=lifespan, routes=[
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/models", models, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
    ], middleware=[
        Middleware(FrontDoor, hosts=allowed_hosts(cfg.serve.allowed_hosts, bind_host), auth=state.auth,
                   log=state.log),
    ])  # fmt: skip
    app.state.jevtools = state
    return app


def _config(config: ServeConfig | str | os.PathLike[str] | Mapping[str, Any] | None) -> ServeConfig:
    if config is None:
        return ServeConfig()
    if isinstance(config, ServeConfig):
        return config
    if isinstance(config, Mapping):
        return ServeConfig.from_dict(config)
    return ServeConfig.from_toml(config)


def check_bind(host: str, *, authenticated: bool, insecure_no_auth: bool, env_name: str) -> None:
    """Refuse (:class:`ServeConfigError`) to bind a non-loopback ``host`` without bearer tokens unless
    ``insecure_no_auth``; warn loudly when that flag lets it through."""
    if authenticated or is_loopback_host(host):
        return
    if not insecure_no_auth:
        raise ServeConfigError(f"refusing to bind {host!r} without auth tokens: set {env_name} (name:token,…; see "
                               "[serve.auth]), bind 127.0.0.1, or pass --insecure-no-auth")  # fmt: skip
    logging.getLogger("jevtools.serve").warning(
        "jevtools serve: listening on %r WITHOUT AUTHENTICATION (--insecure-no-auth / insecure_no_auth = true): anyone "
        "who can reach this address can make Jev calls on your key and resume pending cards", host)  # fmt: skip


def run(
    config: ServeConfig | str | os.PathLike[str] | Mapping[str, Any] | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    dev: bool | None = None,
    *,
    insecure_no_auth: bool = False,
    on_ready: Callable[[], None] | None = None,
    **uvicorn_options: Any,
) -> None:
    """Serve the proxy with uvicorn (what ``jevtools serve --config … --host … --port … [--dev]
    [--insecure-no-auth]`` calls); ``config`` is what :func:`create_app` takes (a ``jevtools.toml`` path, a
    :class:`ServeConfig`, a mapping or ``None``); ``dev`` replaces the configuration's.

    Bearer tokens are read first (:class:`~jevtools.serve.config.ServeConfigError` on malformed ones), then a
    non-loopback ``host`` without tokens is refused (:func:`check_bind`) unless ``insecure_no_auth`` (or
    ``[serve] insecure_no_auth``). The app (and its backend) is built next, so a missing key raises
    :class:`~jevtools.backends.errors.BackendConfigError` before ``on_ready`` runs and before uvicorn starts.
    uvicorn's ``limit_concurrency`` defaults to ``[serve.limits] max_connections``."""
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError("jevtools serve needs the `serve` extra: pip install 'jevtools[serve]'") from exc
    cfg = _config(config)
    tokens = cfg.serve.auth.load_tokens()
    check_bind(host, authenticated=bool(tokens), insecure_no_auth=insecure_no_auth or cfg.serve.insecure_no_auth,
               env_name=cfg.serve.auth.env_name)  # fmt: skip
    if host_name(host) in ("0.0.0.0", "[::]") and not cfg.serve.allowed_hosts:
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: bound to %r, but only the Host names %s are accepted; list the names clients use in "
            "[serve] allowed_hosts", host, ", ".join(LOOPBACK_HOSTS))  # fmt: skip
    app = create_app(cfg, dev=dev, tokens=tokens, bind_host=host)
    state: ServeState = app.state.jevtools
    uvicorn_options.setdefault("limit_concurrency", cfg.serve.limits.max_connections)
    if state.backend.test_double:
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: the backend %r is an offline test double, not Jev; %s", state.backend.name,
            "dev mode: it may execute non-read calls" if state.dev else "non-read calls are capped at confirm "
            "(rule P9.<tier>.test_double; set dev = true or pass --dev to lift this)")  # fmt: skip
    if state.config.fallback_llm is not None and state.config.fallback_llm.tools == "all":
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: [fallback_llm] tools = \"all\": write and critical tools are forwarded to the fallback "
            "LLM; its calls to them are relayed only when Router.check executes them, never unchecked")  # fmt: skip
    if state.traces is not None and state.trace_key is None:
        logging.getLogger("jevtools.serve").warning(
            "jevtools serve: traces are stored unsigned ([serve.traces] without [serve] trace_key_env): whoever can "
            "write the store can rewrite a trace undetected")  # fmt: skip
    if on_ready is not None:
        on_ready()
    uvicorn.run(app, host=host, port=port, **uvicorn_options)


__all__ = [
    "FALLBACK",
    "FALLBACK_BACKEND",
    "OPEN_PATHS",
    "PRINCIPAL_SCOPE_KEY",
    "BearerAuth",
    "CapturingBackend",
    "FrontDoor",
    "Gate",
    "InMemoryPendingStore",
    "PendingStore",
    "ServeState",
    "allowed_hosts",
    "chat_completions",
    "check_bind",
    "create_app",
    "healthz",
    "models",
    "read_capped",
    "run",
]
