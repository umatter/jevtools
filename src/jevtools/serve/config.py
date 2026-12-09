"""Configuration of ``jevtools serve`` (spec §7.2.4): ``jevtools.toml``.

```toml
model_name = "jevtools"          # the model id clients send and GET /v1/models lists
policy = "policy.toml"           # optional; Appendix B defaults otherwise (paths are relative to this file)
calibrators = "policy.calibrators.json"   # optional, written by `jevtools tune`
pending_ttl_s = 900              # CONFIRM/CLARIFY handles live 15 minutes
dev = false                      # true: a test-double backend may execute non-read calls (never in production)
request_overrides = ["now", "tz", "locale", "user", "shareable"]   # the default: context fields a request may set
                                 # (also: secret_fields, include_system, observations); `shareable` only
                                 # narrows [context]'s, `secret_fields` only adds to it
request_user_fields = []         # the default: [context].user fields a request's tools may bind (default_from) beyond
                                 # those Jev sees (shareable, not secret); never shown to Jev

[backend]                        # or: backend = "auto"
type = "auto"                    # auto | typesafe | openrouter_systemone | openrouter_decisions | simulator
                                 # | cassette:<path> | "package.module:factory"
model = "~typesafe/jev-latest"   # optional
allow_offline = false            # auto only: fall back to the LexicalSimulator (a test double, never Jev)

[context]                        # defaults of every request (a request may override those in request_overrides)
shareable = ["name", "home_city"]  # optional: the profile fields sent to Jev (default: all but secrets)
tz = "Europe/Zurich"
locale = "en-CH"
user = {name = "Sam Muster", home_city = "Zurich"}

[[sources]]                      # registries from JSON/JSONL/CSV files or inline rows
name = "contacts"
path = "contacts.csv"
key = "email"
label = "{name} <{email}>"
match = ["name", "aliases", "team"]
provides = ["email", "person"]
list_fields = ["aliases"]        # CSV columns holding ";"-separated lists

[[sources]]                      # a file index over a JSON list or a text file of paths
name = "files"
type = "files"
path = "paths.txt"

[[sources]]                      # a host callable: rows or candidates for a SourceQuery
name = "tickets"
type = "provider"
function = "myapp.sources:tickets"
provides = ["ticket_id"]

[fallback_llm]                   # optional graceful degradation (OpenAI-compatible)
base_url = "https://openrouter.ai/api/v1"
model = "openai/gpt-4o-mini"     # required; the caller's `model` is never forwarded
api_key_env = "OPENROUTER_API_KEY"
tools = "read"                   # read (default): only read-tier tools | all: every tool, other calls Router.check-ed
max_tokens = 1024                # cap on the caller's max_tokens / max_completion_tokens (sent when it names none)
max_tokens_param = "max_tokens"  # the name the limit is sent as (max_completion_tokens for OpenAI reasoning models)

# [text_llm], [filler] and [escalator] take the same keys (plus `options`, e.g. temperature).
# feedback_log = "feedback.jsonl"  # log the user's verdict on each confirm card (jevtools tune --feedback)

[serve]                          # the front door (all optional)
allowed_hosts = ["proxy.internal"]   # Host headers accepted besides localhost, 127.0.0.1, [::1] and the bind host
insecure_no_auth = false         # true: allow a non-loopback bind without tokens (never on a shared network)
id_key_env = "JEVTOOLS_SERVE_ID_KEY"   # holds the id key of decisions with a secret (the same on every worker)
feedback_key_env = "JEVTOOLS_FEEDBACK_KEY"   # signs feedback_log rows (jevtools tune --feedback --key-env)
trace_key_env = "JEVTOOLS_TRACE_KEY"   # signs stored traces: its own key (not the id or feedback key, no token)

[serve.log]                      # one JSON line per chat completion request (and per refusal)
decisions = "logger"             # logger (INFO on jevtools.serve.decisions) | stderr | stdout | off | a file path
principal = "name"               # name: the token's name | none

[serve.traces]                   # off unless set; traces hold conversation text: keep the directory private
path = "traces"                  # traces/<YYYY-MM-DD>/<trace_id>.<sha12>.json (DirectoryTraceStore)
fsync = true

[serve.auth]                     # bearer tokens; never written here: the TOML names the variable that holds them
tokens_env = "JEVTOOLS_SERVE_TOKENS"   # "alice:<token>,bob:<token>" or {"alice": "<token>", "bob": ["<t1>", "<t2>"]}

[serve.limits]                   # per request, per process
max_body_bytes = 2097152         # 413 request_too_large (enforced while reading)
max_messages = 1000              # 413 too_many_messages
max_tools = 1024                 # 413 too_many_tools
max_request_sources = 16         # sources in jevtools.sources: 413 too_many_sources
max_source_rows = 10000          # rows of all request-supplied sources together: 413 too_many_source_rows
max_concurrency = 32             # chat completions in flight; beyond it 429 server_busy with Retry-After: 1
max_connections = 256            # uvicorn's limit_concurrency (503 beyond it)
```

Source specs (:mod:`jevtools.sources.specs`) are shared with evaluation context documents and `jevtools lint --sources`.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from jevtools._compat import load_toml
from jevtools.backends.base import Backend
from jevtools.backends.errors import BackendConfigError
from jevtools.confidence import IsotonicCalibrator
from jevtools.context import HOST_FIELDS, OVERRIDE_FIELDS, SETTING_FIELDS, Context
from jevtools.errors import ConfigError
from jevtools.fallback import (
    API_KEY_ENV,
    DEFAULT_BASE_URL,
    OpenAICompatibleEscalator,
    OpenAICompatibleFiller,
    OpenAICompatibleTextLLM,
)
from jevtools.feedback import FeedbackLog
from jevtools.policy import Policy
from jevtools.sources.specs import (
    KEY_GUESSES,
    SourceConfig,
    SourceType,
    build_source,
    build_sources,
    guess_key,
    load_object,
    request_sources,
)
from jevtools.trace_store import DirectoryTraceStore

CONTEXT_DEFAULTS = SETTING_FIELDS
"""Context fields ``[context]`` may set for every request."""

DEFAULT_REQUEST_OVERRIDES: tuple[str, ...] = ("now", "tz", "locale", "user", "shareable")
"""Context fields a request's ``jevtools.context`` may set unless ``request_overrides`` says otherwise: what clients
document sending (the clock, zone, locale and the user they act for) plus ``shareable``, which only narrows
``[context]``'s. ``include_system`` (sends the request's system prompt to Jev) and ``observations`` are opt-in."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------------------------------------------------
# Backends and LLM endpoints
# --------------------------------------------------------------------------------------------------------------------


