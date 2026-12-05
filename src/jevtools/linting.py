"""Catalog lint (spec §7.5): ``jt.lint(tools, context=None)`` and the ``jevtools lint`` command.

One :class:`LintLine` per tool, per slot (nested slots indented) and per description overlap, each with its
:class:`Finding` list. A line shows its worst status (OK < WEAK < WARN < ERROR); :attr:`LintReport.counts` counts every
finding, so a WARN on a line does not hide a WEAK on the same line.

The lint is a check an app runs on its catalog (in CI, or at start-up if it chooses); the Router does not run it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jevtools.policy import Policy, Tier
from jevtools.spec.catalog import Catalog, to_raw, unregistered_note, xjev_sites
from jevtools.spec.infer import VERB_TIERS, tool_verb
from jevtools.spec.ingest import RawTool
from jevtools.spec.models import SlotSpec, ToolSpec, path_key
from jevtools.spec.sidecar import Sidecar
from jevtools.spec.xjev import PARAM_KEYS, TOOL_KEYS

if TYPE_CHECKING:
    from jevtools.context import Context

OVERLAP_WARN = 0.5
"""Token Jaccard between two tool descriptions at or above which lint warns (§7.5)."""
K_DILUTION = 120
"""A REF shortlist larger than this dilutes the Choice (§7.5)."""
STATUSES = ("OK", "WEAK", "WARN", "ERROR")
"""Lint statuses, least to most severe."""

COMMON_VERBS = frozenset(
    """accept add analyze answer append apply approve archive ask assign attach authorize backup block book build
    calculate call cancel change charge check classify clear close comment commit compare compose compute confirm
    connect convert copy count create crop decline decrypt delete deploy describe detach disable disconnect display
    download draft drop edit email enable encrypt estimate evaluate execute explain export extract fetch file fill
    filter find follow format forward generate get give grant hide import install invite join label launch leave list
    load lock log look lookup make mark measure merge message modify monitor move mute notify open order parse pause
    pay pick pin place plan play post predict print publish purchase put query rank rate read reboot record refund
    register reject reload remind remove rename render reorder reply report request reschedule reserve reset resize
    resolve restart restore resume retrieve return revert revoke rotate run save scan schedule score search select
    sell send set share show sign simulate snooze sort split start stop store submit subscribe suggest summarize
    switch sync synchronize tag take test toggle track transfer translate transcribe trigger turn undo unlock
    unsubscribe update upgrade upload validate verify view vote watch wire withdraw write""".split()
)
"""Imperative verbs a tool description may start with (plus the §3.3.2 tier verbs and the tool's own verb)."""
STOPWORDS = frozenset(
    "a an the of for to in on at by with from and or into onto as is are be this that it its their them user user's "
    "one two some any all".split()
)
_WORD = re.compile(r"[a-z0-9']+")


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in STOPWORDS}


def jaccard(a: str, b: str) -> float:
    """Token Jaccard of two descriptions (stopwords removed)."""
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


def verb_problem(tool: ToolSpec) -> str | None:
    """Why the description does not start with an imperative verb (``None`` when it does, or ``intent`` is
    declared)."""
    if tool.xjev.intent:
        return None
    words = _WORD.findall(tool.description.lower())
    if not words:
        return None
    first = words[0]
    known = COMMON_VERBS | set(VERB_TIERS) | {tool_verb(tool.name)}
    if first in known:
        return None
    for stem in (first[:-1], first[:-2]):
        if first.endswith("s") and stem in known:
            return f"description starts with {first!r}: use the imperative {stem!r} (the intent reads badly)"
    return f"description does not start with a verb ({first!r}): declare x-jev.intent"


# --------------------------------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One problem lint found: where (``name``: ``tool.slot``, ``TOOL tool``, …), how severe, and what to do."""

    name: str
    status: str
    """``WEAK``, ``WARN`` or ``ERROR``."""
    message: str
    tool: str | None = None
    """The tool it concerns (``None`` for catalog-wide lines such as description overlap)."""


