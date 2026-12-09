"""What ``jevtools serve`` records of each request: the decision log and the served trace store (DECISIONS "§7.2.4 the
decision log", "§7.2.4 the proxy stores every decision's trace before it answers").

**The decision log** is one JSON line (``v = 1``) per ``/v1/chat/completions`` request (marked by the route handler,
not by comparing paths) and one per front-door refusal on any path. A line holds ids, the principal (the token's
name, or null), the outcome and rule, the tool, the decision's confidence record, each slot's probability, stakes and
channel, rounds, usage, latencies, fallback counts and backend failure types. It holds **no argument value or
anything computed from one** (no idempotency key, no call id), no message, card, menu or handoff text, no token, no
exception message, no client path and no ``Host``. Client strings (``model``, ``X-Request-ID``, request tool and slot
names, flags) are null until the request's redactor exists, then scrubbed (profile secrets, the request's own
included, and every configured bearer token) before they are capped. A log failure never changes an answer.

Sinks (``[serve.log] decisions``): ``logger`` (INFO on :data:`DECISION_LOGGER`, written on the calling thread as
standard logging is), ``stderr``, ``stdout`` or a file (written by a bounded writer thread, never on the event loop; a
file is opened per line ``O_APPEND|O_NOFOLLOW``, owner-only, so rename-based rotation needs no signal), ``off``, or a
callable (``create_app(decision_log=...)``) called with the line's document.

**The served trace store** (:class:`ServedTraceStore`) wraps the configured
:class:`~jevtools.trace_store.TraceStore` and notes each stored trace id in the current request's
:class:`LogEntry`, so a line says whether its decision's trace was stored.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from jevtools.canonical import jsonable
from jevtools.decision import Decision
from jevtools.errors import TraceStoreError
from jevtools.explain import readable_trace
from jevtools.redact import Redactor, scrub
from jevtools.trace import Trace
from jevtools.trace_store import TraceStore

DECISION_LOGGER = "jevtools.serve.decisions"
"""The logger the default ``logger`` sink writes each line to, at INFO (Python's default configuration drops it)."""
LOG_VERSION = 1
"""The line format's version (``v``): bumped when a key is removed or renamed, never when one is added."""
REQUEST_ID_HEADER = "x-request-id"
"""The response header carrying the line's ``request_id`` (on every response), and the request header whose value a
line keeps as ``client_request_id`` (1-128 printable ASCII)."""
ROUTES = {"/v1/chat/completions": "chat", "/v1/models": "models", "/healthz": "healthz"}
"""A line's ``route``: a closed vocabulary (``other`` for any other path); the raw path is never logged."""
MAX_TEXT = 128
"""Longest client string a line keeps (after scrubbing)."""
MAX_CODE = 64
"""Longest cap or flag code a line keeps."""
QUEUE_SIZE = 10_000
"""Lines waiting for the writer thread of a stream or file sink; beyond it a line is dropped and counted."""
WARN_EVERY_S = 60.0
"""A failing sink is warned about at most this often."""
Sink = Callable[[Mapping[str, Any]], None]
"""A custom sink: called with each line's document (exceptions are swallowed and warned)."""
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_log = logging.getLogger("jevtools.serve")


def _utc_ms() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


@dataclass
class LogEntry:
    """What one request's line is built from, filled in as the request is served (:data:`_ENTRY` holds the current
    one). Raw client strings are kept apart and only scrubbed into the line by :meth:`doc`."""

    request_id: str
    started: float
    ts: str
    route: str = "other"
    chat: bool = False
    method: str = ""
    principal: str | None = None
    auth: str | None = None
    client: str | None = None
    status: int | None = None
    code: str | None = None
    event: str | None = None
    stream: bool | None = None
    raw_model: Any = None
    raw_client_request_id: str | None = None
    backend: str | None = None
    test_double: bool | None = None
    decision: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    backend_failures: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    stored: dict[str, str | None] = field(default_factory=dict)
    """Trace id → digest of every trace the request stored (:class:`ServedTraceStore`)."""
    scrub: Callable[[str], str] | None = None
    """Set once the request's :class:`~jevtools.redact.Redactor` exists (:meth:`DecisionLog.scrubber`)."""
    finished: float | None = None

    def text(self, raw: Any, limit: int = MAX_TEXT) -> str | None:
        """A client string as a line shows it: null before the request's redactor exists, else scrubbed, then
        capped (capping first could leave a cut secret the whole-token scrub misses)."""
        if not isinstance(raw, str) or self.scrub is None:
            return None
        return self.scrub(raw)[:limit]

    def doc(self, *, now: float | None = None) -> dict[str, Any]:
        """The line's document, keys in the documented order."""
        end = now if now is not None else self.finished if self.finished is not None else time.monotonic()
        status = self.status if self.status is not None else 500
        event = self.event
        if event is None:
            if self.fallback is not None:
                event = "fallback"
            elif status >= 400:
                event = "error" if self.decision is not None else "refused"
            else:
                event = "decision"
        return {
            "v": LOG_VERSION, "ts": self.ts, "event": event, "request_id": self.request_id,
            "client_request_id": self.text(self.raw_client_request_id), "principal": self.principal,
            "auth": self.auth, "client": self.client, "route": self.route, "method": self.method, "status": status,
            "code": self.code, "latency_ms": max(0, int((end - self.started) * 1000)), "stream": self.stream,
            "model": self.text(self.raw_model), "backend": self.backend, "test_double": self.test_double,
            "decision": self.decision, "backend_failures": list(self.backend_failures), "fallback": self.fallback,
            "error": self.error,
        }  # fmt: skip


_ENTRY: ContextVar[LogEntry | None] = ContextVar("jevtools_serve_log_entry", default=None)
"""The :class:`LogEntry` of the request being served (set by the front door; copied into worker threads)."""


def current_entry() -> LogEntry | None:
    """The current request's :class:`LogEntry` (``None`` outside a request)."""
    return _ENTRY.get()


def _client_request_id(scope: Mapping[str, Any]) -> str | None:
    values = [v for k, v in scope.get("headers") or () if k.lower() == REQUEST_ID_HEADER.encode()]
    if len(values) != 1:
        return None
    try:
        text = values[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    return text if 1 <= len(text) <= MAX_TEXT and all(" " <= c <= "~" for c in text) else None


def route_of(scope: Mapping[str, Any]) -> str:
    """``chat`` / ``models`` / ``healthz`` / ``other`` (the path after ``root_path`` when it starts with it)."""
    path = str(scope.get("path") or "")
    root = str(scope.get("root_path") or "")
    if root and path.startswith(root):
        path = path[len(root) :]
    return ROUTES.get(path, "other")


class DecisionLog:
    """The decision log of one app (module docstring). ``sink``: ``logger`` | ``stderr`` | ``stdout`` | ``off`` | a
    file path | a callable. A file is checked now: an existing one must be a regular file (not a symlink) of this
    user with no group or other permission bits, else :class:`~jevtools.serve.config.ServeConfigError`. ``tokens``:
    the bearer tokens a line's client strings are scrubbed of (kept in memory only)."""

    def __init__(
        self,
        sink: str | os.PathLike[str] | Sink = "logger",
        *,
        principal: Literal["name", "none"] = "name",
        tokens: Collection[str] = (),
    ) -> None:
        self.principal_mode = principal
        self._tokens = sorted({t for t in tokens if t}, key=len, reverse=True)
        self._custom: Sink | None = None
        self._path: Path | None = None
        self.dropped = 0
        """Lines dropped on a full writer queue (or that the writer could not write)."""
        self._queue: queue.Queue[str | None] | None = None
        self._writer: threading.Thread | None = None
        self._start = threading.Lock()
        self._warned: dict[str, float] = {}
        if callable(sink) and not isinstance(sink, (str, os.PathLike)):
            self.kind = "custom"
            self._custom = sink
        elif isinstance(sink, str) and sink in ("logger", "stderr", "stdout", "off"):
            self.kind = sink
        else:
            self.kind = "file"
            self._path = Path(sink)
            _check_log_file(self._path)

    # -- entries ------------------------------------------------------------------------------------------------

    def start(self, scope: Mapping[str, Any]) -> LogEntry:
        """A new entry for an HTTP request (``scope``): a random ``request_id``, the arrival time, the method, the
        peer address, the route and a well-formed client ``X-Request-ID``."""
        client = scope.get("client")
        return LogEntry(
            request_id="req_" + secrets.token_hex(8), started=time.monotonic(), ts=_utc_ms(),
            route=route_of(scope), method=str(scope.get("method") or ""),
            client=str(client[0]) if isinstance(client, (list, tuple)) and client else None,
            raw_client_request_id=_client_request_id(scope),
        )  # fmt: skip

    def label(self, principal: str | None) -> str | None:
        """The ``principal`` a line shows: the token's name (``name``), or null (``none``)."""
        return principal if self.principal_mode == "name" else None

    def scrubber(self, redact: Redactor, *also: Redactor) -> Callable[[str], str]:
        """The scrub of a request's client strings: its profile secrets (whole tokens and every occurrence; ``also``:
        more redactors whose secrets are hidden too, such as the configured profile's when a request sends its own
        ``user``) and every configured bearer token replaced by the marker."""
        texts = sorted({t for r in (redact, *also) for t in r.secrets or ()}, key=len, reverse=True)
        tokens = self._tokens

        def clean(value: str) -> str:
            out = str(redact.scrub(value))
            out = str(scrub(out, tokens)) if tokens else out
            for text in (*texts, *tokens):
                if text in out:
                    out = out.replace(text, "‹secret›")
            return out

        return clean

    # -- emitting -----------------------------------------------------------------------------------------------

    @staticmethod
    def line(doc: Mapping[str, Any]) -> str:
        """One line of JSON (UTF-8, compact, no NaN)."""
        return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    def emit(self, entry: LogEntry) -> None:
        """Hand ``entry``'s line to the sink. Never raises: a failure is warned (type and sink kind, no content) at
        most once per :data:`WARN_EVERY_S` and the answer stands."""
        if self.kind == "off":
            return
        try:
            doc = entry.doc()
            if self._custom is not None:
                self._custom(doc)
                return
            text = self.line(doc)
            if self.kind == "logger":
                logging.getLogger(DECISION_LOGGER).info("%s", text)
                return
            self._enqueue(text)
        except Exception as exc:  # noqa: BLE001 - the log never changes an answer
            self._warn(type(exc).__name__)

    def _enqueue(self, text: str) -> None:
        with self._start:
            if self._queue is None:
                self._queue = queue.Queue(maxsize=QUEUE_SIZE)
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._drain, args=(self._queue,), name="jevtools-decision-log",
                                                daemon=True)  # fmt: skip
                self._writer.start()
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            self.dropped += 1
            self._warn("a full queue")

    def _drain(self, lines: queue.Queue[str | None]) -> None:
        while True:
            text = lines.get()
            try:
                if text is None:
                    return
                self._write(text)
            except Exception as exc:  # noqa: BLE001 - a line that cannot be written is dropped
                self.dropped += 1
                self._warn(type(exc).__name__)
            finally:
                lines.task_done()

    def _write(self, text: str) -> None:
        data = text + "\n"
        if self.kind == "stderr":
            sys.stderr.write(data)
            sys.stderr.flush()
            return
        if self.kind == "stdout":
            sys.stdout.write(data)
            sys.stdout.flush()
            return
        assert self._path is not None
        fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | _CLOEXEC, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (hasattr(os, "geteuid") and info.st_uid != os.geteuid()):
                raise PermissionError("the decision log is not a regular file of this user")
            raw = data.encode("utf-8")
            while raw:
                raw = raw[os.write(fd, raw) :]
        finally:
            os.close(fd)

    def _warn(self, what: str) -> None:
        now = time.monotonic()
        last = self._warned.get(what)
        if last is not None and now - last < WARN_EVERY_S:
            return
        self._warned[what] = now
        _log.warning("jevtools serve: the decision log (%s) failed (%s); the answer stands (warned at most once a "
                     "minute)", self.kind, what)  # fmt: skip

    def flush(self, timeout: float = 5.0) -> None:
        """Wait (up to ``timeout`` seconds) until the writer has written every queued line."""
        lines = self._queue
        if lines is None:
            return
        deadline = time.monotonic() + timeout
        while lines.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.005)

    def close(self) -> None:
        """Drain the writer (up to 5 s) and stop it (the app's shutdown)."""
        self.flush()
        with self._start:
            lines, writer = self._queue, self._writer
            self._writer = None
        if lines is not None and writer is not None and writer.is_alive():
            with contextlib.suppress(queue.Full):
                lines.put_nowait(None)
            writer.join(timeout=1.0)


