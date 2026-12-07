"""``jevtools serve``: the OpenAI-compatible proxy (spec §7.2.4).

:class:`ServeConfig` (``jevtools.toml``) needs no extra; :func:`create_app` and :func:`run` need the ``serve``
extra (``starlette``, ``uvicorn``) and are imported on first use. Pending CONFIRM/CLARIFY handles live in a
:class:`PendingStore` (the protocol the adapters use too, :mod:`jevtools.adapters.pending`); pass a shared one to
``create_app(store=…)`` to share it across workers (it must define ``atomic()``:
:class:`~jevtools.adapters.pending.SharedPendingStore`; :class:`~jevtools.adapters.pending_sqlite.SqlitePendingStore`
for workers on one host, your own over a database or Redis across hosts), and give them one ``[serve] id_key_env``
so that a decision holding a secret gets the same ids, and the same idempotency key, in every worker, and the cards
of one call are linked across them.

Serving ``create_app`` with your own uvicorn or gunicorn skips what :func:`run` does at startup: it does not refuse a
non-loopback bind without tokens, and the Host allow-list holds only ``localhost``, ``127.0.0.1`` and ``[::1]``. Set
``[serve] allowed_hosts`` (or pass ``bind_host``) to the names your clients use, else every other Host is a 400
``invalid_host`` (logged once), and set bearer tokens (``JEVTOOLS_SERVE_TOKENS`` or ``[serve.auth] tokens_env``)
whenever the app is reachable from another machine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jevtools.adapters.pending import InMemoryPendingStore, PendingStore
from jevtools.serve.config import (
    BackendConfig,
    EndpointConfig,
    FallbackConfig,
    ServeConfig,
    SourceConfig,
    build_sources,
)

if TYPE_CHECKING:
    from jevtools.serve.app import create_app, run

__all__ = [
    "BackendConfig",
    "EndpointConfig",
    "FallbackConfig",
    "InMemoryPendingStore",
    "PendingStore",
    "ServeConfig",
    "SourceConfig",
    "build_sources",
    "create_app",
    "run",
]


def __getattr__(name: str) -> Any:
    if name in ("create_app", "run"):
        from jevtools.serve import app

        return getattr(app, name)
    raise AttributeError(f"module 'jevtools.serve' has no attribute {name!r}")
