"""docs/THREAT_MODEL.md stays honest: what it names exists, it covers SECURITY.md's scope and the property tests, and
its list of open strict xfails is the suite's.

Everything is read with ``ast`` and regular expressions: no jevtools module is imported, so an optional dependency
(LangChain, Pydantic AI) never decides whether a name exists.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
THREAT_MODEL = ROOT / "docs" / "THREAT_MODEL.md"
SECURITY = ROOT / "SECURITY.md"
PROPERTY = ROOT / "tests" / "property"

IN_SCOPE_KEYS = {
    "scope:bind": "no candidate pool nominated",
    "scope:channels": "reaching an identity or amount slot",
    "scope:fail-closed": "after a missing or failed jev answer",
    "scope:critical": "critical-tier call executed without confirmation",
    "scope:serve-data": "changes another client's pending cards",
    "scope:front-door": "front door",
    "scope:principals": "another principal resuming",
    "scope:fallback": "`fallback_llm` with",
    "scope:secrets": "secrets (api keys",
    "scope:run-store": "an agent run store",
}
"""One key per SECURITY.md "In scope" bullet, and a phrase (lower case) that identifies the bullet. A new or reworded
bullet that no phrase matches fails :func:`test_every_in_scope_bullet_has_one_key`: give it a key here and claim it
in an attacker class of the threat model."""

NODE_ID = re.compile(r"^(?P<path>tests/[\w/.-]+\.py)(?P<names>(?:::[A-Za-z_]\w*)*)(?:\[[^\]]*\])?$")
"""A pytest node id or a test file: ``tests/…py``, ``tests/…py::name``, ``tests/…py::Class::name[param]``."""
SOURCE_PATH = re.compile(r"^src/jevtools/[\w/.-]+\.py$")
DOTTED = re.compile(r"^jevtools(?:\.[A-Za-z_]\w*)+$")
"""A reference into the package: ``jevtools.module.function`` or ``jevtools.module.Class.method``."""
FILE_SUFFIXES = {"toml", "json", "jsonl", "yaml", "yml", "md", "py", "txt"}
"""``jevtools.toml`` is a file name, not a module path."""


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def without_fences(doc: str) -> str:
    return re.sub(r"^```.*?^```", "", doc, flags=re.DOTALL | re.MULTILINE)


def code_spans(doc: str) -> list[str]:
    return re.findall(r"`([^`\n]+)`", without_fences(doc))


def section(doc: str, heading: str) -> str:
    """The body of the section whose heading line is ``heading``, up to the next heading of the same or a higher
    level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = doc.splitlines()
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if re.match(rf"^#{{1,{level}}} ", lines[i])), len(lines))
    return "\n".join(lines[start:end])


def node_ids(doc: str) -> list[str]:
    return [span for span in code_spans(doc) if NODE_ID.match(span) and "::" in span]


# --------------------------------------------------------------------------------------------------------------------
# resolution by AST
# --------------------------------------------------------------------------------------------------------------------


@cache
def parsed(path: Path) -> ast.Module:
    return ast.parse(text(path), filename=str(path))


def _defined(body: list[ast.stmt], name: str) -> ast.stmt | None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return node
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return node
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return node
    return None


def _resolve(body: list[ast.stmt], names: list[str]) -> bool:
    node = _defined(body, names[0])
    if node is None:
        return False
    if len(names) == 1:
        return True
    return isinstance(node, ast.ClassDef) and _resolve(node.body, names[1:])


def named_test_exists(node_id: str) -> bool:
    match = NODE_ID.match(node_id)
    assert match is not None, node_id
    path = ROOT / match["path"]
    if not path.is_file():
        return False
    names = [n for n in match["names"].split("::") if n]
    return not names or _resolve(parsed(path).body, names)