class BackendConfig(_Model):
    """Which Jev backend answers (spec §8.3): ``auto`` reads the environment; a named backend needs its key."""

    type: str = "auto"
    model: str | None = None
    allow_offline: bool = False
    options: dict[str, Any] = Field(default_factory=dict)
    """Extra keyword arguments (HTTP backends: ``timeout``, ``max_retries``…; factories: their parameters)."""

    def build(self, env: Mapping[str, str] | None = None) -> Backend:
        """The backend (raises :class:`~jevtools.backends.errors.BackendConfigError` on a missing key)."""
        from jevtools.backends.auto import BACKEND_NAMES, auto

        environ = dict(os.environ if env is None else env)
        if self.model:
            environ["JEVTOOLS_MODEL"] = self.model
        kind = self.type.strip()
        if kind == "auto":
            return auto(self.allow_offline, env=environ, **self.options)
        if kind.lower() in BACKEND_NAMES or kind.lower().startswith("cassette:"):
            environ["JEVTOOLS_BACKEND"] = kind
            return auto(False, env=environ, **self.options)
        if ":" in kind:
            backend = load_object(kind)(**self.options)
            if not callable(getattr(backend, "decide", None)):
                raise BackendConfigError(f"{kind} did not return a backend")
            return backend  # type: ignore[no-any-return]
        raise BackendConfigError(f"unknown backend {kind!r} (auto | {' | '.join(BACKEND_NAMES)} | cassette:<path> | "
                                 "module:factory)")  # fmt: skip


