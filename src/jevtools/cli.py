"""The ``jevtools`` command line (spec §7.5, §3.9, §8.7, §7.2.4).

.. code-block:: text

    jevtools lint <catalog.json> [--sidecar jevtools.json] [--sources sources.toml] [--filler] [--strict]
    jevtools explain <trace.json | trace id> [--store DIR] [--policy policy.toml]
    jevtools verify <trace.json | trace id> [--store DIR [--key-env VAR | --trusted-store]] [--catalog catalog.json]
                    [--sidecar …] [--sources …] [--context ctx.json] [--policy policy.toml] [--card card_trace.json]
                    [--calibrators …] [--key-env VAR]
    jevtools probe [--backend auto] [--allow-offline] [--path limits.json] [--no-write] [--no-smoke]
    jevtools serve [--config jevtools.toml] [--host 127.0.0.1] [--port 8787] [--dev] [--insecure-no-auth]
    jevtools eval <dataset.jsonl> [--backend auto] [--allow-offline] [--policy …] [--calibrators …] [--replays N]
                                  [--out report.json] [--no-traces]
    jevtools tune <report.json> [--out DIR] [--policy base.toml] [--alpha write=0.01 …] [--method cp|crc]
                                [--calibrate | --held-out report.json]
    jevtools tune --feedback LOG [--key-env VAR | --trusted-log] [--principal NAME …] [--check 0.2] [--out DIR] …
    jevtools fixtures [--update] [--dir tests/golden] [--case NAME …]
    jevtools bench bfcl [--data DIR] [--download [--ref main]] [--categories c1,c2 | all] [--limit N]
                        [--backend oracle|sim|auto|typesafe|openrouter_decisions|…] [--risk read|infer] [--out F]
    jevtools bench app [--domains inbox,crm,…] [--dir DIR] [--backend oracle|sim|auto|…] [--tags] [--replays N]
                       [--controls] [--out F]

``lint`` prints one line per tool and per slot (``name  description  stakes  STATUS  note``) plus the description
overlap check, and exits 1 when any check is an ERROR (``--strict``: also WARN/WEAK). ``explain`` renders a trace for
humans (bindings, factors, composition, the rule that fired). ``verify`` re-checks a trace with the model out of the
loop (``jt.verify``); with ``--store DIR`` both read a trace by id from a
:class:`~jevtools.trace_store.DirectoryTraceStore` (``jevtools serve``'s ``[serve.traces]``), every record under the id,
and ``verify`` follows a click's card chain, failing when the card cannot be established; ``verify --store`` needs
``--key-env`` (the store's trace key) or ``--trusted-store`` (a store you audited). ``eval`` runs a labelled dataset
(§11.2) and ``tune`` writes a tuned ``policy.toml`` (§11.3). ``fixtures`` regenerates (``--update``) or checks the
golden conformance fixtures of §10.2; it runs from a repository checkout (the case definitions live in
``tests/golden/cases.py``). ``probe``, ``serve``, ``eval``, ``tune`` and ``fixtures`` import their modules lazily.

Catalog files: an OpenAI tools list, an MCP ``tools/list`` result (``{"tools": [...]}``, optionally inside a
JSON-RPC ``result``) or a list of MCP tools. Source files (JSON, TOML or YAML): ``{"sources": [...]}``, a list, or
``[sources.<name>]`` tables of source specs (:mod:`jevtools.sources.specs`, the format of ``jevtools.toml``): each
entry has ``name``, ``provides`` and optionally ``type``/``kind`` (``registry`` | ``files`` | ``provider`` |
``source``), ``key``, ``label``, ``describe``, ``match``, ``attrs``, ``retriever``, ``k``, ``hierarchy``, ``channel``
and the data (``rows``, ``path``/``rows_file`` for registries, ``paths``/``paths_file`` for file indexes). Entries
without data are enough for ``lint`` (inference needs names and tags only).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from jevtools._compat import load_toml
from jevtools.errors import CatalogError, JevtoolsError
from jevtools.linting import K_DILUTION, OVERLAP_WARN, describe_slot, jaccard, verb_problem
from jevtools.linting import lint as lint_report
from jevtools.policy import Policy, Tier
from jevtools.sources.specs import build_sources as _build_sources
from jevtools.sources.specs import source_specs
from jevtools.spec.catalog import Catalog
from jevtools.spec.ingest import mcp_tools
from jevtools.spec.sidecar import Sidecar, load_sidecar

# --------------------------------------------------------------------------------------------------------------------
# File loading
# --------------------------------------------------------------------------------------------------------------------


def _load_data(path: str | Path) -> Any:
    """JSON, TOML (``.toml``) or YAML (``.yaml``/``.yml``; needs PyYAML)."""
    file = Path(path)
    text = file.read_text(encoding="utf-8")
    suffix = file.suffix.lower()
    if suffix == ".toml":
        return load_toml(text)
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-untyped]
        except ModuleNotFoundError as exc:
            raise JevtoolsError("YAML files need PyYAML: pip install 'jevtools[yaml]'") from exc
        return yaml.safe_load(text)
    return json.loads(text)


def load_tools(path: str | Path) -> list[Any]:
    """The tool definitions of a catalog file (OpenAI tools, an MCP ``tools/list`` result or a list of MCP tools)."""
    data = _load_data(path)
    if isinstance(data, Mapping) and isinstance(data.get("result"), Mapping):
        data = data["result"]
    if isinstance(data, Mapping) and "tools" in data:
        return list(mcp_tools(data))
    if isinstance(data, list):
        return data
    raise CatalogError(f"{path}: expected a list of tools or a tools/list result")


def load_source_specs(path: str | Path) -> list[dict[str, Any]]:
    """Source entries of a sources file (JSON, TOML or YAML; see :mod:`jevtools.sources.specs`), with file paths
    (``path``, ``rows_file``, ``paths_file``) resolved against the file's directory."""
    try:
        specs = source_specs(_load_data(path))
    except ValueError as exc:
        raise JevtoolsError(f"{path}: {exc}") from None
    return [_resolve_path(spec, Path(path).parent) for spec in specs]


def _resolve_path(spec: dict[str, Any], base: Path) -> dict[str, Any]:
    for key in ("path", "rows_file", "paths_file"):
        if isinstance(spec.get(key), str) and not Path(spec[key]).is_absolute():
            spec[key] = str(base / spec[key])
    return spec


def build_sources(specs: Iterable[Mapping[str, Any]]) -> list[Any]:
    """Source objects for the entries that carry data (:func:`jevtools.sources.specs.build_sources`); entries
    without data stay descriptors (``{"name", "provides"}``), enough for catalog inference."""
    try:
        return _build_sources(list(specs), descriptors=True)
    except ValueError as exc:  # pydantic's ValidationError is a ValueError too
        raise JevtoolsError(f"bad source entry: {exc}") from None


def load_catalog(path: str | Path, *, sidecar: str | None = None, sources: Sequence[Any] = ()) -> Catalog:
    """A compiled catalog from a catalog file, an optional sidecar and sources."""
    return Catalog.from_any(load_tools(path), sidecar=sidecar, sources=list(sources))