def _check_log_file(path: Path) -> None:
    """Refuse (:class:`~jevtools.serve.config.ServeConfigError`) an existing log file that is a symlink, not a regular
    file, another user's or open to group or others. The proxy never chmods an operator's file."""
    from jevtools.serve.config import ServeConfigError

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    problem = None
    if stat.S_ISLNK(info.st_mode):
        problem = "is a symlink"
    elif not stat.S_ISREG(info.st_mode):
        problem = "is not a regular file"
    elif hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        problem = "is not owned by this user"
    elif hasattr(os, "geteuid") and info.st_mode & 0o077:
        problem = "is readable or writable by group or others"
    if problem is not None:
        raise ServeConfigError(f"[serve.log] decisions: {path} {problem} (chmod 600 it, or choose another path)")


# --------------------------------------------------------------------------------------------------------------------
# what a line says of a decision
# --------------------------------------------------------------------------------------------------------------------


def endpoint_of(decision: Decision) -> str:
    """``decide`` (not resumed), ``click`` (resumed, no rounds of its own) or ``resume`` (resumed with rounds)."""
    trace = readable_trace(decision.trace)
    if trace is None or trace.resumed_from is None:
        return "decide"
    return "click" if not trace.rounds else "resume"


def own_jev_latency_ms(trace: Trace | None) -> int:
    """The Jev latency of the decision's own rounds: ``CallRecord.latency_ms`` summed over the rounds after the first
    ``outcome["card_rounds"]`` (a free-text reply to a check card carries the card's rounds first)."""
    if trace is None:
        return 0
    skip = trace.outcome.get("card_rounds", 0)
    skip = skip if isinstance(skip, int) and not isinstance(skip, bool) and skip >= 0 else 0
    return sum(call.latency_ms or 0 for r in trace.rounds[skip:] for call in r.calls)


