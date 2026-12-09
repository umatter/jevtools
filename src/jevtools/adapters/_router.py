"""Shared adapter plumbing: the router that serves a request's tool list, and context overrides.

Framework adapters receive the tool list with every request (OpenAI ``tools``, LangChain ``bind_tools``, Pydantic AI
``function_tools``). The host's :class:`~jevtools.router.Router` stays authoritative for every tool it already
knows (its catalog may carry sidecars, ``Annotated`` markers and sources the request cannot express); tools it does
not know are compiled from the request's definitions. A request naming exactly the router's tools uses the router
itself; any other tool set gets a derived router (same backend, policy, context, Filler, Escalator, text LLM,
limits, calibrators), cached per router and tool set so pending click-resumes find their in-memory state again.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from jevtools.canonical import jsonable, sha256_of
from jevtools.context import HOST_FIELDS, OVERRIDE_FIELDS, Context
from jevtools.errors import JevtoolsError
from jevtools.router import Router
from jevtools.spec.catalog import Catalog, to_raw
from jevtools.spec.ingest import RawTool

_DERIVED: weakref.WeakKeyDictionary[Router, dict[str, Router]] = weakref.WeakKeyDictionary()
_LOCK = threading.Lock()
MAX_DERIVED = 64
"""Derived routers kept per base router (oldest dropped first)."""

CONTEXT_FIELDS = OVERRIDE_FIELDS
"""Context fields a request may override (``extra_body.jevtools.context``, ``configurable.jev_context``…); a host
may allow fewer (:func:`merge_context` ``allowed``). ``shareable`` only ever narrows."""


class ContextOverrideError(JevtoolsError, ValueError):
    """A context override names fields its host does not let a request set (``jevtools serve``:
    ``request_overrides``). ``fields`` are the refused names, ``allowed`` what the host allows."""

    propagates_from_backend = False

    def __init__(self, fields: Sequence[str], allowed: Sequence[str]) -> None:
        self.fields = tuple(fields)
        self.allowed = tuple(allowed)
        super().__init__(f"context field(s) {list(self.fields)} may not be set by a request here; allowed: "
                         f"{', '.join(self.allowed) or 'none'}")  # fmt: skip


OUTPUT_TOOL_XJEV: dict[str, Any] = {"risk": "read"}
"""Tool-level ``x-jev`` of output tools (Pydantic AI ``final_result``, a LangChain ``with_structured_output``
schema): returning the run's result has no side effect."""


def as_output_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    """An OpenAI function tool marked as an output tool (:data:`OUTPUT_TOOL_XJEV`), unless its definition already
    declares a ``risk`` (in the function's or the parameters' ``x-jev``)."""
    function = dict(tool.get("function") or {})
    declared = [function.get("x-jev"), tool.get("x-jev"), (function.get("parameters") or {}).get("x-jev")]
    if any(isinstance(x, Mapping) and "risk" in x for x in declared):
        return dict(tool)
    function["x-jev"] = {**dict(function.get("x-jev") or {}), **OUTPUT_TOOL_XJEV}
    return {**tool, "function": function}


def _raw_doc(raw: RawTool) -> dict[str, Any]:
    return {"name": raw.name, "description": raw.description, "parameters": jsonable(raw.parameters),
            "x-jev": jsonable(raw.tool_xjev), "meta": jsonable(raw.meta_xjev)}  # fmt: skip


def router_for(router: Router, tools: Sequence[Any] | None) -> Router:
    """The router that serves ``tools`` (OpenAI/MCP tool dicts, callables, pydantic models, LangChain tools
    converted to OpenAI dicts): ``router`` itself when the names match its catalog, else a cached derived router
    whose catalog keeps the router's compiled definition of every known tool and compiles the others."""
    if not tools:
        return router
    raws = [to_raw(t) for t in tools]
    names = [raw.name for raw in raws]
    if set(names) == set(router.catalog.names) and len(names) == len(router.catalog):
        return router
    known = {raw.name: raw for raw in router.catalog.raw}
    merged = [known.get(raw.name, raw) for raw in raws]
    key = sha256_of([_raw_doc(raw) if raw.name not in known else raw.name for raw in merged])
    with _LOCK:
        cache = _DERIVED.setdefault(router, {})
        derived = cache.get(key)
        if derived is not None:
            return derived
    catalog = Catalog(merged, sidecar=router.catalog.sidecar, sources=router.catalog.sources)
    derived = derive_router(router, catalog)
    with _LOCK:
        cache = _DERIVED.setdefault(router, {})
        cache.setdefault(key, derived)
        while len(cache) > MAX_DERIVED:
            cache.pop(next(iter(cache)))
        return cache[key]