class EndpointConfig(_Model):
    """An OpenAI-compatible ``chat/completions`` endpoint (``text_llm``, ``filler``, ``escalator``; ``fallback_llm``
    is a :class:`FallbackConfig`)."""

    model: str | None = None
    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None
    api_key_env: str = API_KEY_ENV
    timeout: float = 60.0
    headers: dict[str, str] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)

    @property
    def url(self) -> str:
        """``{base_url}/chat/completions``."""
        return self.base_url.rstrip("/") + "/chat/completions"

    def key(self) -> str | None:
        """The API key (explicit, else from ``api_key_env``; ``None`` when neither is set)."""
        return self.api_key if self.api_key is not None else os.environ.get(self.api_key_env)

    def client_kwargs(self, **extra: Any) -> dict[str, Any]:
        """Keyword arguments of :class:`~jevtools.fallback.OpenAICompatibleClient` subclasses."""
        if not self.model:
            raise ConfigError("this endpoint needs a `model`")
        return {"base_url": self.base_url, "api_key": self.api_key, "api_key_env": self.api_key_env,
                "timeout": self.timeout, "headers": self.headers or None, **self.options, **extra}  # fmt: skip


class FallbackConfig(EndpointConfig):
    """``[fallback_llm]``: where requests jevtools cannot serve are forwarded (§7.2.4 graceful degradation).

    The model is the configuration's only (the caller's ``model`` is ignored), so ``model`` is required. ``tools``
    limits what the fallback LLM may call: ``"read"`` (the default) forwards only tools whose inferred tier is read
    (a tool that does not compile has no known tier and is not forwarded), and a returned call to any tool that was
    not forwarded is dropped; ``"all"`` forwards every tool (an explicit opt-in) and relays a returned call to a tool
    that is not read-tier only when ``Router.check`` on the request's tools executes it (DECISIONS "§7.2.4 graceful
    degradation, ``tools = "all"`` relays only checked calls"). ``max_tokens`` caps the caller's
    ``max_tokens``/``max_completion_tokens`` and is sent when the request names neither; exactly one limit is sent,
    named ``max_tokens_param`` (``"max_completion_tokens"`` for endpoints that reject ``max_tokens``, such as OpenAI's
    reasoning models). ``options`` are the operator's and apply last (a
    token limit among them replaces the cap)."""

    tools: Literal["read", "all"] = "read"
    max_tokens: int = Field(default=1024, ge=1)
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"

    @model_validator(mode="after")
    def _model_required(self) -> FallbackConfig:
        if not self.model:
            raise ValueError("[fallback_llm] needs `model`: the fallback LLM's model comes from the configuration "
                             "only (the caller's `model` is never forwarded)")  # fmt: skip
        return self


# --------------------------------------------------------------------------------------------------------------------
# The front door: [serve], [serve.auth], [serve.limits]
# --------------------------------------------------------------------------------------------------------------------

DEFAULT_TOKENS_ENV = "JEVTOOLS_SERVE_TOKENS"
"""The environment variable bearer tokens are read from when ``[serve.auth] tokens_env`` is not set."""
MIN_TOKEN_LENGTH = 16
"""Shortest bearer token accepted (a token is a shared secret: ``secrets.token_urlsafe(32)`` gives 43 characters)."""
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
"""Host header names always accepted (any port)."""
_PRINCIPAL = re.compile(r"[A-Za-z0-9_.@-]{1,64}")


class ServeConfigError(ConfigError):
    """The proxy refuses to start: malformed or missing bearer tokens, or a non-loopback bind without them. Messages
    name the variable and the entry, never a token. Raised inside a backend it propagates, as it did before
    :class:`~jevtools.errors.ConfigError` existed."""

    propagates_from_backend = True