def _codes(values: Any, clean: Callable[[str], str] | None) -> list[str]:
    if not isinstance(values, list) or clean is None:
        return []
    return [clean(v)[:MAX_CODE] for v in values if isinstance(v, str)]


def decision_record(
    decision: Decision,
    *,
    stored: Mapping[str, str | None],
    store: bool,
    scrub: Callable[[str], str] | None,
    signed: bool | None = None,
) -> dict[str, Any]:
    """A line's ``decision``: ids, outcome, rule, tool, tier, confidence record, bottleneck, caps, flags, each slot's
    ``p``/``stakes``/``channel``, rounds, usage, own Jev latency, policy version, catalog hash, and whether the
    trace was stored and signed. No value, alternative, prompt, content, pending option, idempotency key or call id.
    ``scrub``: the request's client-string scrub (catalog names come from the request).

    The bottleneck slot is the record view's, as ``repr`` and ``to_doc(redacted=True)`` show it: a check refusal's
    slot is an argument key the proposer wrote, and the requester's view keeps a guessable profile secret there as
    written (no oracle), so the line does not rely on ``scrub`` alone to hide it. A decision rebuilt from a dump (its
    trace a document) has its trace read with :func:`~jevtools.explain.readable_trace` (DECISIONS "§7.2.4 the
    decision log takes the record view")."""
    trace = readable_trace(decision.trace)

    def text(raw: Any, limit: int = MAX_TEXT) -> str | None:
        return scrub(raw)[:limit] if isinstance(raw, str) and scrub is not None else None

    tool = decision.call.name if decision.call is not None else (trace.tool or {}).get("chosen") if trace else None
    confidence = decision.confidence
    bottleneck = decision.bottleneck
    bottleneck_slot = decision._record_bottleneck()  # every profile secret the decision hides is the marker
    slots = {}
    if scrub is not None:
        slots = {text(name) or "": {"p": round(report.p, 4), "stakes": report.stakes, "channel": report.channel}
                 for name, report in decision.slots.items()}  # fmt: skip
    caps = (trace.outcome.get("caps") if trace is not None else None) or []
    return {
        "endpoint": endpoint_of(decision), "decision_id": decision.decision_id, "trace_id": decision.trace_id,
        "resumed_from": trace.resumed_from if trace is not None else None, "pending_id": decision.pending_id,
        "outcome": decision.outcome.value, "rule": decision.rule, "tool": text(tool),
        "tier": confidence.tier if confidence is not None else None,
        "confidence": confidence.to_doc() if confidence is not None else None,
        "bottleneck": {"slot": text(bottleneck_slot), "shape": bottleneck.shape} if bottleneck is not None else None,
        "caps": _codes(caps, scrub), "flags": _codes(list(decision.flags), scrub), "slots": slots,
        "rounds": decision.rounds, "usage": jsonable(decision.usage), "jev_latency_ms": own_jev_latency_ms(trace),
        "policy": (trace.policy or {}).get("version") if trace is not None else None,
        "catalog_sha256": trace.catalog_sha256 if trace is not None else None,
        "trace": {"stored": (decision.trace_id in stored) if store else None,
                  "signed": (trace.signature is not None) if trace is not None else signed},
    }  # fmt: skip