def load_context(path: str | Path) -> Any:
    """A :class:`~jevtools.context.Context` from JSON/TOML/YAML: ``messages``, ``now`` (ISO), ``tz``, ``locale``,
    ``user``, ``shareable``, ``include_system``, ``observations`` and ``sources`` (entries as in sources files)."""
    from jevtools.context import Context

    loaded = _load_data(path)
    if not isinstance(loaded, Mapping):
        raise JevtoolsError(f"{path}: expected a context object, got {type(loaded).__name__}")
    data = dict(loaded)
    raw = data.pop("sources", None)
    specs = [_resolve_path(spec, Path(path).parent) for spec in source_specs(raw)] if raw else []
    data.pop("entities", None)
    if isinstance(data.get("now"), str):
        data["now"] = datetime.fromisoformat(data["now"].replace("Z", "+00:00"))
    return Context.model_validate({**data, "sources": build_sources(specs)})


def load_trace(path: str | Path) -> Any:
    """A :class:`~jevtools.trace.Trace` from a trace document (or a document with a ``trace`` key)."""
    from jevtools.trace import Trace

    data = _load_data(path)
    if isinstance(data, Mapping) and "trace" in data and "trace_id" not in data:
        data = data["trace"]
    if not isinstance(data, Mapping):
        raise JevtoolsError(f"{path}: expected a trace object, got {type(data).__name__}")
    return Trace.from_doc(data)


# --------------------------------------------------------------------------------------------------------------------
# lint (§7.5): the checks live in jevtools.linting (``jt.lint``)
# --------------------------------------------------------------------------------------------------------------------