def parse_tokens(text: str, *, source: str = DEFAULT_TOKENS_ENV) -> list[tuple[str, str]]:
    """``[(principal, token), …]`` from ``name:token,name:token`` (a token may contain ``:``) or a JSON object
    ``{"name": "token" | ["token", …]}`` (several tokens per name, for rotation). Blank text: no tokens. Names are
    1-64 of ``A-Z a-z 0-9 _ . @ -``; a token has at least :data:`MIN_TOKEN_LENGTH` characters and no whitespace or
    comma, and belongs to one name. ``source`` names the variable in errors, which never quote a token."""
    text = text.strip()
    if not text:
        return []
    pairs: list[tuple[str, Any]] = []
    if text.startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            raise ServeConfigError(f'{source}: not a JSON object (expected {{"name": "token"}} or name:token,…)')
        for name, value in doc.items():
            pairs.extend((str(name), token) for token in (value if isinstance(value, list) else [value]))
    else:
        for i, entry in enumerate(text.split(","), 1):
            name, sep, token = entry.strip().partition(":")
            if not sep:
                raise ServeConfigError(f"{source}: entry {i} is not name:token")
            pairs.append((name.strip(), token.strip()))
    out: list[tuple[str, str]] = []
    owner: dict[str, str] = {}
    for i, (name, token) in enumerate(pairs, 1):
        if not _PRINCIPAL.fullmatch(name):
            raise ServeConfigError(f"{source}: entry {i}: a name is 1-64 of A-Z a-z 0-9 _ . @ -")
        if not isinstance(token, str) or len(token) < MIN_TOKEN_LENGTH or any(c.isspace() or c == "," for c in token):
            raise ServeConfigError(f"{source}: entry {i} ({name}): a token is a string of at least {MIN_TOKEN_LENGTH} "
                                   "characters without whitespace or commas")  # fmt: skip
        if owner.setdefault(token, name) != name:
            raise ServeConfigError(f"{source}: entry {i} ({name}): the same token is also given to {owner[token]!r}")
        if (name, token) not in out:
            out.append((name, token))
    return out