def failed_record(exc: TraceStoreError) -> dict[str, Any]:
    """A line's ``decision`` for a decision whose trace could not be stored: its ids, and the outcome and rule the
    router reached (never served: the line's ``status`` 503 says so); ``trace.stored`` false; the rest null or
    empty."""
    return {
        "endpoint": None, "decision_id": exc.decision_id, "trace_id": exc.trace_id, "resumed_from": None,
        "pending_id": None, "outcome": exc.outcome, "rule": exc.rule, "tool": None, "tier": None, "confidence": None,
        "bottleneck": None, "caps": [], "flags": [], "slots": {}, "rounds": None, "usage": None,
        "jev_latency_ms": None, "policy": None, "catalog_sha256": None, "trace": {"stored": False, "signed": None},
    }  # fmt: skip


def check_record(
    name: str | None,
    verdict: Mapping[str, Any],
    decision: Decision | None,
    stored: Mapping[str, str | None],
    scrub: Callable[[str], str] | None,
    *,
    store: bool,
    failed: bool = False,
) -> dict[str, Any]:
    """One entry of a line's ``fallback.checks``: the catalog name (scrubbed; null when the call names no tool of the
    catalog), the verdict's outcome and rule, the check's ids (null when no decision was made) and whether its trace
    was stored (null without a store; false when its put failed)."""
    stored_flag: bool | None = None
    if store:
        if failed:
            stored_flag = False
        elif decision is not None:
            stored_flag = decision.trace_id in stored
    return {
        "name": scrub(name)[:MAX_TEXT] if name is not None and scrub is not None else None,
        "outcome": verdict.get("outcome"), "rule": verdict.get("rule"),
        "decision_id": decision.decision_id if decision is not None else None,
        "trace_id": decision.trace_id if decision is not None else None, "stored": stored_flag,
    }  # fmt: skip