def lint(
    tools: Sequence[Any],
    *,
    sidecar: Sidecar | None = None,
    source_specs: Sequence[Mapping[str, Any]] | None = None,
    filler: bool = False,
    policy: Policy | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Lint a tool list (§7.5): the report lines and the count of each status (every finding counts, see
    :func:`jevtools.linting.lint`)."""
    report = lint_report(tools, sidecar=sidecar, source_specs=source_specs, filler=filler, policy=policy)
    return report.render(), report.counts


def _cmd_lint(args: argparse.Namespace, out: TextIO) -> int:
    sidecar = load_sidecar(args.sidecar) if args.sidecar else None
    specs = load_source_specs(args.sources) if args.sources else None
    policy = Policy.from_toml(args.policy) if args.policy else None
    lines, counts = lint(load_tools(args.catalog), sidecar=sidecar, source_specs=specs, filler=args.filler,
                         policy=policy)  # fmt: skip
    for line in lines:
        print(line, file=out)
    print(f"{counts['ERROR']} error(s), {counts['WARN']} warning(s), {counts['WEAK']} weak", file=out)
    if counts["ERROR"]:
        return 1
    return 1 if args.strict and (counts["WARN"] or counts["WEAK"]) else 0


# --------------------------------------------------------------------------------------------------------------------
# explain
# --------------------------------------------------------------------------------------------------------------------

RULE_TEXT: dict[str, str] = {
    "P0": "a Jev call failed after retries and isolation: fail closed",
    "P1": "the tool Choice says no tool is needed",
    "P2": "the tool Choice says no listed tool can do this",
    "P3": "suspected injection or a channel violation: refuse",
    "P4": "the request does not authorize the action",
    "P5": "the tool choice is ambiguous",
    "P6": "the chosen tool could not be speculated (a required value is missing)",
    "P7": "a slot's shape needs attention (missing, out of pool, uncovered text, uncertain flag)",
    "P8": "the bindings are inconsistent (presence, order, joint, constraints or schema)",
    "P9": "the call confidence was compared with the tier thresholds",
    "P10": "the loop is done",
}


def _p(x: Any) -> str:
    return "—" if x is None else f"{float(x):.4f}".rstrip("0").rstrip(".") if isinstance(x, (int, float)) else str(x)


def _value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value


def explain(trace: Any, policy: Policy | None = None) -> str:
    """A human-readable explanation of a trace: outcome and rule, tool distribution, bindings with provenance,
    gates, factors, the composition and the thresholds it was compared with."""
    lines: list[str] = []
    out = lines.append
    outcome = trace.outcome
    out(f"Decision {trace.decision_id}  (trace {trace.trace_id}, {trace.spec})")
    created = trace.created_at.strftime("%Y-%m-%dT%H:%M:%SZ") if trace.created_at else "?"
    out(f"Created {created}  policy {trace.policy.get('version')}  catalog {trace.catalog_sha256[:19]}…")
    rule = str(outcome.get("rule", ""))
    prefix = rule.split(".", 1)[0]
    out("")
    out(f"Outcome: {outcome.get('value')}  —  rule {rule}")
    if prefix in RULE_TEXT:
        out(f"  {RULE_TEXT[prefix]}")
    details = [f"{k} {outcome[k]}" for k in ("bottleneck", "shape", "reason") if outcome.get(k)]
    if outcome.get("caps"):
        details.append("caps " + ", ".join(outcome["caps"]))
    if details:
        out("  " + ", ".join(details))
    if trace.resumed_from:
        out(f"  resumed from {trace.resumed_from}")
    tool = trace.tool
    if tool:
        alternatives = ", ".join(f"{k} {_p(v)}" for k, v in sorted(tool.get("alternatives", {}).items(),
                                                                     key=lambda kv: -kv[1]))  # fmt: skip
        out("")
        out(f"Tool: {tool['chosen']}  p={_p(tool.get('p'))}" + (f"  (alternatives: {alternatives})" if alternatives
                                                                 else ""))  # fmt: skip
        if tool.get("call_map") and tool["call_map"] != tool["chosen"]:
            out(f"  call MAP disagrees: {tool['call_map']}")
    if trace.call:
        args = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in (trace.call.get("arguments") or {}).items()
        )
        out(f"Call: {trace.call.get('name')}({args})")
    if trace.idempotency_key:
        out(f"  idempotency key {trace.idempotency_key}")
    if trace.bindings:
        out("")
        out("Bindings:")
        for name, b in trace.bindings.items():
            shown = b.get("label") or (_value(b.get("value")) if b.get("value") is not None else b.get("bottom"))
            out(f"  {name} = {shown}  p={_p(b.get('p'))}  channel={b.get('channel')}  shape={b.get('shape')}")
            origin = [f"qid {b['qid']}" if b.get("qid") else "", f"family {b['family']}" if b.get("family") else "",
                      f"normalizer {b['normalizer']}" if b.get("normalizer") else ""]  # fmt: skip
            prov = b.get("prov") or {}
            mention = prov.get("mention") if isinstance(prov, Mapping) else None
            if isinstance(mention, Mapping) and mention.get("text"):
                origin.append(f'from "{mention["text"]}"')
            if isinstance(prov, Mapping) and prov.get("extractor"):
                origin.append(f"extractor {prov['extractor']}")
            if isinstance(prov, Mapping) and prov.get("source"):
                origin.append(f"source {prov['source']}")
            origin = [o for o in origin if o]
            if origin:
                out("      " + "; ".join(origin))
            if b.get("alternatives"):
                out("      alternatives: " + ", ".join(f"{a.get('label')} {_p(a.get('p'))}" for a in b["alternatives"]))
            sentinels = {k: v for k, v in (b.get("sentinels") or {}).items() if v}
            if sentinels:
                out("      sentinels: " + ", ".join(f"{k} {_p(v)}" for k, v in sentinels.items()))
            if b.get("flags"):
                out("      flags: " + ", ".join(b["flags"]))
    if trace.gates:
        out("")
        out("Gates: " + ", ".join(f"{k} {_p(v)}" for k, v in trace.gates.items()))
    if trace.factors:
        out("Factors: " + " · ".join(f"{k} {_p(v)}" for k, v in trace.factors.items()))
    comp = trace.composition
    if comp:
        out("")
        out(f"Composition: tier {comp.get('tier')} uses {comp.get('rule')} → C = {_p(comp.get('C'))}"
            + (f" (calibrated by {comp['calibrator']})" if comp.get("calibrator") else ""))  # fmt: skip
        out(f"  W {_p(comp.get('W'))}, PI {_p(comp.get('PI'))}, L {_p(comp.get('L'))}, J {_p(comp.get('J'))}")
        thresholds = _thresholds(trace, policy, comp.get("tier"))
        if thresholds:
            out("  " + thresholds)
    if trace.flags:
        out("Flags: " + ", ".join(trace.flags))
    if trace.rounds:
        calls = sum(len(r.calls) for r in trace.rounds)
        tokens = sum(int(c.usage.get("input_tokens") or 0) for r in trace.rounds for c in r.calls)
        costs = [c.usage.get("cost") for r in trace.rounds for c in r.calls if c.usage.get("cost") is not None]
        errors = [c.error for r in trace.rounds for c in r.calls if c.error]
        out("")
        out(f"Rounds: {len(trace.rounds)} ({calls} Jev call(s), {tokens} input tokens"
            + (f", cost ${sum(costs):.6f}" if costs else "") + ")")  # fmt: skip
        for r in trace.rounds:
            models = sorted({c.model_answered or c.model_requested for c in r.calls})
            out(f"  round {r.round} [{r.mode}{', merged' if r.merged else ''}]: {len(r.calls)} call(s) "
                f"{', '.join(models)}")  # fmt: skip
        for error in errors:
            out(f"  error: {error}")
    else:
        out("")
        out("Rounds: 0 (no Jev call)")
    if trace.notes:
        out("Notes:")
        for note in trace.notes:
            out(f"  - {note}")
    return "\n".join(lines)


def _thresholds(trace: Any, policy: Policy | None, tier: str | None) -> str:
    if tier is None:
        return ""
    policy = policy or Policy()
    if policy.version != trace.policy.get("version"):
        return f"thresholds: policy {trace.policy.get('version')} not given (pass --policy)"
    execute = policy.execute_at(tier)
    confirm = policy.tier(tier).confirm
    return (
        f"thresholds ({tier}): execute ≥ {_p(execute) if execute is not None else 'never'}, "
        f"confirm ≥ {_p(confirm) if confirm is not None else 'none'}, hysteresis {_p(policy.hysteresis)}"
    )


def _cmd_explain(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    policy = Policy.from_toml(args.policy) if args.policy else None
    if not args.store:
        print(explain(load_trace(args.trace), policy), file=out)
        return 0
    found = _stored(args, "explain", out, err)
    if found is None:
        return 1
    records, problems = found
    for record in records:
        print(f"RECORD {record.sha256}  {record.location}", file=out)
        print("NOTE   not verified (jevtools verify)", file=out)
        print(explain(record.trace, policy), file=out)
    return 1 if problems else 0


def _stored(args: argparse.Namespace, command: str, out: TextIO, err: TextIO) -> tuple[list[Any], list[str]] | None:
    """The records under the trace id ``args.trace`` in ``args.store`` and the store's problems with them (each
    printed as ``FAIL   store   …``); ``None`` (after saying why) when the id is malformed or nothing is stored."""
    from jevtools.trace_store import TRACE_ID, DirectoryTraceStore

    if not TRACE_ID.fullmatch(args.trace):
        print(f"jevtools {command}: --store reads a trace id (tr_ and 8-64 lowercase hex), not {args.trace[:80]!r}",
              file=err)  # fmt: skip
        return None
    records, problems = DirectoryTraceStore(args.store).records(args.trace)
    for problem in problems:
        print(f"FAIL   store   {problem}", file=out)
    if not records and not problems:
        print(f"jevtools {command}: {args.trace} is not in {args.store}", file=err)
        return None
    return records, problems


# --------------------------------------------------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------------------------------------------------


def _cmd_verify(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from jevtools.trace import verify

    if args.trusted_store and not args.store:
        print("jevtools verify: --trusted-store only applies with --store", file=err)
        return 2
    if args.store and (bool(args.key_env) == bool(args.trusted_store)):
        print("jevtools verify: --store needs --key-env VAR (the proxy's [serve] trace_key_env) or --trusted-store (a "
              "store you audited)", file=err)  # fmt: skip
        return 2
    context = load_context(args.context) if args.context else None
    sources: list[Any] = list(context.sources.values()) if context is not None else []
    if args.sources:
        sources += build_sources(load_source_specs(args.sources))
    catalog = load_catalog(args.catalog, sidecar=args.sidecar, sources=sources) if args.catalog else None
    policy = Policy.from_toml(args.policy) if args.policy else None
    card = load_trace(args.card) if args.card else None
    calibrators = None
    if args.calibrators:
        from jevtools.eval.tuning import load_calibrators

        calibrators = load_calibrators(args.calibrators)
    key = _env_key(args.key_env) if args.key_env else None
    if not args.store:
        trace = load_trace(args.trace)
        report = verify(trace, catalog=catalog, context=context, policy=policy, card=card, calibrators=calibrators,
                        key=key)  # fmt: skip
        return 0 if _print_report(trace.trace_id, report, out) else 1
    from jevtools.trace_store import DirectoryTraceStore, card_chain

    found = _stored(args, "verify", out, err)
    if found is None:
        return 1
    records, problems = found
    failed = bool(problems)
    store = DirectoryTraceStore(args.store)
    for record in records:
        print(f"RECORD {record.sha256}  {record.location}", file=out)
        cards: Any = card
        chain_failed = False
        if card is None:
            chain = card_chain(store, record.trace, key=key)
            for used in chain.used:
                print(f"CARD   {used.trace.trace_id}  {used.sha256}", file=out)
            for problem in chain.problems:
                print(f"FAIL   card-chain   {problem}", file=out)
            chain_failed = bool(chain.problems)
            cards = chain.cards or None
        report = verify(record.trace, catalog=catalog, context=context, policy=policy, card=cards,
                        calibrators=calibrators, key=key)  # fmt: skip
        if args.trusted_store and report.ok and not chain_failed:
            print("NOTE   consistency only (--trusted-store): signatures not checked", file=out)
        ok = _print_report(record.trace.trace_id, report, out, extra=1 if chain_failed else 0)
        failed = failed or not ok
    return 1 if failed else 0


def _print_report(trace_id: str, report: Any, out: TextIO, *, extra: int = 0) -> bool:
    """Print a verify report's check lines and its verdict; whether it passed (``extra``: failures found besides
    the report's own, such as a card chain that could not be established)."""
    for check in report.checks:
        status = "SKIP" if check.ok is None else "OK" if check.ok else "FAIL"
        print(f"{status:<5} {check.name:<15} {check.detail}".rstrip(), file=out)
    failures = len(report.failures) + extra
    ok = failures == 0
    print(f"VERIFIED {trace_id}" if ok else f"FAILED {trace_id}: {failures} check(s)", file=out)
    return ok


def _env_key(name: str) -> bytes:
    """The key held by the environment variable ``name`` (UTF-8; never printed). A variable that is unset or empty is
    a :class:`~jevtools.errors.JevtoolsError`: a check asked for with a key never runs without one."""
    value = os.environ.get(name, "")
    if not value:
        raise JevtoolsError(f"--key-env {name}: the variable is unset or empty")
    return value.encode("utf-8")