@dataclass(frozen=True)
class LintLine:
    """One lint line: ``name  what  stakes  STATUS  note``; ``status`` is the worst of ``findings`` (``OK``: none)."""

    name: str
    what: str
    stakes: str
    status: str
    note: str = ""
    indent: int = 2
    findings: tuple[Finding, ...] = ()

    def render(self, width: int, what_width: int) -> str:
        head = " " * self.indent + self.name
        text = f"{head:<{width}}{self.what:<{what_width}}"
        if self.stakes:
            text += f"{self.stakes:<10}"
        text += self.status
        return (text + ("  " + self.note if self.note else "")).rstrip()


@dataclass(frozen=True)
class LintReport:
    """The result of :func:`lint`: the lines in catalog order and every finding."""

    lines: tuple[LintLine, ...]

    @property
    def findings(self) -> list[Finding]:
        """Every finding, in line order (a line may carry several)."""
        return [finding for line in self.lines for finding in line.findings]

    @property
    def counts(self) -> dict[str, int]:
        """Findings per status (``OK``: lines without findings). Each finding counts, not only a line's worst."""
        counts = dict.fromkeys(STATUSES, 0)
        counts["OK"] = sum(1 for line in self.lines if not line.findings)
        for finding in self.findings:
            counts[finding.status] += 1
        return counts

    @property
    def ok(self) -> bool:
        """No ERROR (what ``jevtools lint`` exits 0 on without ``--strict``)."""
        return not self.counts["ERROR"]

    def render(self) -> list[str]:
        """The report lines as ``jevtools lint`` prints them (without the summary line)."""
        width = max((len(line.name) + line.indent for line in self.lines), default=0) + 2
        what_width = max((len(line.what) for line in self.lines), default=0) + 2
        return [line.render(width, what_width) for line in self.lines]

    def summary(self) -> str:
        """``N error(s), N warning(s), N weak``."""
        counts = self.counts
        return f"{counts['ERROR']} error(s), {counts['WARN']} warning(s), {counts['WEAK']} weak"


_ORDER = {"ERROR": 0, "WARN": 1, "WEAK": 2}


def _line(name: str, what: str, stakes: str, notes: Sequence[tuple[str, str]], *, tool: str | None, indent: int,
          suffix: str = "") -> LintLine:  # fmt: skip
    """A line from ``(status, message)`` notes: the worst status, the messages joined, ``suffix`` appended."""
    ordered = sorted(notes, key=lambda n: _ORDER[n[0]])
    status = ordered[0][0] if ordered else "OK"
    note = "; ".join(text for _, text in ordered)
    if suffix:
        note = (note + "  " if note else "") + suffix
    findings = tuple(Finding(name, s, text, tool) for s, text in ordered)
    return LintLine(name, what, stakes, status, note, indent, findings)


# --------------------------------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------------------------------


def _unknown_keys(raw: RawTool, sidecar: Sidecar | None, names: Sequence[str]) -> list[tuple[str, list[str]]]:
    """``(where, unknown keys)`` over inline (every sub-schema of the parameters, :func:`xjev_sites`), MCP ``_meta``
    and sidecar ``x-jev`` of one tool. An ``x-jev`` that is not an object, or one in a sub-schema that binds no
    parameter, is a compile error and reported as one."""
    found: dict[str, set[str]] = {}

    def check(where: str, layer: Any, allowed: Collection[str]) -> None:
        if isinstance(layer, Mapping) and set(layer) - set(allowed):
            found.setdefault(where, set()).update(set(layer) - set(allowed))

    side_tool, side_params = sidecar.for_tool(raw.name, all_names=names) if sidecar else ({}, {})
    for layer in (raw.tool_xjev, {k: v for k, v in raw.meta_xjev.items() if k != "properties"}, side_tool):
        check(raw.name, layer, TOOL_KEYS)
    for site in xjev_sites(raw.parameters):
        if site.binds == "root":
            check(raw.name, site.value, TOOL_KEYS)
        elif site.binds == "param":
            check(f"{raw.name}.{path_key(site.path)}", site.value, PARAM_KEYS)
        else:  # a definition, or a sub-schema that binds nothing: compilation reports the latter as well
            check(f"{raw.name}.<x-jev at parameters{site.pointer}>", site.value, PARAM_KEYS | TOOL_KEYS)
    for key, value in [*(raw.meta_xjev.get("properties") or {}).items(), *side_params.items()]:
        check(f"{raw.name}.{key}", value, PARAM_KEYS)
    return [(where, sorted(bad, key=str)) for where, bad in found.items()]