def backend_failure(exc: BaseException) -> dict[str, Any]:
    """A line's ``backend_failures`` entry: the exception's type, HTTP status and ``Retry-After``; never its text."""
    status = getattr(exc, "status", None)
    retry = getattr(exc, "retry_after", None)
    return {
        "type": type(exc).__name__,
        "status": status if isinstance(status, int) and not isinstance(status, bool) else None,
        "retry_after": retry if isinstance(retry, (int, float)) and not isinstance(retry, bool) else None,
    }


# --------------------------------------------------------------------------------------------------------------------
# the served trace store
# --------------------------------------------------------------------------------------------------------------------


class ServedTraceStore:
    """Wraps the configured :class:`~jevtools.trace_store.TraceStore` and notes each stored trace id (and digest) in
    the current request's :class:`LogEntry`. Defines ``put`` and ``aput`` only, never ``get``: it is no
    :class:`~jevtools.trace_store.ReadableTraceStore`."""

    def __init__(self, inner: TraceStore) -> None:
        self.inner = inner

    def __repr__(self) -> str:
        return f"ServedTraceStore({self.inner!r})"

    @staticmethod
    def _note(trace: Trace, digest: str | None) -> None:
        entry = _ENTRY.get()
        if entry is not None:
            entry.stored[trace.trace_id] = digest

    def put(self, trace: Trace) -> str | None:
        digest = self.inner.put(trace)
        self._note(trace, digest)
        return digest

    async def aput(self, trace: Trace) -> str | None:
        """The inner store's ``aput`` when it defines one, else its ``put`` (as the router would call it)."""
        aput = getattr(self.inner, "aput", None)
        digest = await aput(trace) if callable(aput) else self.inner.put(trace)
        self._note(trace, digest)
        return digest


__all__ = [
    "DECISION_LOGGER",
    "LOG_VERSION",
    "MAX_TEXT",
    "REQUEST_ID_HEADER",
    "ROUTES",
    "DecisionLog",
    "LogEntry",
    "ServedTraceStore",
    "Sink",
    "backend_failure",
    "check_record",
    "current_entry",
    "decision_record",
    "endpoint_of",
    "failed_record",
    "own_jev_latency_ms",
    "route_of",
]