def module_file(parts: list[str]) -> Path | None:
    base = ROOT / "src" / Path(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def reference_exists(dotted: str) -> bool:
    """``jevtools.a.b.C.m``: the longest prefix that is a module file, then the rest defined in it."""
    parts = dotted.split(".")
    for cut in range(len(parts), 0, -1):
        path = module_file(parts[:cut])
        if path is not None:
            rest = parts[cut:]
            return not rest or _resolve(parsed(path).body, rest)
    return False


def _is_reference(span: str) -> bool:
    return bool(DOTTED.match(span)) and span.rsplit(".", 1)[1] not in FILE_SUFFIXES


# --------------------------------------------------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------------------------------------------------


def test_every_named_test_exists() -> None:
    """Every ``tests/…py::name`` node id resolves to a test function or class in that file (a parametrized id by its
    base name), and every ``tests/…`` path is a file (or, ending in ``/``, a directory)."""
    spans = [span for span in code_spans(text(THREAT_MODEL)) if span.startswith("tests/")]
    assert spans, "the threat model names no tests"
    missing = sorted({
        span for span in spans
        if not ((ROOT / span).is_dir() if span.endswith("/") else NODE_ID.match(span) and named_test_exists(span))
    })  # fmt: skip
    assert missing == [], "named in docs/THREAT_MODEL.md but not found"


def test_every_named_source_exists() -> None:
    """Every ``jevtools.module.function`` / ``jevtools.module.Class.method`` and every ``src/jevtools/…py`` path the
    threat model names is defined."""
    spans = code_spans(text(THREAT_MODEL))
    references = sorted({span for span in spans if _is_reference(span)})
    assert len(references) > 50, "the threat model should name its enforcement sites"
    missing = [ref for ref in references if not reference_exists(ref)]
    missing += [span for span in spans if SOURCE_PATH.match(span) and not (ROOT / span).is_file()]
    assert missing == [], "named in docs/THREAT_MODEL.md but not defined"


def in_scope_bullets() -> list[str]:
    body = section(text(SECURITY), "## In scope")
    bullets = re.split(r"^- ", body, flags=re.MULTILINE)[1:]
    return [" ".join(bullet.split()) for bullet in bullets]


def test_every_in_scope_bullet_has_one_key() -> None:
    bullets = in_scope_bullets()
    assert len(bullets) >= len(IN_SCOPE_KEYS)
    for bullet in bullets:
        keys = [key for key, phrase in IN_SCOPE_KEYS.items() if phrase in bullet.lower()]
        assert len(keys) == 1, f"SECURITY.md In scope bullet needs exactly one key in IN_SCOPE_KEYS: {bullet!r}"
    for key, phrase in IN_SCOPE_KEYS.items():
        assert sum(phrase in bullet.lower() for bullet in bullets) == 1, f"{key}: {phrase!r} matches no single bullet"


def attacker_classes() -> dict[str, str]:
    body = section(text(THREAT_MODEL), "## 3. Attacker classes")
    parts = re.split(r"^### (A\d+)\. .*$", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_in_scope_bullet_is_claimed_by_an_attacker_class() -> None:
    classes = attacker_classes()
    assert len(classes) >= 8
    claimed: dict[str, list[str]] = {}
    for name, body in classes.items():
        line = next((ln for ln in body.splitlines() if ln.startswith("In scope:")), None)
        assert line is not None, f"{name} has no 'In scope:' line"
        for key in re.findall(r"`(scope:[\w-]+)`", line):
            assert key in IN_SCOPE_KEYS, f"{name} claims an unknown key {key}"
            claimed.setdefault(key, []).append(name)
    assert sorted(set(IN_SCOPE_KEYS) - set(claimed)) == []
    legend = section(text(THREAT_MODEL), "## 3. Attacker classes")
    assert all(f"`{key}`" in legend.split("### A1.")[0] for key in IN_SCOPE_KEYS), "the key table lists every key"


def test_every_attacker_class_names_its_parts() -> None:
    for name, body in attacker_classes().items():
        for part in ("Capability.", "Goal.", "Stopped by.", "Enforced in.", "Tests.", "Residual risk."):
            assert f"**{part}**" in body, f"{name} lacks {part}"
        assert "`tests/" in section_of(body, "**Tests.**"), f"{name} names no test"


def section_of(body: str, label: str) -> str:
    """The text of one labelled part of an attacker class, up to the next labelled part."""
    return re.split(r"^- \*\*", body.split(label, 1)[1], flags=re.MULTILINE)[0]


def property_tests() -> Iterator[str]:
    for path in sorted(PROPERTY.glob("test_*.py")):
        if path.name == "test_strategies.py":  # checks the strategies, not an invariant
            continue
        for node in parsed(path).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                yield f"{path.relative_to(ROOT).as_posix()}::{node.name}"


def test_every_property_test_is_mapped_to_an_invariant() -> None:
    """Section 4 maps every invariant to the property tests that check it; a property test it does not name is a claim
    the threat model does not know about."""
    mapped = set(node_ids(section(text(THREAT_MODEL), "## 4. Invariants")))
    unmapped = sorted(set(property_tests()) - mapped)
    assert unmapped == [], "add these to an invariant in docs/THREAT_MODEL.md section 4"


def strict_property_bug_xfails() -> set[str]:
    found: set[str] = set()
    for path in sorted(PROPERTY.glob("test_*.py")):
        for node in parsed(path).body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                source = ast.unparse(deco)
                if "xfail" in source and "property-bug" in source and "strict=True" in source:
                    found.add(f"{path.relative_to(ROOT).as_posix()}::{node.name}")
    return found


def test_the_open_xfails_are_the_suites() -> None:
    listed = set(node_ids(section(text(THREAT_MODEL), "### Open strict xfails")))
    assert listed == strict_property_bug_xfails(), "docs/THREAT_MODEL.md 'Open strict xfails' is out of date"


def test_the_profiles_are_described_as_configured() -> None:
    """The example counts section 5 gives are the ones tests/property/conftest.py registers."""
    counts: dict[str, int] = {}
    for node in ast.walk(parsed(PROPERTY / "conftest.py")):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "register_profile":
            name = ast.literal_eval(node.args[0])
            kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg == "max_examples"}
            counts[name] = kwargs["max_examples"]
    doc = " ".join(section(text(THREAT_MODEL), "## 5. How we test").split())
    assert f"`default` runs {counts['default']} derandomized examples" in doc
    assert f"`explore` draws {counts['explore']:,} fresh random examples" in doc


@pytest.mark.parametrize("path", ["README.md", "SECURITY.md", "docs/ARCHITECTURE.md"])
def test_the_threat_model_is_linked(path: str) -> None:
    assert "THREAT_MODEL.md" in text(ROOT / path)


def test_the_checks_catch_a_missing_name() -> None:
    """Guard against a vacuous suite: a misspelt test, method or module is reported."""
    assert named_test_exists("tests/property/test_bind.py::test_the_backend_cannot_write_a_value")
    assert named_test_exists("tests/serve/test_frontdoor.py::test_the_body_limit_is_a_413[x-1]")
    assert not named_test_exists("tests/property/test_bind.py::test_the_backend_can_write_a_value")
    assert reference_exists("jevtools.router.Router.check")
    assert reference_exists("jevtools.spec.infer.CRITICAL_CUES")
    assert reference_exists("jevtools.adapters.pending.InMemoryPendingStore.take")
    assert not reference_exists("jevtools.router.Router.chekc")
    assert not reference_exists("jevtools.nonexistent.thing")
    assert not _is_reference("jevtools.toml")