def _load(tools: Sequence[Any]) -> tuple[list[RawTool], list[LintLine]]:
    """The tools as :class:`RawTool` and an ERROR line for each one that does not load (an ``x-jev`` that is not an
    object, a key declared twice with different values, a definition that is no tool)."""
    raws: list[RawTool] = []
    errors: list[LintLine] = []
    for tool in tools:
        try:
            raws.append(to_raw(tool))
        except Exception as exc:  # noqa: BLE001 - lint reports a tool that does not load, whatever the cause
            name = _tool_name(tool)
            errors.append(_error(f"TOOL {name}", "does not load", str(exc), tool=name, indent=0))
    return raws, errors


def _tool_name(tool: Any) -> str:
    if isinstance(tool, Mapping):
        function = tool.get("function")
        name = function.get("name") if isinstance(function, Mapping) else tool.get("name")
        return name if isinstance(name, str) else "?"
    return str(getattr(tool, "name", None) or getattr(tool, "__name__", "?"))


def _source_info(specs: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Source entries by name, with the defaults a built source has: ``kind`` or ``type`` (or ``paths``) names the
    kind, and a file index without declared tags provides ``path`` and ``file`` (as :class:`FileIndex` does)."""
    info: dict[str, Mapping[str, Any]] = {}
    for spec in specs:
        entry = dict(spec)
        files = "paths" in entry or "paths_file" in entry
        entry["kind"] = entry.get("kind") or entry.get("type") or ("files" if files else "registry")
        if entry["kind"] == "files" and not entry.get("provides"):
            entry["provides"] = ["path", "file"]
        info[str(entry["name"])] = entry
    return info


def _object_spec(source: Any) -> dict[str, Any]:
    """A source entry describing a source object (a :class:`Registry`, :class:`FileIndex`, provider…) or a
    ``{"name", "provides"}`` descriptor, for :func:`describe_slot`."""
    if isinstance(source, Mapping):
        return dict(source)
    from jevtools.sources import FileIndex, Registry

    entry: dict[str, Any] = {"name": source.name, "provides": sorted(getattr(source, "provides", ()) or ())}
    kind = "files" if isinstance(source, FileIndex) else "registry" if isinstance(source, Registry) else "source"
    entry["kind"] = kind
    for attr in ("key", "k", "hierarchy", "retriever"):
        value = getattr(source, attr, None)
        if isinstance(value, (str, int)) and not (attr == "retriever" and value == "fuzzy"):  # fuzzy: the default
            entry[attr] = value
    return entry


def describe_slot(slot: SlotSpec, sources: Mapping[str, Mapping[str, Any]], policy: Policy) -> str:
    """The lint description of a slot: its kind and where its candidates come from."""
    kind = slot.kind
    if kind == "ref":
        parts = []
        for name in slot.source_names or ("?",):
            info = sources.get(name, {})
            key = info.get("key")
            parts.append(f"ref({name}.{key})" if key else f"ref({name})")
        text = " | ".join(parts)
        if slot.format:
            text += f" | pattern({slot.format})"
        info = sources.get(slot.source_names[0], {}) if slot.source_names else {}
        retriever = info.get("retriever") or ("bm25" if info.get("kind") == "files" else None)
        extras = [f"k={slot.k or info.get('k') or policy.pools.ref_k}"]
        hierarchy = slot.hierarchy or info.get("hierarchy") or ("dirname" if info.get("kind") == "files" else None)
        if hierarchy:
            extras.append(f"hierarchy={hierarchy}")
        text = f"{text} {retriever + ' ' if retriever else ''}{', '.join(extras)}"
        if slot.kind_reason.startswith("row 11"):
            provides = set(info.get("provides") or ())
            matched = [t for t in slot.tags if t in provides] or list(slot.tags)
            text += f" [tag {', '.join(matched)}]" if matched else f" [name {slot.name}]"
        return text
    if kind == "text":
        packs = [f"{p} pack" for p in slot.packs] + (["templates"] if slot.templates else [])
        source = ", ".join(packs) or "no templates"
        return f"text/{slot.stakes} ({source}; extract {', '.join(slot.extract) or 'default'})"
    if kind == "enum":
        if slot.catalog:
            return f"enum(catalog {slot.catalog})"
        return f"enum({len(slot.values or ())} values)"
    if kind == "ordinal":
        return f"ordinal({len(slot.values or ()) or 'bounded'} levels)"
    if kind in ("quantity", "money"):
        unit = f"[{slot.unit}]" if slot.unit and kind == "quantity" else ""
        grid = f" grid({len(slot.values)})" if slot.values else ""
        return f"{kind}{unit}{grid}"
    if kind == "temporal":
        return f"temporal ({'duration' if 'duration' in slot.extract else 'readings'})"
    if kind == "span":
        return f"span/{slot.role or 'generic'} ({', '.join(slot.extract) or 'default'})"
    if kind == "list":
        item = slot.item
        return f"list of {item.kind if item is not None else '?'}" + (" (anchored)" if slot.anchored else "")
    if kind == "record":
        return f"record({len(slot.children)} fields)"
    if kind == "union":
        return f"union({len(slot.branches)} branches)"
    return kind


def generic_identity_span(tool: ToolSpec, slot: SlotSpec) -> bool:
    """An identity slot of a write, external or critical tool whose only candidates are generic spans of the request:
    inferred by row 18 (no declared kind, source, extractors or values; ``extract: []`` declares none, and the runtime
    falls back to the generic extractors). Identity stakes are what the §3.4.2
    allow-lists (I2) guard (amounts are identity slots too), so here a misread chunk of the request is a recipient,
    an account or an id."""
    return (
        slot.kind == "span" and slot.role == "generic" and slot.weak and slot.stakes == "identity"
        and tool.tier.rank >= Tier.WRITE.rank and not slot.xjev.extract and not slot.values
    )  # fmt: skip


def lint_slot(
    tool: ToolSpec, slot: SlotSpec, *, sources: Mapping[str, Mapping[str, Any]], checked_sources: bool,
    filler: bool, policy: Policy, depth: int, registered: Collection[str] | None = None,
    inherited: Collection[str] = (),
) -> LintLine:  # fmt: skip
    """One slot line with its status (OK, WEAK, WARN, ERROR) and findings. ``registered``: the source names a slot
    may name (default: the keys of ``sources``); with a context, its own keys, as the Router looks them up.
    ``inherited``: the sources the enclosing list declares, reported on the list's line and not again on its items'
    (once, as the Router reports them)."""
    notes: list[tuple[str, str]] = []
    if slot.kind == "ref" and not slot.source_names:
        notes.append(("ERROR", "ref slot without a source: declare x-jev.source"))
    if checked_sources and (slot.kind == "ref" or slot.xjev.source is not None):
        # a declared source of any kind of slot (text and lists read their sources too); the Router raises on it
        known = sources if registered is None else registered
        missing = [n for n in slot.source_names if n not in known and n not in inherited]
        notes += [("ERROR", unregistered_note(n, known)) for n in missing]
    if slot.kind == "ref":
        k = slot.k or policy.pools.ref_k
        if k > K_DILUTION:
            notes.append(("WARN", f"k={k} > {K_DILUTION}: the shortlist dilutes the Choice"))
    if generic_identity_span(tool, slot):
        where = f"the identity slot of {'an' if tool.tier is Tier.EXTERNAL else 'a'} {tool.tier.value} tool"
        notes.append(("ERROR", f"{slot.kind_reason} as {where}: its only candidates are chunks of the request; "
                               "declare x-jev.source, kind, extract or stakes"))  # fmt: skip
    elif slot.weak:
        notes.append(("WEAK", f"{slot.kind_reason}: declare x-jev.kind, source or extract"))
    content_text = slot.kind == "text" and slot.stakes == "content" and slot.fallback in (None, "fill")
    if content_text and not filler:
        notes.append(("WEAK", "no Filler: uncovered bodies → clarify(open)"))
    if depth == 1 and not slot.description and slot.kind not in ("derived", "secret"):
        notes.append(("WARN", "no description"))
    channels = ""
    if tool.tier is Tier.CRITICAL or slot.xjev.channels is not None:
        channels = "channels=" + ",".join(c.value for c in slot.channels)
    return _line(f"{tool.name}.{slot.key}", describe_slot(slot, sources, policy), slot.stakes, notes, tool=tool.name,
                 indent=2 * depth, suffix=channels)  # fmt: skip


def lint_tool(tool: ToolSpec) -> LintLine:
    """The tool line: tier and why, plus description checks."""
    notes: list[tuple[str, str]] = []
    if tool.tier_reason.startswith("fail-safe default"):
        notes.append(("WARN", "tier by fail-safe default: declare x-jev.risk"))
    if not tool.description.strip():
        notes.append(("WARN", "no description"))
    else:
        problem = verb_problem(tool)
        if problem:
            notes.append(("WARN", problem))
    return _line(f"TOOL {tool.name}", f"tier={tool.tier.value} ({tool.tier_reason})", "", notes, tool=tool.name,
                 indent=0)  # fmt: skip


def _walk(slots: Iterable[SlotSpec], depth: int = 1) -> Iterable[tuple[SlotSpec, int]]:
    for slot in slots:
        yield slot, depth
        nested = [*([slot.item] if slot.item is not None else []), *slot.children, *slot.branches]
        yield from _walk(nested, depth + 1)


def _error(name: str, what: str, message: str, *, tool: str | None, indent: int) -> LintLine:
    return LintLine(name, what, "", "ERROR", message, indent, (Finding(name, "ERROR", message or what, tool),))


def _compile(raws: Sequence[RawTool], sidecar: Sidecar | None, sources: Sequence[Any]) -> tuple[
        list[ToolSpec], list[LintLine]]:  # fmt: skip
    try:
        return list(Catalog(raws, sidecar=sidecar, sources=sources)), []
    except Exception:  # noqa: BLE001 - each tool is compiled alone below, and its error reported
        pass
    tools: list[ToolSpec] = []
    errors: list[LintLine] = []
    names = [r.name for r in raws]
    for raw in raws:
        try:
            tools += list(Catalog([raw], sidecar=sidecar, sources=sources))
        except Exception as exc:  # noqa: BLE001 - lint reports a tool that does not compile, whatever the cause
            errors.append(_error(f"TOOL {raw.name}", "does not compile", str(exc), tool=raw.name, indent=0))
    if len(set(names)) != len(names):
        duplicates = sorted(n for n in set(names) if names.count(n) > 1)
        errors.append(_error("CATALOG", "duplicate tool names", str(duplicates), tool=None, indent=2))
    return tools, errors


def lint(
    tools: Catalog | Sequence[Any],
    context: Context | None = None,
    *,
    sidecar: Sidecar | None = None,
    source_specs: Sequence[Mapping[str, Any]] | None = None,
    filler: bool = False,
    policy: Policy | None = None,
) -> LintReport:
    """Lint a catalog (spec §7.5): one line per tool, slot and description overlap, each with its findings.

    ``tools`` is a :class:`Catalog` (linted as compiled, as the Router uses it) or anything
    :meth:`Catalog.from_any` accepts (compiled against the sources of ``context``, a :class:`~jevtools.Context`).
    With a context, a ref slot naming a source that is not a key of ``context.sources`` is an ERROR (the Router
    looks sources up there only, so a Catalog's compile-time sources and ``source_specs`` do not count); without
    one, ``source_specs`` (source entries as in ``jevtools.toml``) or a sidecar's sources are the registered set.
    ``filler``: a Filler will be configured (content text is covered). ``policy``: for the REF shortlist size. Exit
    criteria of the CLI: :attr:`LintReport.ok` (no ERROR); ``--strict`` also fails on any WARN or WEAK finding.
    """
    policy = policy or Policy()
    context_sources = list(context.sources.values()) if context is not None else []
    catalog = tools if isinstance(tools, Catalog) else None
    if catalog is not None:
        catalog = catalog.rebuild(sidecar=sidecar) if sidecar is not None else catalog
        sidecar = catalog.sidecar
    specs = list(source_specs or []) + [dict(s) for s in (sidecar.sources if sidecar else [])]
    objects = [*(catalog.sources if catalog is not None else ()), *context_sources]
    sources = _source_info([_object_spec(s) for s in objects] + specs)
    checked = context is not None or source_specs is not None or bool(specs)
    registered = set(context.sources) if context is not None else None  # the Router reads only these (kinds/ref)
    lines: list[LintLine] = []
    if catalog is not None:
        raws = list(catalog.raw)
    else:
        raws, lines = _load(list(tools))
    names = [r.name for r in raws]
    for raw in raws:
        for where, keys in _unknown_keys(raw, sidecar, names):
            lines.append(_error(where, "unknown x-jev key(s) " + ", ".join(repr(k) for k in keys), "", tool=raw.name,
                                indent=0 if "." not in where else 2))  # fmt: skip
    if catalog is not None:
        compiled: list[ToolSpec] = list(catalog)
    else:
        descriptors = [{"name": name, "provides": list(info.get("provides") or ())} for name, info in
                       _source_info(specs).items()]  # fmt: skip
        compiled, errors = _compile(raws, sidecar, [*context_sources, *descriptors])
        lines += errors
    for tool in compiled:
        lines.append(lint_tool(tool))
        # a list's items inherit the sources the list declares: those are reported on the list's line only
        by_list = {id(s.item): s.source_names for s in tool.walk() if s.item is not None and s.xjev.source is not None}
        for slot, depth in _walk(tool.slots):
            lines.append(lint_slot(tool, slot, sources=sources, checked_sources=checked, filler=filler, policy=policy,
                                   depth=depth, registered=registered,
                                   inherited=by_list.get(id(slot), ())))  # fmt: skip
    pairs = [(a, b, jaccard(a.description, b.description)) for i, a in enumerate(compiled) for b in compiled[i + 1 :]]
    flagged = [p for p in pairs if p[2] >= OVERLAP_WARN]
    shown = flagged or sorted(pairs, key=lambda p: -p[2])[:1]
    for a, b, overlap in shown:
        name, what = f"DESCRIPTIONS '{a.name}' vs '{b.name}':", f"token overlap {overlap:.2f}"
        notes = [("WARN", f"{what} (warn ≥ {OVERLAP_WARN})")] if overlap >= OVERLAP_WARN else []
        line = _line(name, what, "", notes, tool=None, indent=0)
        lines.append(LintLine(name, what, "", line.status, f"(warn ≥ {OVERLAP_WARN})", 0, line.findings))
    return LintReport(tuple(lines))


__all__ = [
    "COMMON_VERBS",
    "K_DILUTION",
    "OVERLAP_WARN",
    "Finding",
    "LintLine",
    "LintReport",
    "describe_slot",
    "generic_identity_span",
    "jaccard",
    "lint",
    "lint_slot",
    "lint_tool",
    "verb_problem",
]
