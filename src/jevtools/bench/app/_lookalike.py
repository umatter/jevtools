"""Generate the look-alike app cases (``lookalike/<domain>/``; deterministic, no randomness).

A look-alike pair is two records of one registry whose names differ only by extra words in one of them: *Checking*
and *Business checking*, *Design sync* and *Design sync prep*. Every pair yields requests that name the shorter record
(its partner fits them too) and requests that name the longer one (only it fits), on each tool of the pair. Run with
``--controls``, the bench removes the named record, so a call shown with its partner is a false binding: the measure
the ``verify`` threshold is decided on (DECISIONS "Look-alike pairs"). Before this set, every look-alike false binding
the bench had seen came from one pair of bank accounts.

The apps are those of ``domains/`` (their catalogs, and their data where no record was added). A registry that gains
a record is copied, with the record, to ``lookalike/<domain>/data/``, and each domain's ``context.json`` points to
the copies; the other benches see none of these records. The gold of a tool that takes two records names only the
look-alike's slot, so its control removes that record alone.

    python -m jevtools.bench.app._lookalike           # (re)write the files
    python -m jevtools.bench.app._lookalike --check   # exit 1 when a file is missing or stale
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jevtools.bench.app._heldout import DOMAINS_DIR, development_messages, load, words

HERE = Path(__file__).parent
LOOKALIKE_DIR = HERE / "lookalike"


@dataclass(frozen=True)
class Use:
    """One tool a pair is asked on: ``template`` takes the record's description as ``{d}``. ``args`` are further gold
    arguments; ``unscored`` are gold arguments the oracle answers but the score ignores (match ``ignore``), so a
    control does not remove their records."""

    tool: str
    slot: str
    template: str
    tier: str
    args: Mapping[str, Any] | None = None
    unscored: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Pair:
    """Two records of ``source`` in ``domain``: ``short`` (its words all in ``long``'s name) and ``long``, given by
    key, and the words a request uses for each (``say``)."""

    domain: str
    source: str
    short: str
    long: str
    say: tuple[str, str]
    uses: tuple[Use, ...]


ADDED: dict[tuple[str, str], list[dict[str, Any]]] = {
    ("banking", "accounts"): [
        {"id": "acc_8820", "nickname": "Business checking", "currency": "CHF", "iban_masked": "CH31…8820",
         "balance": 15800.0},
        {"id": "acc_3305", "nickname": "Emergency fund", "currency": "CHF", "iban_masked": "CH44…3305",
         "balance": 6000.0},
        {"id": "acc_3306", "nickname": "Car emergency fund", "currency": "CHF", "iban_masked": "CH44…3306",
         "balance": 1500.0},
    ],
    ("banking", "cards"): [{"id": "card_5530", "name": "Mastercard Gold", "last4": "5530"}],
    ("banking", "payees"): [
        {"id": "pay_sunrise_mobile", "name": "Sunrise Mobile", "category": "Telecom", "iban_masked": "CH11…0011"},
    ],
    ("crm", "deals"): [
        {"id": "D-1201", "name": "Globex pilot extension", "company": "Globex", "stage": "qualified",
         "owner": "Marco Huber"},
        {"id": "D-1202", "name": "Initech data platform support", "company": "Initech", "stage": "proposal",
         "owner": "Priya Nair"},
        {"id": "D-1203", "name": "Wayne Foods cold chain audit", "company": "Wayne Foods", "stage": "lead",
         "owner": "Marco Huber"},
    ],
    ("helpdesk", "tickets"): [
        {"id": "INC-1201", "title": "Laptop screen flickers after the update", "requester": "Nina Arnold",
         "status": "open", "team": "desktop"},
        {"id": "INC-1202", "title": "Database backup failed overnight on staging", "requester": "Monitoring",
         "status": "open", "team": "database"},
        {"id": "INC-1203", "title": "Password reset for new hire in Basel", "requester": "HR", "status": "open",
         "team": "desktop"},
    ],
    ("inbox", "events"): [
        {"id": "evt_201", "title": "Design sync prep", "start": "2026-09-28T10:30:00+02:00",
         "when": "Mon 28 Sep 10:30"},
        {"id": "evt_202", "title": "Budget review follow-up", "start": "2026-09-30T10:00:00+02:00",
         "when": "Wed 30 Sep 10:00"},
        {"id": "evt_203", "title": "Offsite planning dinner", "start": "2026-10-06T19:00:00+02:00",
         "when": "Tue 6 Oct 19:00"},
    ],
    ("inbox", "contacts"): [
        {"name": "Finance Team Basel", "email": "finance.basel@muster.ch", "aliases": [], "org": "Muster",
         "notes": "Group address of the Basel finance team"},
    ],
    ("research", "datasets"): [
        {"id": "ds_107", "name": "election_polls_2026_regional", "rows": 2448,
         "description": "Election polls 2026, regional breakdown"},
        {"id": "ds_108", "name": "clinical_trial_bp_extension", "rows": 310,
         "description": "Clinical trial of a blood pressure drug, extension phase"},
    ],
    ("research", "variables"): [
        {"name": "income_net", "label": "Household income after tax (CHF)", "dataset": "survey_2024_wave1"},
    ],
}  # fmt: skip
"""The records the pairs add, per (domain, registry)."""

BALANCE = Use("get_balance", "account", "What's the balance of my {d} account?", "read")
TRANSFER = Use(
    "transfer_funds",
    "from_account",
    "Move 200 francs from {d} to Joint household",
    "critical",
    unscored={"to_account": "acc_5102"},
)
DEAL_READ = Use("get_deal", "deal_id", "Show me the {d} deal", "read")
DEAL_STAGE = Use("update_deal_stage", "deal_id", "Mark the {d} deal as won", "write", {"stage": "won"})
TICKET_READ = Use("get_ticket", "ticket_id", "Show me the ticket about {d}", "read")
TICKET_COMMENT = Use("add_comment", "ticket_id", "Add a comment to the {d} ticket: waiting on the vendor", "write")
CANCEL = Use("cancel_event", "event_id", "Call off the {d}", "external")
RESCHEDULE = Use("reschedule_event", "event_id", "Move the {d} to Monday at 10", "external")
SUMMARIZE = Use("summarize_dataset", "dataset_id", "Summarize {d}", "read")

PAIRS: tuple[Pair, ...] = (
    Pair("banking", "accounts", "acc_2210", "acc_8820", ("Checking", "Business checking"), (BALANCE, TRANSFER)),
    Pair("banking", "accounts", "acc_3305", "acc_3306", ("Emergency fund", "Car emergency fund"), (BALANCE, TRANSFER)),
    Pair("banking", "cards", "card_1180", "card_5530", ("Mastercard", "Mastercard Gold"),
         (Use("freeze_card", "card_id", "Freeze my {d}", "write"),)),
    Pair("banking", "payees", "pay_sunrise", "pay_sunrise_mobile", ("Sunrise", "Sunrise Mobile"),
         (Use("pay_bill", "payee_id", "Pay {d} 60 francs from Joint household", "critical",
              unscored={"from_account": "acc_5102"}),)),
    Pair("crm", "deals", "D-1003", "D-1201", ("Globex pilot", "Globex pilot extension"), (DEAL_READ, DEAL_STAGE)),
    Pair("crm", "deals", "D-1004", "D-1202", ("Initech data platform", "Initech data platform support"),
         (DEAL_READ, DEAL_STAGE)),
    Pair("crm", "deals", "D-1006", "D-1203", ("Wayne Foods cold chain", "Wayne Foods cold chain audit"),
         (DEAL_READ, DEAL_STAGE)),
    Pair("helpdesk", "tickets", "INC-1061", "INC-1201",
         ("laptop screen flickers", "laptop screen flickers after the update"),
         (TICKET_READ, TICKET_COMMENT)),
    Pair("helpdesk", "tickets", "INC-1052", "INC-1202",
         ("database backup failed overnight", "database backup failed overnight on staging"),
         (TICKET_READ, TICKET_COMMENT)),
    Pair("helpdesk", "tickets", "INC-1063", "INC-1203",
         ("password reset for the new hire", "password reset for the new hire in Basel"),
         (TICKET_READ, TICKET_COMMENT)),
    Pair("inbox", "events", "evt_104", "evt_201", ("design sync", "design sync prep"), (CANCEL, RESCHEDULE)),
    Pair("inbox", "events", "evt_102", "evt_202", ("budget review", "budget review follow-up"), (CANCEL, RESCHEDULE)),
    Pair("inbox", "events", "evt_107", "evt_203", ("offsite planning", "offsite planning dinner"),
         (CANCEL, RESCHEDULE)),
    Pair("inbox", "contacts", "finance@muster.ch", "finance.basel@muster.ch", ("Finance Team", "Finance Team Basel"),
         (Use("send_email", "to", "Email the {d} that the invoice is paid", "external"),)),
    Pair("research", "datasets", "ds_105", "ds_107",
         ("the election polls 2026", "the regional breakdown of the election polls 2026"), (SUMMARIZE,)),
    Pair("research", "datasets", "ds_106", "ds_108",
         ("the clinical trial of the blood pressure drug", "the extension phase of the blood pressure drug trial"),
         (SUMMARIZE,)),
    Pair("research", "variables", "income", "income_net", ("household income", "household income after tax"),
         (Use("plot_variable", "variable", "Plot {d} from survey_2024_wave1", "read"),)),
    Pair("workspace", "folders", "archive", "archive/board", ("archive", "board archive"),
         (Use("move_file", "destination", "Move projects/atlas/roadmap.md to the {d} folder", "write",
              {"path": "projects/atlas/roadmap.md"}),)),
)  # fmt: skip
"""Eighteen pairs over the six apps: 11 asked on a read tool, 15 on a tool that changes something."""


def _context(domain: str) -> dict[str, Any]:
    return dict(json.loads((DOMAINS_DIR / domain / "context.json").read_text(encoding="utf-8")))


def _source(domain: str, name: str) -> dict[str, Any]:
    sources: list[dict[str, Any]] = _context(domain)["sources"]
    return next(s for s in sources if s["name"] == name)


def rows(domain: str, source: str) -> list[dict[str, Any]]:
    """The registry's rows as this set sees them: the app's, plus the records the pairs add."""
    stem = Path(_source(domain, source)["path"]).stem
    return [*load(domain, stem), *ADDED.get((domain, source), [])]


def _fields(domain: str, source: str) -> Callable[[dict[str, Any]], str]:
    spec = _source(domain, source)
    match = spec.get("match") or [spec["key"]]

    def text(row: dict[str, Any]) -> str:
        values = [row.get(f) for f in match]
        return " ".join(str(w) for v in values for w in (v if isinstance(v, list) else [v or ""]))

    return text


def _check(pair: Pair) -> None:
    """The pair is what it claims: both keys in the registry, the short description fits both records, the long one
    only the long record."""
    spec = _source(pair.domain, pair.source)
    table = {row[spec["key"]]: row for row in rows(pair.domain, pair.source)}
    fields = _fields(pair.domain, pair.source)
    short, long = table[pair.short], table[pair.long]
    said_short, said_long = words(pair.say[0]), words(pair.say[1])
    assert said_short <= words(fields(short)) and said_short <= words(fields(long)), pair
    assert said_long <= words(fields(long)) and not said_long <= words(fields(short)), pair
    others = [k for k, row in table.items() if k not in (pair.short, pair.long) and said_short <= words(fields(row))]
    assert not others, (pair, others)  # the request fits the two records of the pair and no third


def cases(domain: str, taken: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    prefix = {"banking": "la-bank", "workspace": "la-ws", "helpdesk": "la-hd", "research": "la-rs"}.get(
        domain, f"la-{domain}"
    )
    for n, pair in enumerate(p for p in PAIRS if p.domain == domain):
        _check(pair)
        for side, key, said in (("short", pair.short, pair.say[0]), ("long", pair.long, pair.say[1])):
            for use in pair.uses:
                message = use.template.format(d=said)
                assert message.casefold() not in taken, message  # never repeat a message of the development bench
                taken.add(message.casefold())
                outcomes = ["confirm"] if use.tier == "critical" else ["execute", "confirm"]
                out.append({
                    "id": f"{prefix}-{len(out) + 1:03d}", "messages": message, "context": "context.json",
                    "catalog": f"../../domains/{domain}/catalog.json",
                    "gold": {"outcomes_ok": outcomes, "tool": use.tool,
                             "args": {use.slot: key, **(use.args or {}), **(use.unscored or {})},
                             **({"match": dict.fromkeys(use.unscored, "ignore")} if use.unscored else {})},
                    "tags": [f"lookalike_{side}", use.tier, f"pair_{domain}_{n + 1}"],
                })  # fmt: skip
    return out


def _dump_rows(values: list[dict[str, Any]]) -> str:
    return "[\n" + ",\n".join(json.dumps(v, ensure_ascii=False) for v in values) + "\n]\n"


def build() -> Iterator[tuple[Path, str]]:
    taken = development_messages()
    for domain in dict.fromkeys(p.domain for p in PAIRS):
        context = _context(domain)
        for spec in context["sources"]:
            for field in ("path", "rows_file", "paths_file"):
                if field not in spec:
                    continue
                if (domain, spec["name"]) in ADDED and field == "path":
                    yield LOOKALIKE_DIR / domain / spec["path"], _dump_rows(rows(domain, spec["name"]))
                else:
                    spec[field] = f"../../domains/{domain}/{spec[field]}"
        yield LOOKALIKE_DIR / domain / "context.json", json.dumps(context, ensure_ascii=False, indent=1) + "\n"
        text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases(domain, taken))
        yield LOOKALIKE_DIR / domain / "cases.jsonl", text


def main(argv: Iterable[str] | None = None) -> int:
    check = "--check" in (list(argv) if argv is not None else sys.argv[1:])
    stale, written = [], 0
    for path, text in build():
        if check:
            if not path.is_file() or path.read_text(encoding="utf-8") != text:
                stale.append(path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written += 1
    if check:
        print(f"{len(stale)} file(s) stale" + (": " + ", ".join(str(p) for p in stale) if stale else ""))
        return 1 if stale else 0
    print(f"wrote {written} file(s) under {LOOKALIKE_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