def derive_router(router: Router, catalog: Catalog) -> Router:
    """A router like ``router`` over another catalog (a custom ``revalidate`` hook is kept; the default one is
    rebound to the new router). It shares ``router``'s ``pending_store`` (and ``id_key``), so its spent ids, resume
    claims and call cards are the store's, as the base router's are (DECISIONS "§7.2.4 pending cards across
    processes")."""
    revalidate = router.revalidate
    custom = getattr(revalidate, "__self__", None) is not router
    store = getattr(router, "pending_store", None)
    return type(router)(
        catalog,
        backend=router.backend,
        policy=router.policy,
        context=router.context,
        filler=router.filler,
        escalator=router.escalator,
        text_llm=router.text_llm,
        limits=router.limits,
        trace_store=router.trace_store,
        estimator=router.estimator,
        calibrators=router.calibrators,
        revalidate=revalidate if custom else None,
        store_bodies=router.store_bodies,
        test_double_cap=router.test_double_cap,
        id_key=router.id_key,
        trace_key=router.trace_key,
        feedback=router.feedback,
        **({"pending_store": store} if store is not None else {}),
    )


def merge_context(
    base: Context | None,
    override: Context | Mapping[str, Any] | None,
    *,
    allowed: Collection[str] | None = None,
) -> Context | None:
    """``override`` applied over ``base``: a :class:`Context` (host code) replaces it; a mapping (a request) updates
    the fields in :data:`CONTEXT_FIELDS` (validated through ``Context``), only those in ``allowed`` when it is given
    (others raise :class:`ContextOverrideError`). Messages, sources and ``trusted_tools`` always stay the base's (the
    conversation comes from the request; sources and trust are host configuration,
    :data:`~jevtools.context.HOST_FIELDS`).

    A mapping only *narrows* ``shareable`` (:func:`narrow_shareable`): ``None`` keeps the base's, a list keeps the
    fields the base already shares, so no request can send a profile field the host withheld. Secret fields stay out
    of the Jev state whatever ``shareable`` says (:func:`~jevtools.plan.secret_user_fields`), and ``secret_fields``
    only grows: a request's are added to the base's.
    """
    if override is None:
        return base
    if isinstance(override, Context):
        return override
    if not isinstance(override, Mapping):
        raise TypeError(f"a context override must be an object, not {type(override).__name__}")
    names = CONTEXT_FIELDS if allowed is None else tuple(f for f in CONTEXT_FIELDS if f in allowed)
    unknown = sorted(set(override) - set(CONTEXT_FIELDS))
    if unknown:
        host = [f for f in unknown if f in HOST_FIELDS]
        note = f"; {', '.join(host)} {'is' if len(host) == 1 else 'are'} set by the host, never by a request"
        raise ValueError(f"unsupported context field(s) {unknown}{note if host else ''}; allowed: "
                         f"{', '.join(names) or 'none'}")  # fmt: skip
    refused = [f for f in CONTEXT_FIELDS if f in override and f not in names]
    if refused:
        raise ContextOverrideError(refused, names)
    parsed = Context.model_validate(dict(override))
    update = {k: getattr(parsed, k) for k in override}
    base = base or Context()
    if "shareable" in update:
        update["shareable"] = narrow_shareable(base.shareable, update["shareable"])
    if "secret_fields" in update:  # a request may declare more secrets, never take the host's back
        update["secret_fields"] = tuple(dict.fromkeys([*base.secret_fields, *update["secret_fields"]]))
    merged = base.model_copy(update=update)
    if "now" in update or "tz" in update:
        try:  # a ``now`` that does not convert to the zone (year 9999 at -23:59 into Europe/Zurich) fails here
            merged.current_time()
        except (OverflowError, ValueError, KeyError) as exc:
            raise ValueError(f"now {merged.now} does not convert to tz {merged.timezone_name!r}: {exc}") from None
    return merged


def narrow_shareable(base: Sequence[str] | None, requested: Sequence[str] | None) -> tuple[str, ...] | None:
    """The ``shareable`` an override leaves: ``base`` when it asks for nothing (``None`` means "no change", not
    "every field"), else the requested fields that ``base`` shares (``base`` ``None`` shares every field but
    secrets), in the request's order without duplicates."""
    if requested is None:
        return tuple(base) if base is not None else None
    return tuple(f for f in dict.fromkeys(requested) if base is None or f in base)


__all__ = [
    "CONTEXT_FIELDS",
    "MAX_DERIVED",
    "OUTPUT_TOOL_XJEV",
    "ContextOverrideError",
    "as_output_tool",
    "derive_router",
    "merge_context",
    "narrow_shareable",
    "router_for",
]