class AuthConfig(_Model):
    """``[serve.auth]``: bearer tokens, read from an environment variable only, so that ``jevtools.toml`` can be
    committed. A token's name is the principal its client's pending cards are scoped to."""

    tokens_env: str | None = None
    """The variable holding the tokens (:func:`parse_tokens`). Unset: :data:`DEFAULT_TOKENS_ENV`, and no tokens
    when that variable is unset too. Set: the variable must hold tokens, or the proxy refuses to start."""

    @model_validator(mode="before")
    @classmethod
    def _no_inline_tokens(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and "tokens" in value:
            raise ValueError("[serve.auth] tokens are never read from the TOML; put them in an environment variable "
                             f"and name it with tokens_env (default {DEFAULT_TOKENS_ENV})")  # fmt: skip
        return value

    @property
    def env_name(self) -> str:
        """The variable tokens are read from."""
        return self.tokens_env or DEFAULT_TOKENS_ENV

    def load_tokens(self, env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
        """``[(principal, token), …]`` from the environment (``env``, default ``os.environ``). Raises
        :class:`ServeConfigError` on malformed tokens, and when ``tokens_env`` is configured but its variable is unset
        or blank (fail closed: the configuration asked for auth)."""
        environ = os.environ if env is None else env
        tokens = parse_tokens(environ.get(self.env_name, ""), source=self.env_name)
        if not tokens and self.tokens_env:
            raise ServeConfigError(f"[serve.auth] tokens_env = {self.tokens_env!r}, but that variable holds no tokens "
                                   "(name:token,name:token)")  # fmt: skip
        return tokens


class LimitsConfig(_Model):
    """``[serve.limits]``: request and concurrency limits. The defaults leave ordinary clients untouched."""

    max_body_bytes: int = Field(default=2 * 1024 * 1024, gt=0)
    """Request body size; a larger body is a 413 ``request_too_large``, enforced while reading."""
    max_messages: int = Field(default=1000, gt=0)
    """Messages per request (413 ``too_many_messages``); request observations (``jevtools.context.observations``)
    count with them (413 ``too_many_observations``)."""
    max_tools: int = Field(default=1024, gt=0)
    """Tools per request (413 ``too_many_tools``)."""
    max_request_sources: int = Field(default=16, gt=0)
    """Sources one request may supply in ``jevtools.sources`` (413 ``too_many_sources``)."""
    max_source_rows: int = Field(default=10_000, gt=0)
    """Rows of all request-supplied sources together (``jevtools.sources``; 413 ``too_many_source_rows``): every
    list item of every source counts (rows, ``paths``, ``match``…, each ``synonyms`` word and synonym), so splitting
    rows over many sources gets no further. Each distinct set of request sources builds and caches a router."""
    max_concurrency: int = Field(default=32, gt=0)
    """Chat completions in flight per process; beyond it a 429 ``server_busy`` with ``Retry-After: 1`` at once (no
    queue: OpenAI SDKs retry a 429 with backoff, and a queue would hold read bodies and connections)."""
    max_connections: int = Field(default=256, gt=0)
    """uvicorn's ``limit_concurrency``: open connections and tasks before uvicorn answers 503."""


DECISION_SINKS = ("logger", "stderr", "stdout", "off")
"""``[serve.log] decisions`` values that name a sink rather than a file (a file literally named so is ``./off``)."""


class LogConfig(_Model):
    """``[serve.log]``: the decision log, one JSON line per ``/v1/chat/completions`` request and per front-door
    refusal (:mod:`jevtools.serve.records`; DECISIONS "§7.2.4 the decision log"). No line holds an argument value or
    a hash of one, message text, a token or a profile secret."""

    decisions: str = "logger"
    """``logger`` (INFO on the ``jevtools.serve.decisions`` logger, which Python's default configuration drops),
    ``stderr``, ``stdout``, ``off``, or a file path (relative to ``jevtools.toml``), appended owner-only; an existing
    file must be a regular file of this user with no group or other permission bits, or the proxy refuses to start."""
    principal: Literal["name", "none"] = "name"
    """``name``: the bearer token's name (operator-assigned, never the token); ``none``: always null."""

    @field_validator("decisions")
    @classmethod
    def _decisions(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("[serve.log] decisions: logger | stderr | stdout | off | a file path")
        return value


class TracesConfig(_Model):
    """``[serve.traces]``: the trace store (:class:`~jevtools.trace_store.DirectoryTraceStore`). Unset ``path``: no
    store. Set: every decision the proxy answers is stored before the answer, signed under ``[serve]
    trace_key_env`` when set; a decision whose trace cannot be stored is not answered (503
    ``trace_store_unavailable``; DECISIONS "§7.2.4 the proxy stores every decision's trace before it answers")."""

    path: str | None = None
    """The store's root (relative to ``jevtools.toml``), made mode 0700 if missing; refused at startup when it is a
    symlink, another user's or writable by group or others. It holds conversation text: keep it private."""
    fsync: bool = True
    """Make each stored trace durable before the answer (``fsync`` the file and its directory)."""


class FrontDoorConfig(_Model):
    """``[serve]``: who may reach the proxy (Host allow-list, bearer tokens) and how much one request may cost, and
    what it records (``[serve.log]``, ``[serve.traces]``, ``trace_key_env``)."""

    allowed_hosts: list[str] = Field(default_factory=list)
    """Host header names accepted besides :data:`LOOPBACK_HOSTS` and the bind host (any port; IPv6 with or without
    brackets). ``"*"`` accepts any Host (behind a reverse proxy that checks it), which gives up the DNS-rebinding
    check."""
    insecure_no_auth: bool = False
    """Let ``jevtools serve`` bind a non-loopback host without tokens (as ``--insecure-no-auth``)."""
    id_key_env: str | None = None
    """The environment variable holding the key the ids of a decision with a secret mix in (``Router(id_key=...)``,
    DECISIONS "§3.5.1 / §14 secrets never leave the host"); never the key itself, so ``jevtools.toml`` can be
    committed. Unset: each process draws a random key, so the same call gets another idempotency key in another
    worker or after a restart. Set: the variable must hold at least :data:`MIN_TOKEN_LENGTH` characters, or the
    proxy refuses to start; give every worker that shares a pending store the same one."""
    feedback_key_env: str | None = None
    """The environment variable holding the key the proxy signs each ``feedback_log`` row with, the principal that
    answered the card included (:class:`~jevtools.feedback.FeedbackLog` ``key``; DECISIONS "§11.3 feedback rows are
    signed by the host"); never the key itself. ``jevtools tune --feedback LOG --key-env <the same variable>``
    certifies only from rows it signed. Unset: rows are unsigned, and ``jevtools tune`` certifies nothing from them
    without ``--trusted-log``. Set: at least :data:`MIN_TOKEN_LENGTH` characters, or the proxy refuses to start."""
    trace_key_env: str | None = None
    """The environment variable holding the key every stored trace is signed with (``Router(trace_key=...)``,
    DECISIONS "§3.9 signed traces"); never the key itself. ``jevtools verify <trace id> --store DIR --key-env <the
    same variable>`` checks them. It must be a key of its own: equal to, or a prefix of (or prefixed by), the id key,
    the feedback key or a bearer token, the proxy refuses to start. Set: at least :data:`MIN_TOKEN_LENGTH`
    characters, or the proxy refuses to start."""
    auth: AuthConfig = Field(default_factory=AuthConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    traces: TracesConfig = Field(default_factory=TracesConfig)

    def load_id_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """The id key from ``id_key_env`` (``env``, default ``os.environ``); ``None`` when ``id_key_env`` is unset.
        Raises :class:`ServeConfigError`, which never quotes the key, when the variable is unset or too short."""
        if not self.id_key_env:
            return None
        key = (os.environ if env is None else env).get(self.id_key_env, "").strip()
        if len(key) < MIN_TOKEN_LENGTH:
            raise ServeConfigError(f"[serve] id_key_env = {self.id_key_env!r}, but that variable does not hold a key "
                                   f"of at least {MIN_TOKEN_LENGTH} characters")  # fmt: skip
        return key

    def load_feedback_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """The feedback key from ``feedback_key_env`` (``env``, default ``os.environ``); ``None`` when it is unset.
        Raises :class:`ServeConfigError`, which never quotes the key, when the variable is unset or too short."""
        if not self.feedback_key_env:
            return None
        key = (os.environ if env is None else env).get(self.feedback_key_env, "").strip()
        if len(key) < MIN_TOKEN_LENGTH:
            raise ServeConfigError(f"[serve] feedback_key_env = {self.feedback_key_env!r}, but that variable does not "
                                   f"hold a key of at least {MIN_TOKEN_LENGTH} characters")  # fmt: skip
        return key

    def load_trace_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """The trace key from ``trace_key_env`` (``env``, default ``os.environ``); ``None`` when it is unset. Raises
        :class:`ServeConfigError`, which never quotes the key, when the variable is unset or too short."""
        if not self.trace_key_env:
            return None
        key = (os.environ if env is None else env).get(self.trace_key_env, "").strip()
        if len(key) < MIN_TOKEN_LENGTH:
            raise ServeConfigError(f"[serve] trace_key_env = {self.trace_key_env!r}, but that variable does not hold "
                                   f"a key of at least {MIN_TOKEN_LENGTH} characters")  # fmt: skip
        return key


def distinct_trace_key(trace_key: str | None, others: Mapping[str, str | None], tokens: Sequence[str]) -> None:
    """Refuse (:class:`ServeConfigError`, quoting no value) a trace key equal to, a prefix of or prefixed by another
    key (``others``: name → key) or a bearer token: a client holding a token equal to the trace key could sign traces
    the operator's audit then trusts."""
    if not trace_key:
        return

    def related(a: str, b: str) -> bool:
        return a.startswith(b) or b.startswith(a)

    for name, other in others.items():
        if other and related(trace_key, other):
            raise ServeConfigError(f"[serve] trace_key_env: the trace key must be a key of its own, not related to the "
                                   f"{name} (equal, or one a prefix of the other)")  # fmt: skip
    if any(related(trace_key, token) for token in tokens):
        raise ServeConfigError("[serve] trace_key_env: the trace key must be a key of its own, not related to a bearer "
                               "token (equal, or one a prefix of the other)")  # fmt: skip


def host_name(value: str | None) -> str:
    """The normalized host of a Host header or an allow-list entry: lowercase, without port or trailing dot, an IPv6
    address in brackets (``::1`` and ``[::1]:8787`` are both ``[::1]``). ``""`` for a missing or empty one."""
    host = (value or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end > 0 else ""
    if host.count(":") > 1:  # a bare IPv6 address (allow-list entries, bind hosts)
        return f"[{host}]"
    return host.partition(":")[0].rstrip(".")


def is_loopback_host(host: str) -> bool:
    """Whether binding ``host`` serves only this machine: ``localhost`` or a loopback address (127.0.0.0/8,
    ``::1``). Wildcards (``0.0.0.0``, ``::``), other addresses and other names are not."""
    name = host.strip().strip("[]").lower().rstrip(".")
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


# --------------------------------------------------------------------------------------------------------------------
# ServeConfig
# --------------------------------------------------------------------------------------------------------------------


class ServeConfig(_Model):
    """The proxy's configuration (``jevtools.toml``, spec §7.2.4)."""

    model_name: str = "jevtools"
    backend: BackendConfig = Field(default_factory=BackendConfig)
    policy: str | None = None
    calibrators: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    sources: list[SourceConfig] = Field(default_factory=list)
    text_llm: EndpointConfig | None = None
    filler: EndpointConfig | None = None
    escalator: EndpointConfig | None = None
    fallback_llm: FallbackConfig | None = None
    feedback_log: str | None = None
    """A JSONL :class:`~jevtools.feedback.FeedbackLog` (relative to the config file): each confirm card the proxy
    resumes is logged with the user's verdict, for ``jevtools tune --feedback`` (§11.3); signed, with the principal
    that answered, when ``[serve] feedback_key_env`` names a key."""
    pending_ttl_s: float = 900.0
    """How long the pending store keeps a CONFIRM/CLARIFY card (its ``ttl``). The consumption marks that keep a late
    twin of a consumed card from being stored are kept at least 15 minutes whatever this value (DECISIONS "§7.2.4
    consumption marks outlive the store's ttl")."""
    max_routers: int = 32
    """Base routers kept per distinct set of per-request sources (least recently used dropped first)."""
    dev: bool = False
    """Development mode. Off (the default), a backend that is an offline test double (the LexicalSimulator, a
    ScriptedBackend: :func:`~jevtools.backends.base.is_test_double`) never executes a non-read call: the call comes
    back as a confirm card (rule ``P9.<tier>.test_double``). ``dev = true`` or ``jevtools serve --dev`` lifts that."""
    request_overrides: list[str] = Field(default_factory=lambda: list(DEFAULT_REQUEST_OVERRIDES))
    """Context fields a request's ``jevtools.context`` may set (:data:`DEFAULT_REQUEST_OVERRIDES`; any of
    ``now, tz, locale, user, shareable, secret_fields, include_system, observations``). A request naming another
    field is a 400 ``jevtools_context_not_allowed``. ``shareable`` only narrows ``[context]``'s and ``secret_fields``
    only adds to it; ``trusted_tools``, ``sources`` and the other host fields can never be listed."""
    request_user_fields: list[str] = Field(default_factory=list)
    """``[context].user`` fields a tool from a request may bind through ``default_from: user.<field>`` (a derived or
    secret slot, or a default) besides those Jev sees (``shareable`` and not secret). The call comes back to the
    client, so without this list a client could read every profile field the operator withheld from Jev; a tool
    naming another field is a 400 ``jevtools_bad_tool``. The value is still never shown to Jev. A request that sends
    its own ``user`` reads only that."""
    serve: FrontDoorConfig = Field(default_factory=FrontDoorConfig)
    """``[serve]``: Host allow-list, bearer tokens (``[serve.auth]``) and limits (``[serve.limits]``)."""
    _base_dir: Path | None = PrivateAttr(default=None)

    @field_validator("backend", mode="before")
    @classmethod
    def _backend(cls, value: Any) -> Any:
        return {"type": value} if isinstance(value, str) else value

    @field_validator("request_overrides")
    @classmethod
    def _request_overrides(cls, value: list[str]) -> list[str]:
        unknown = [f for f in value if f not in OVERRIDE_FIELDS]
        if unknown:
            host = [f for f in unknown if f in HOST_FIELDS]
            note = f" ({', '.join(host)}: host configuration, never set by a request)" if host else ""
            raise ValueError(f"unsupported request_overrides field(s) {unknown}{note}; allowed: "
                             f"{', '.join(OVERRIDE_FIELDS)}")  # fmt: skip
        return list(dict.fromkeys(value))

    @field_validator("fallback_llm", mode="before")
    @classmethod
    def _fallback_llm(cls, value: Any) -> Any:
        # An EndpointConfig (this field's type before FallbackConfig) is revalidated as one, `model` rule included.
        if isinstance(value, EndpointConfig) and not isinstance(value, FallbackConfig):
            return value.model_dump()
        return value

    @field_validator("context")
    @classmethod
    def _context(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(value) - set(CONTEXT_DEFAULTS))
        if unknown:
            raise ValueError(f"unsupported [context] field(s) {unknown}; allowed: {', '.join(CONTEXT_DEFAULTS)}")
        return value

    @property
    def base_dir(self) -> Path | None:
        """The directory relative paths resolve against (the TOML file's directory)."""
        return self._base_dir

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, base_dir: str | os.PathLike[str] | None = None) -> ServeConfig:
        """Validate a configuration mapping."""
        config = cls.model_validate(dict(data))
        config._base_dir = Path(base_dir) if base_dir is not None else None
        return config

    @classmethod
    def from_toml_text(cls, text: str, *, base_dir: str | os.PathLike[str] | None = None) -> ServeConfig:
        """Parse ``jevtools.toml`` content."""
        return cls.from_dict(load_toml(text), base_dir=base_dir)

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str]) -> ServeConfig:
        """Load ``jevtools.toml``; relative paths inside resolve against its directory."""
        file = Path(path)
        return cls.from_toml_text(file.read_text(encoding="utf-8"), base_dir=file.parent)

    def resolve(self, path: str) -> Path:
        """``path`` relative to the configuration file."""
        p = Path(path)
        return p if p.is_absolute() or self._base_dir is None else self._base_dir / p

    # -- builders -----------------------------------------------------------------------------------------------

    def build_backend(self, env: Mapping[str, str] | None = None) -> Backend:
        """The Jev backend."""
        return self.backend.build(env)

    def build_policy(self) -> Policy:
        """The policy file, or the Appendix B defaults."""
        return Policy.from_toml(self.resolve(self.policy)) if self.policy else Policy()

    def build_calibrators(self) -> dict[str, IsotonicCalibrator]:
        """The calibrators written by ``jevtools tune`` (none when not configured)."""
        if not self.calibrators:
            return {}
        from jevtools.eval.tuning import load_calibrators

        return load_calibrators(self.resolve(self.calibrators))

    def build_sources(self) -> list[Any]:
        """The configured sources."""
        return [build_source(spec, base_dir=self._base_dir) for spec in self.sources]

    def build_context(self, sources: Sequence[Any] = ()) -> Context:
        """The base context of every request: ``[context]`` defaults plus ``sources``."""
        return Context.model_validate({**self.context, "sources": list(sources)})

    def _endpoint(self, cfg: EndpointConfig | None, cls: Callable[..., Any]) -> Any:
        return cls(cfg.model, **cfg.client_kwargs()) if cfg is not None else None

    def build_text_llm(self) -> OpenAICompatibleTextLLM | None:
        """The text LLM for abstain handoffs (``None`` when not configured)."""
        return self._endpoint(self.text_llm, OpenAICompatibleTextLLM)  # type: ignore[no-any-return]

    def build_filler(self) -> OpenAICompatibleFiller | None:
        """The FILL endpoint (``None`` when not configured)."""
        return self._endpoint(self.filler, OpenAICompatibleFiller)  # type: ignore[no-any-return]

    def build_feedback(self, key: bytes | str | None = None) -> FeedbackLog | None:
        """The configured feedback log, if any (``key``: the rows' signing key, :class:`FeedbackLog`)."""
        return FeedbackLog(self.resolve(self.feedback_log), key=key) if self.feedback_log else None

    def build_trace_store(self) -> DirectoryTraceStore | None:
        """The ``[serve.traces]`` store (``None`` when ``path`` is unset). Touches nothing: the proxy checks it at
        startup (:meth:`~jevtools.trace_store.DirectoryTraceStore.check`)."""
        traces = self.serve.traces
        return DirectoryTraceStore(self.resolve(traces.path), fsync=traces.fsync) if traces.path else None

    def decision_sink(self) -> str | Path:
        """``[serve.log] decisions``: a sink name (:data:`DECISION_SINKS`), or the log file's path."""
        value = self.serve.log.decisions.strip()
        return value if value in DECISION_SINKS else self.resolve(value)

    def build_escalator(self) -> OpenAICompatibleEscalator | None:
        """The escalation endpoint (``None`` when not configured)."""
        return self._endpoint(self.escalator, OpenAICompatibleEscalator)  # type: ignore[no-any-return]


__all__ = [
    "CONTEXT_DEFAULTS",
    "DECISION_SINKS",
    "DEFAULT_REQUEST_OVERRIDES",
    "DEFAULT_TOKENS_ENV",
    "KEY_GUESSES",
    "LOOPBACK_HOSTS",
    "MIN_TOKEN_LENGTH",
    "AuthConfig",
    "BackendConfig",
    "EndpointConfig",
    "FallbackConfig",
    "FrontDoorConfig",
    "LimitsConfig",
    "LogConfig",
    "ServeConfig",
    "ServeConfigError",
    "SourceConfig",
    "SourceType",
    "TracesConfig",
    "build_source",
    "build_sources",
    "distinct_trace_key",
    "guess_key",
    "host_name",
    "is_loopback_host",
    "load_object",
    "parse_tokens",
    "request_sources",
]