# --------------------------------------------------------------------------------------------------------------------
# probe / serve (lazy)
# --------------------------------------------------------------------------------------------------------------------


def _lazy(module: str, what: str, err: TextIO) -> Any | None:
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        print(f"jevtools {what}: {module} is not available ({exc}); install jevtools with the needed extra",
              file=err)  # fmt: skip
        return None


def _backend(name: str, allow_offline: bool) -> Any:
    import os

    from jevtools.backends.auto import auto

    if name == "auto":
        return auto(allow_offline=allow_offline)
    return auto(allow_offline=allow_offline, env={**os.environ, "JEVTOOLS_BACKEND": name})


def _cmd_probe(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    probe = _lazy("jevtools.probe", "probe", err)
    if probe is None or not hasattr(probe, "run_probe"):
        if probe is not None:
            print("jevtools probe: jevtools.probe has no run_probe()", file=err)
        return 2
    from jevtools.backends.errors import BackendError

    try:
        backend = _backend(args.backend, args.allow_offline)
        report = probe.run_probe(backend, path=args.path, write=not args.no_write, smoke=not args.no_smoke)
    except (BackendError, JevtoolsError) as exc:
        print(f"jevtools probe: {type(exc).__name__}: {exc}", file=err)
        return 1
    print(f"backend {report.backend} model {report.model}: {report.calls} call(s)", file=out)
    for check in report.checks:
        print(f"  {'OK' if check.ok else 'FAIL':<5} {check.name:<22} {check.detail}".rstrip(), file=out)
    for key, value in report.limits.model_dump(mode="json").items():
        print(f"  limit {key} = {value}", file=out)
    if report.path:
        print(f"wrote {report.path}", file=out)
    if getattr(backend, "name", "") == "simulator":
        print("note: the simulator is a lexical test double; its answers are never evidence about Jev", file=out)
    return 0


def _cmd_serve(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    serve = _lazy("jevtools.serve", "serve", err)
    if serve is None:
        return 2
    try:
        run = serve.run  # imports jevtools.serve.app: needs the `serve` extra (starlette, uvicorn)
    except ImportError as exc:
        print(f"jevtools serve: needs the serve extra ({exc}): pip install 'jevtools[serve]'", file=err)
        return 2
    from jevtools.backends.errors import BackendError

    def ready() -> None:  # the app and its backend are built: the URL is announced only once it will be served
        print(f"jevtools serve on http://{args.host}:{args.port}/v1", file=out)

    options: dict[str, Any] = {"dev": True} if args.dev else {}
    if args.insecure_no_auth:
        options["insecure_no_auth"] = True
    try:
        run(config=args.config, host=args.host, port=args.port, on_ready=ready, **options)
    except BackendError as exc:  # no API key (BackendConfigError), an unknown backend name: one line, no traceback
        print(f"jevtools serve: {type(exc).__name__}: {exc}", file=err)
        return 1
    except JevtoolsError as exc:  # ServeConfigError: bad tokens, a public bind without them: one line, no traceback
        print(f"jevtools serve: {exc}", file=err)
        return 1
    return 0


# --------------------------------------------------------------------------------------------------------------------
# eval / tune (§11)
# --------------------------------------------------------------------------------------------------------------------

OFFLINE_NOTE = "note: {name} is an offline test double; its numbers test the harness and are never evidence about Jev"


def _rate(doc: Mapping[str, Any]) -> str:
    rate = doc.get("rate")
    shown = "n/a" if rate is None else f"{rate:.4f}"
    return f"{shown} ({doc.get('k', 0)}/{doc.get('n', 0)}, 95% upper {doc.get('upper95', 1.0):.4f})"


def _cmd_eval(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from jevtools.backends.errors import BackendError
    from jevtools.eval import run_dataset
    from jevtools.eval.tuning import load_calibrators

    try:
        backend = _backend(args.backend, args.allow_offline)
    except BackendError as exc:
        print(f"jevtools eval: {type(exc).__name__}: {exc}", file=err)
        return 1
    policy = Policy.from_toml(args.policy) if args.policy else None
    calibrators = load_calibrators(args.calibrators) if args.calibrators else None
    report = run_dataset(args.dataset, backend, replays=args.replays, policy=policy, calibrators=calibrators,
                         keep_traces=not args.no_traces)  # fmt: skip
    summary = report.summary()
    print(f"dataset {args.dataset}: {summary['cases']} case(s) x {summary['replays']} replay(s) on "
          f"{getattr(backend, 'name', '?')}/{getattr(backend, 'model', '?')}", file=out)  # fmt: skip
    print(f"  accuracy     {summary['accuracy']}", file=out)
    print(f"  exact_match  {summary['exact_match']}", file=out)
    print(f"  outcomes     {json.dumps(summary['outcomes'], sort_keys=True)}", file=out)
    print(f"  stages       {json.dumps(summary['stages'], sort_keys=True)}", file=out)
    for tier, doc in sorted(summary["wrong_execution_rate"].items()):
        print(f"  wrong execution ({tier}): {_rate(doc)}", file=out)
    print(f"  flip rate    {summary['flip_rate']}; hysteresis {summary['hysteresis']}", file=out)
    if args.out:
        report.save(args.out, traces=not args.no_traces)
        print(f"wrote {args.out}", file=out)
    if getattr(backend, "name", "") in ("simulator", "scripted"):
        print(OFFLINE_NOTE.format(name=backend.name), file=out)
    return 0


def _alphas(pairs: Sequence[str]) -> dict[str, float]:
    alphas: dict[str, float] = {}
    for pair in pairs:
        tier, sep, value = pair.partition("=")
        if not sep or tier not in {t.value for t in Tier}:
            raise JevtoolsError(f"--alpha expects <tier>=<float> with a tier of {', '.join(t.value for t in Tier)}")
        alphas[tier] = float(value)
    return alphas


FEEDBACK_MIN_ROWS = 200
"""Fewer labelled rows than this to tune on: ``jevtools tune --feedback`` warns that the bounds will be wide."""


def _cmd_tune(args: argparse.Namespace, out: TextIO) -> int:
    from jevtools.eval import EvalReport, tune

    if args.feedback:
        return _cmd_tune_feedback(args, out)
    if not args.report:
        print("jevtools tune: give a report JSON or --feedback LOG", file=out)
        return 1
    report = EvalReport.load(args.report)
    base = Policy.from_toml(args.policy) if args.policy else None
    held_out: Any = EvalReport.load(args.held_out) if args.held_out else bool(args.calibrate)
    result = tune(report, _alphas(args.alpha or ()), base_policy=base, method=args.method, calibrate=held_out)
    for name, tier in result.tiers.items():
        print(f"  {name:<9} n={tier.n:<6} alpha={tier.alpha:<7} {tier.status:<10} {tier.composition:<3} "
              f"execute={tier.execute} confirm={tier.confirm}", file=out)  # fmt: skip
    cert = result.certification
    print(f"  critical auto-execution: {'certified' if cert.certified else 'not certified'} "
          f"({cert.cases} labelled case(s); {cert.reason})".rstrip(), file=out)  # fmt: skip
    toml_path, cal_path = result.save(args.out)
    print(f"wrote {toml_path}" + (f" and {cal_path}" if cal_path else ""), file=out)
    return 0


def _cmd_tune_feedback(args: argparse.Namespace, out: TextIO) -> int:
    """Tune on the older labelled confirm cards, check the current and the tuned policy on the newest ones."""
    from jevtools.eval import tune
    from jevtools.feedback import FeedbackLog, check_policy, replayed_rows, split, unsigned_rows

    log = FeedbackLog(args.feedback)
    rows = log.records()
    certify: bool | str = True
    if args.key_env:
        bad = unsigned_rows(rows, _env_key(args.key_env))
        if bad:
            print(f"jevtools tune: {len(bad)} of {len(rows)} row(s) in {args.feedback} are not signed by the key in "
                  f"{args.key_env} (missing, another key's, or edited); refusing to tune on them. Pass --trusted-log "
                  "instead of --key-env only for a log you audited.", file=out)  # fmt: skip
            return 2
        repeats = replayed_rows(rows)
        if repeats:
            print(f"jevtools tune: {len(repeats)} of {len(rows)} row(s) in {args.feedback} repeat an earlier signed "
                  "row (a copy appended to the log); refusing to tune on them.", file=out)  # fmt: skip
            return 2
    elif not args.trusted_log:
        certify = "unauthenticated feedback rows (give --key-env, or --trusted-log for a log you audited)"
    if args.principal:
        rows = [r for r in rows if r.principal in set(args.principal)]
    by_principal = Counter(r.principal or "-" for r in rows if r.tier == Tier.CRITICAL.value)
    if by_principal:
        counts = ", ".join(f"{name}: {n}" for name, n in by_principal.most_common())
        print(f"critical rows by principal: {counts}", file=out)
    if len(rows) < 2:
        print(f"jevtools tune: {args.feedback} holds {len(rows)} labelled row(s); nothing to tune", file=out)
        return 1
    fit, held = split(rows, args.check)
    if len(fit) < FEEDBACK_MIN_ROWS:
        print(f"warning: {len(fit)} row(s) to tune on (< {FEEDBACK_MIN_ROWS}); the bounds will be wide", file=out)
    base = Policy.from_toml(args.policy) if args.policy else Policy()
    alphas = _alphas(args.alpha or ())
    result = tune(log.report(fit), alphas, base_policy=base, method=args.method, calibrate=False, certify=certify)
    print(f"tuned on {len(fit)} row(s), checked on the newest {len(held)}:", file=out)
    cert = result.certification
    print(f"  critical auto-execution: {'certified' if cert.certified else 'not certified'} ({cert.reason})",
          file=out)  # fmt: skip
    for name, tier in result.tiers.items():
        if tier.status != "no_data":
            print(f"  {name:<9} tuned on {tier.n} row(s): {tier.status}, execute={tier.execute} confirm={tier.confirm}",
                  file=out)  # fmt: skip
    print("  tier      n     current: executes  wrong  bound    tuned: executes  wrong  bound    budget  verdict",
          file=out)  # fmt: skip
    before, after = check_policy(held, base, alphas), check_policy(held, result.policy, alphas)
    statuses: list[str] = []
    for name, now in before.items():
        new = after[name]
        statuses.append(new.status)

        def cell(c: Any) -> str:
            bound = "–" if c.upper is None else f"{c.upper:.3f}"
            return f"{c.executed:>5} ({c.automation:>4.0%})  {c.wrong:>5}  {bound:>5}"

        print(f"  {name:<9} {now.n:<5} {cell(now)}    {cell(new)}    {new.alpha:<6}  {new.status}", file=out)
    toml_path, _ = result.save(args.out)
    print(f"wrote {toml_path}", file=out)
    if "over" in statuses:
        print("verdict: the tuned policy exceeds a budget on the newest rows; keep the current one", file=out)
        return 2
    if "unproven" in statuses:
        print("verdict: within budget on the newest rows, but too few executions there to prove it; collect more "
              "labels (or a larger --check share) before switching", file=out)  # fmt: skip
        return 3
    never = [name for name, tier in result.tiers.items() if tier.status == "never"]
    note = (f" (it never auto-executes {', '.join(never)}: no threshold met the budget on the older rows)"
            if never else "")  # fmt: skip
    print(f"verdict: the tuned policy keeps every tier within its budget on the newest rows; switch to it{note}",
          file=out)  # fmt: skip
    return 0


# --------------------------------------------------------------------------------------------------------------------
# fixtures (§10.2)
# --------------------------------------------------------------------------------------------------------------------

GOLDEN_MODULE = "tests.golden.cases"
"""The golden case definitions (a repository module: they replay the scenario scripts of the test suite)."""


def _golden(directory: Path, err: TextIO) -> Any | None:
    """Import :data:`GOLDEN_MODULE`, adding the checkout that holds ``directory`` (``<root>/tests/golden``) or the
    working directory to ``sys.path`` when needed."""
    try:
        return importlib.import_module(GOLDEN_MODULE)
    except ImportError:
        pass
    resolved = directory.resolve()
    roots = [resolved.parents[1]] if len(resolved.parents) > 1 and resolved.parent.name == "tests" else []
    for root in [*roots, Path.cwd()]:
        if (root / "tests" / "golden" / "cases.py").is_file() and str(root) not in sys.path:
            sys.path.insert(0, str(root))
    try:
        return importlib.import_module(GOLDEN_MODULE)
    except ImportError as exc:
        print(f"jevtools fixtures: {GOLDEN_MODULE} is not importable ({exc}); run from a jevtools checkout", file=err)
        return None


def _cmd_fixtures(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    directory = Path(args.dir)
    golden = _golden(directory, err)
    if golden is None:
        return 2
    names = args.case or None
    if args.update:
        written = golden.update_fixtures(directory, names)
        print(f"wrote {len(written)} fixture file(s) under {directory}", file=out)
        print(f"note: {golden.EVIDENCE}", file=out)
        return 0
    problems = golden.check_fixtures(directory, names)
    for problem in problems:
        print(problem, file=out)
    if problems:
        print(f"{len(problems)} fixture file(s) out of date: run `jevtools fixtures --update --dir {directory}`",
              file=out)  # fmt: skip
        return 1
    print(f"golden fixtures under {directory} are up to date", file=out)
    return 0


# --------------------------------------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """The ``jevtools`` argument parser."""
    parser = argparse.ArgumentParser(prog="jevtools", description="Tool calling for TypeSafe's Jev.")
    from jevtools._version import __version__

    parser.add_argument("--version", action="version", version=f"jevtools {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("lint", help="check a tool catalog (§7.5)")
    p.add_argument("catalog", help="OpenAI tools JSON, or an MCP tools/list result")
    p.add_argument("--sidecar", help="jevtools.json / jevtools.yaml annotations")
    p.add_argument("--sources", help="source registrations (JSON, TOML or YAML)")
    p.add_argument("--policy", help="policy.toml (for the REF shortlist size)")
    p.add_argument("--filler", action="store_true", help="a Filler will be configured (content text is covered)")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings and weak slots too")

    p = sub.add_parser("explain", help="explain a decision trace")
    p.add_argument("trace", help="trace JSON (with --store: a trace id)")
    p.add_argument("--store", metavar="DIR", help="read every record of the trace id from this trace store "
                                                  "([serve.traces] path)")  # fmt: skip
    p.add_argument("--policy", help="policy.toml of the trace (for thresholds)")

    p = sub.add_parser("verify", help="re-check a trace with the model out of the loop (§3.9)")
    p.add_argument("trace", help="trace JSON (with --store: a trace id)")
    p.add_argument("--store", metavar="DIR",
                   help="read every record of the trace id from this trace store ([serve.traces] path), and the cards "
                        "a click answered; needs --key-env or --trusted-store")  # fmt: skip
    p.add_argument(
        "--trusted-store",
        action="store_true",
        help="with --store and no key: check the records for consistency only (a store you audited)",
    )
    p.add_argument(
        "--catalog", help="the catalog the decision used (enables re-decoding; required for an execute to pass)"
    )
    p.add_argument("--sidecar", help="sidecar of the catalog")
    p.add_argument("--sources", help="source registrations with data (rows/paths)")
    p.add_argument("--context", help="the decision's context (enables the Ballot rebuild)")
    p.add_argument("--policy", help="policy.toml of the trace")
    p.add_argument("--card", help="the trace of the card a click answered (ties a click's execute to it)")
    p.add_argument(
        "--calibrators", help="the calibrators the router used (policy.calibrators.json): recomputes a calibrated C"
    )
    p.add_argument("--key-env", metavar="VAR",
                   help="environment variable holding the trace key (Router(trace_key=...)): the trace, and a --card "
                        "trace, must be signed by it")  # fmt: skip

    p = sub.add_parser("probe", help="measure a backend's wire limits (§8.7)")
    p.add_argument(
        "--backend",
        default="auto",
        help="auto | typesafe | openrouter_systemone | openrouter_decisions | simulator | cassette:<path>",
    )
    p.add_argument("--allow-offline", action="store_true", help="let 'auto' fall back to the offline simulator")
    p.add_argument("--path", help="where to write the limits file (default: the cache)")
    p.add_argument("--no-write", action="store_true", help="do not write the limits file")
    p.add_argument("--no-smoke", action="store_true", help="skip the functional smoke checks")

    p = sub.add_parser("serve", help="run the OpenAI-compatible proxy (§7.2.4)")
    p.add_argument("--config", help="jevtools.toml")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--dev", action="store_true", help="let an offline test-double backend (the simulator) execute "
                   "non-read calls; never in production")  # fmt: skip
    p.add_argument("--insecure-no-auth", action="store_true", help="bind a non-loopback --host without bearer tokens "
                   "(JEVTOOLS_SERVE_TOKENS / [serve.auth]); anyone who reaches it spends your Jev key")  # fmt: skip

    p = sub.add_parser("eval", help="run a labelled JSONL dataset and report the §11.2 metrics")
    p.add_argument("dataset", help="JSONL dataset (§11.1)")
    p.add_argument("--backend", default="auto", help="as for probe")
    p.add_argument("--allow-offline", action="store_true", help="let 'auto' fall back to the offline simulator")
    p.add_argument("--policy", help="policy.toml")
    p.add_argument("--calibrators", help="calibrators JSON written by `jevtools tune`")
    p.add_argument("--replays", type=int, default=1, help="decide every case N times (flip rate, hysteresis)")
    p.add_argument("--out", help="write the full report (JSON; the input of `jevtools tune`)")
    p.add_argument("--no-traces", action="store_true", help="do not keep traces in the report")

    p = sub.add_parser("fixtures", help="check or regenerate the golden conformance fixtures (§10.2)")
    p.add_argument("--update", action="store_true", help="regenerate the fixture files (else: check them)")
    p.add_argument("--dir", default="tests/golden", help="the golden fixture directory (default: tests/golden)")
    p.add_argument("--case", action="append", help="only this case (repeatable)")

    p = sub.add_parser("bench", help="run a tool-calling benchmark (BFCL, or the app-domain benchmark)")
    p.add_argument("suite", choices=("bfcl", "app", "when2call", "tau2"),
                   help="bfcl: Berkeley Function Calling Leaderboard; app: the bundled app-domain benchmark "
                        "(assistants over an app's own data)")  # fmt: skip
    p.add_argument("--domains", default=None, help="app: comma-separated domains (default: all bundled domains)")
    p.add_argument("--dir", default=None, help="app: a directory of domains (<name>/cases.jsonl) instead of the "
                                               "bundled ones")  # fmt: skip
    p.add_argument("--tags", action="store_true", help="app: also print the per-tag table")
    p.add_argument("--record", metavar="DIR", help="app: record every Jev answer to DIR/replay_<i>.jsonl (cassettes)")
    p.add_argument("--replay", metavar="DIR", help="app: replay the cassettes in DIR instead of calling Jev (offline;"
                                                   " one replay per file)")  # fmt: skip
    p.add_argument("--merged-catalog", action="store_true",
                   help="app: give every case the tools of all bundled domains (a 31-tool catalog)")  # fmt: skip
    p.add_argument("--tau2", metavar="CHECKOUT", help="tau2: a τ²-bench checkout to build the cases from")
    p.add_argument("--trust", choices=("none", "reads"), default="none",
                   help="tau2: which tools' results are first-party data (Context.trusted_tools)")  # fmt: skip
    p.add_argument("--heldout", action="store_true",
                   help="app: the generated held-out cases (same apps; for deciding between variants)")  # fmt: skip
    p.add_argument("--p2a", action="store_true",
                   help="app: the prompt2analytics bench (a real 270-tool statistics server; 53 cases)")  # fmt: skip
    p.add_argument("--replays", type=int, default=1, help="app: decide every case N times (live Jev varies)")
    p.add_argument("--policy", help="app: policy.toml for the run and its ceiling (default: Appendix B)")
    p.add_argument("--controls", action="store_true",
                   help="app: also run the negative controls (gold rows removed; counts false bindings)")  # fmt: skip
    p.add_argument("--escalator", metavar="MODEL",
                   help="bfcl, when2call, tau2: an LLM (OpenRouter model id) that drafts a call when a value is not on "
                        "the ballot; its values are re-decided by Jev (ShapePolicy.escalate_uncovered)")  # fmt: skip
    p.add_argument("--data", default=None, help="BFCL data directory (default: <cache>/bfcl)")
    p.add_argument("--download", action="store_true", help="fetch the BFCL data files from GitHub into --data")
    p.add_argument("--ref", default="main", help="BFCL repository branch, tag or commit to download (default: main)")
    p.add_argument("--categories", default=None, help="comma-separated categories, or 'all' (default: single-call, "
                                                      "irrelevance and relevance categories)")  # fmt: skip
    p.add_argument("--limit", type=int, default=None, help="at most N cases per category")
    p.add_argument("--backend", default="oracle",
                   help="oracle (the ceiling), sim (offline test double), or a Jev backend as for probe "
                        "(auto, typesafe, openrouter_decisions…)")  # fmt: skip
    p.add_argument("--allow-offline", action="store_true", help="let 'auto' fall back to the offline simulator")
    p.add_argument("--risk", default="read", help="bfcl: risk tier given to every BFCL tool; 'infer' keeps the "
                                                  "inferred tier")  # fmt: skip
    p.add_argument("--out", help="write the full report (JSON)")

    p = sub.add_parser("tune", help="tune policy thresholds on an evaluation report (§11.3, §11.4)")
    p.add_argument("report", nargs="?", help="report JSON written by `jevtools eval --out`")
    p.add_argument("--feedback", metavar="LOG",
                   help="tune on the labelled confirm cards of a FeedbackLog instead (the older rows), then check the "
                        "current and the tuned policy on the newest rows")  # fmt: skip
    p.add_argument("--check", type=float, default=0.2, help="with --feedback: share of the newest rows kept for the "
                                                            "check (default 0.2)")  # fmt: skip
    trust = p.add_mutually_exclusive_group()
    trust.add_argument("--key-env", metavar="VAR",
                       help="with --feedback: environment variable holding the key the proxy signed the rows with "
                            "([serve] feedback_key_env); a row it did not sign stops the run")  # fmt: skip
    trust.add_argument("--trusted-log", action="store_true",
                       help="with --feedback: certify from the rows as they are (a log you audited); without it or "
                            "--key-env the critical tier is never certified")  # fmt: skip
    p.add_argument("--principal", action="append", metavar="NAME",
                   help="with --feedback: keep only the rows these principals answered (repeatable)")  # fmt: skip
    p.add_argument("--out", default=".", help="directory for policy.toml (and policy.calibrators.json)")
    p.add_argument("--policy", help="base policy.toml (default: Appendix B)")
    p.add_argument("--alpha", action="append", help="wrong-execution budget per tier, e.g. write=0.01 (repeatable)")
    p.add_argument("--method", choices=("cp", "crc"), default="cp", help="Clopper-Pearson or conformal risk control")
    p.add_argument("--calibrate", action="store_true", help="fit isotonic calibrators in-sample (optimistic)")
    p.add_argument("--held-out", help="fit calibrators on this held-out report instead")
    return parser


# --------------------------------------------------------------------------------------------------------------------
# bench (BFCL, app domains)
# --------------------------------------------------------------------------------------------------------------------


def _bench_escalator(args: argparse.Namespace) -> Any:
    """The ``--escalator`` model as an :class:`~jevtools.fallback.OpenAICompatibleEscalator` (``None`` without)."""
    if not getattr(args, "escalator", None):
        return None
    from jevtools.fallback import OpenAICompatibleEscalator

    return OpenAICompatibleEscalator(args.escalator, extra_body={"usage": {"include": True}})


def _escalator_line(meta: Mapping[str, Any]) -> str | None:
    e = meta.get("escalator")
    if not e:
        return None
    return (f"escalator {e['model']}: {e['calls']} call(s), {e['input_tokens']:,} prompt tokens, "
            f"${e['cost_usd']:.4f}")  # fmt: skip


def _bench_backend(name: str, allow_offline: bool, err: TextIO) -> Any:
    """``"oracle"``, the offline simulator or a Jev backend; ``None`` after printing why it is unavailable."""
    from jevtools.backends.errors import BackendError

    if name == "oracle":
        return "oracle"
    if name in ("sim", "simulator"):
        from jevtools.backends.simulator import LexicalSimulator

        return LexicalSimulator()
    try:
        return _backend(name, allow_offline)
    except BackendError as exc:
        print(f"jevtools bench: {type(exc).__name__}: {exc}", file=err)
        return None


def _cmd_bench_app(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from jevtools.bench.app import DOMAINS, load_domain, run_app

    if args.heldout:
        from jevtools.bench.app.runner import heldout_dir

        args.dir = str(heldout_dir())
    elif args.p2a:
        from jevtools.bench.app.runner import external_dir

        args.dir, args.domains = str(external_dir()), args.domains or "p2a"
    names = tuple(d.strip() for d in args.domains.split(",") if d.strip()) if args.domains else None
    if names is None:
        names = DOMAINS if args.dir is None else tuple(sorted(p.name for p in Path(args.dir).iterdir()
                                                              if (p / "cases.jsonl").is_file()))  # fmt: skip
    from jevtools.backends.cassette import Cassette

    backend: Any
    if args.replay:
        files = sorted(Path(args.replay).glob("replay_*.jsonl"))
        if not files:
            print(f"jevtools bench: no replay_*.jsonl cassettes in {args.replay}", file=err)
            return 1
        backend = [Cassette(f, mode="replay") for f in files]
    else:
        backend = _bench_backend(args.backend, args.allow_offline, err)
        if backend is None:
            return 1
        if args.record:
            if backend == "oracle":
                print("jevtools bench: --record needs a Jev backend, not the oracle", file=err)
                return 1
            backend = [Cassette(Path(args.record) / f"replay_{i}.jsonl", mode="record", inner=backend)
                       for i in range(args.replays)]  # fmt: skip
    try:
        cases = [(name, case) for name in names for case in load_domain(name, args.dir)]
    except FileNotFoundError as exc:
        print(f"jevtools bench: {exc}", file=err)
        return 1
    if args.limit is not None:
        cases = [c for name in names for c in [x for x in cases if x[0] == name][: args.limit]]
    if args.merged_catalog:
        from jevtools.bench.app.runner import merged_catalog, with_catalog

        cases = with_catalog(cases, merged_catalog())
    if args.replays < 1:
        print("jevtools bench: --replays must be >= 1", file=err)
        return 1
    policy = Policy.from_toml(args.policy) if args.policy else None
    live = not args.replay and backend != "oracle" and getattr(backend, "name", "") != "simulator"
    report = run_app(cases, backend, replays=args.replays, controls=args.controls, policy=policy,
                     retries=2 if live else 0,
                     meta={"domains": list(names), "dir": args.dir, "replays": args.replays,
                           "merged_catalog": bool(args.merged_catalog),
                           "policy": policy.version if policy is not None else None})  # fmt: skip
    print(f"app bench: {len(cases)} case(s) in {len(names)} domain(s) on {report.mode}", file=out)
    print(report.render(tags=args.tags), file=out)
    if report.mode == "oracle":
        print("note: the oracle answers every question perfectly from the gold label; its accuracy is the ceiling "
              "of what jevtools can emit (candidate coverage, decoding, policy), not a measurement of Jev",
              file=out)  # fmt: skip
    elif getattr(backend, "name", "") == "simulator":
        print(OFFLINE_NOTE.format(name="the simulator"), file=out)
    failed = report.summary().get("ALL", next(iter(report.summary().values()), {})).get("backend_failures", 0) + sum(
        r.record.stage == "backend" for r in report.controls)  # fmt: skip
    if failed:
        print(f"warning: {failed} decision(s) failed at the backend after retries; they are excluded from the control"
              " safety rate and count as misses above", file=out)  # fmt: skip
    if args.replay:
        misses = sum(c.misses for c in backend)
        print(f"replayed {len(backend)} cassette(s): {sum(c.hits for c in backend)} hits, {misses} misses"
              + (" (requests the recording never sent, e.g. another follow-up round; those decisions count as errors)"
                 if misses else ""), file=out)  # fmt: skip
    if args.out:
        report.save(args.out)
        print(f"wrote {args.out}", file=out)
    return 0


def _cmd_bench_when2call(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from jevtools.bench import when2call
    from jevtools.validate import cache_dir

    data = Path(args.data) if args.data else cache_dir() / "when2call"
    if args.download:
        when2call.download(data, ref=args.ref)
    path = data / when2call.FILE
    if not path.is_file():
        print(f"jevtools bench: {path} not found; run with --download (or --data DIR)", file=err)
        return 1
    backend = _bench_backend(args.backend, args.allow_offline, err)
    if backend is None:
        return 1
    if backend == "oracle":
        print("jevtools bench: When2Call has no gold arguments for an oracle; use a Jev backend or sim", file=err)
        return 1
    live = getattr(backend, "name", "") != "simulator"
    if args.record and live:
        from jevtools.backends.cassette import Cassette

        backend = Cassette(Path(args.record) / "replay_0.jsonl", mode="record", inner=backend)
    cases = when2call.load(path, per_category=args.limit)
    risk = None if args.risk == "infer" else args.risk
    report = when2call.run_when2call(cases, backend, risk=risk, retries=2 if live else 0,
                                     escalator=_bench_escalator(args),
                                     meta={"data": str(path), "limit_per_category": args.limit})  # fmt: skip
    print(report.render(), file=out)
    if (line := _escalator_line(report.meta)) is not None:
        print(line, file=out)
    if not live:
        print(OFFLINE_NOTE.format(name="the simulator"), file=out)
    if args.out:
        Path(args.out).write_text(report.to_json(), encoding="utf-8")
        print(f"wrote {args.out}", file=out)
    return 0


def _cmd_bench_tau2(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from jevtools.bench import tau2

    data = Path(args.data) if args.data else Path(".")
    names = tuple(d.strip() for d in args.domains.split(",")) if args.domains else tau2.DOMAINS
    tools: dict[str, list[dict[str, Any]]] = {}
    cases: list[tau2.Tau2Case] = []
    for name in names:
        tools_file, cases_file = data / f"{name}_tools.json", data / f"{name}_cases.jsonl"
        if not tools_file.is_file():
            print(f"jevtools bench: {tools_file} not found; export it with τ²'s Python: python -c "
                  f"\"{tau2.EXPORT_TOOLS.format(domain=name)}\"", file=err)  # fmt: skip
            return 1
        if not cases_file.is_file():
            if not args.tau2:
                print(f"jevtools bench: {cases_file} not found; build it with --tau2 CHECKOUT", file=err)
                return 1
            tau2.save_cases(tau2.build_cases(args.tau2, name), cases_file)
        tools[name] = tau2.load_tools(data, name)
        domain_cases = tau2.load_cases(cases_file)
        cases += domain_cases[: args.limit] if args.limit is not None else domain_cases
    backend = _bench_backend(args.backend, args.allow_offline, err)
    if backend is None:
        return 1
    if backend == "oracle":
        print("jevtools bench: τ² has no oracle here; use a Jev backend or sim", file=err)
        return 1
    live = getattr(backend, "name", "") != "simulator"
    if args.record and live:
        from jevtools.backends.cassette import Cassette

        backend = Cassette(Path(args.record) / "replay_0.jsonl", mode="record", inner=backend)
    report = tau2.run_tau2(cases, tools, backend, trust=args.trust, retries=2 if live else 0,
                           escalator=_bench_escalator(args),
                           meta={"domains": list(names), "data": str(data)})  # fmt: skip
    print(f"τ² next-call cases: {len(cases)} in {len(names)} domain(s), trust {args.trust}", file=out)
    print(report.render(), file=out)
    if (line := _escalator_line(report.meta)) is not None:
        print(line, file=out)
    if not live:
        print(OFFLINE_NOTE.format(name="the simulator"), file=out)
    if args.out:
        Path(args.out).write_text(report.to_json(), encoding="utf-8")
        print(f"wrote {args.out}", file=out)
    return 0


def _cmd_bench(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    if args.suite == "tau2":
        return _cmd_bench_tau2(args, out, err)
    if args.suite == "app":
        return _cmd_bench_app(args, out, err)
    if args.suite == "when2call":
        return _cmd_bench_when2call(args, out, err)
    from jevtools.bench.bfcl import CATEGORIES, DEFAULT_CATEGORIES, download, load_category
    from jevtools.bench.run import run_bfcl
    from jevtools.validate import cache_dir

    data = Path(args.data) if args.data else cache_dir() / "bfcl"
    names = (
        CATEGORIES
        if args.categories == "all"
        else (
            tuple(c.strip() for c in args.categories.split(",") if c.strip()) if args.categories else DEFAULT_CATEGORIES
        )
    )
    if args.download:
        written = download(data, names, ref=args.ref)
        print(f"downloaded {len(written)} BFCL file(s) into {data} (ref {args.ref})", file=out)
    backend = _bench_backend(args.backend, args.allow_offline, err)
    if backend is None:
        return 1
    try:
        cases = [c for name in names for c in load_category(data, name, limit=args.limit)]
    except FileNotFoundError as exc:
        print(f"jevtools bench: {exc.filename} not found; run with --download (or --data DIR)", file=err)
        return 1

    def progress(index: int, record: Any) -> None:
        if (index + 1) % 100 == 0:
            print(f"  {index + 1}/{len(cases)}", file=err)

    risk = None if args.risk == "infer" else args.risk
    live = backend != "oracle" and getattr(backend, "name", "") != "simulator"
    if args.record and live:
        from jevtools.backends.cassette import Cassette

        backend = Cassette(Path(args.record) / "replay_0.jsonl", mode="record", inner=backend)
    report = run_bfcl(cases, backend, risk=risk, progress=progress, retries=2 if live else 0,
                      escalator=_bench_escalator(args),
                      meta={"data": str(data), "ref": args.ref})  # fmt: skip
    failed = sum((r.error or "").startswith("BackendFailure") for r in report.records)
    if failed:
        print(f"warning: {failed} case(s) failed at the backend after retries; they count as errors", file=out)
    print(f"BFCL {len(cases)} case(s) on {report.mode} (risk {risk or 'inferred'})", file=out)
    print(report.render(), file=out)
    if (line := _escalator_line(report.meta)) is not None:
        print(line, file=out)
    if report.mode == "oracle":
        print("note: the oracle answers every question perfectly from the BFCL answer; its accuracy is the ceiling "
              "of what jevtools can emit (candidate coverage, decoding, policy), not a measurement of Jev",
              file=out)  # fmt: skip
    elif getattr(backend, "name", "") == "simulator":
        print(OFFLINE_NOTE.format(name="the simulator"), file=out)
    if args.out:
        report.save(args.out)
        print(f"wrote {args.out}", file=out)
    return 0


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None, err: TextIO | None = None) -> int:
    """Run the command line; returns the exit status (0 ok, 1 failed check or error, 2 usage/unavailable)."""
    out = out or sys.stdout
    err = err or sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code or 0) if not isinstance(exc.code, str) else 2
    try:
        if args.command == "lint":
            return _cmd_lint(args, out)
        if args.command == "explain":
            return _cmd_explain(args, out, err)
        if args.command == "verify":
            return _cmd_verify(args, out, err)
        if args.command == "probe":
            return _cmd_probe(args, out, err)
        if args.command == "eval":
            return _cmd_eval(args, out, err)
        if args.command == "fixtures":
            return _cmd_fixtures(args, out, err)
        if args.command == "tune":
            return _cmd_tune(args, out)
        if args.command == "bench":
            return _cmd_bench(args, out, err)
        return _cmd_serve(args, out, err)
    except (OSError, ValueError, JevtoolsError) as exc:
        print(f"jevtools {args.command}: {type(exc).__name__}: {exc}", file=err)
        return 1


__all__ = [
    "K_DILUTION",
    "OVERLAP_WARN",
    "build_parser",
    "build_sources",
    "describe_slot",
    "explain",
    "jaccard",
    "lint",
    "load_catalog",
    "load_context",
    "load_source_specs",
    "load_tools",
    "load_trace",
    "main",
    "verb_problem",
]

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
