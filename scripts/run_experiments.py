"""Run the §11.2 experiments E1–E10 on the held-out app-bench cases and keep every Jev answer.

    python scripts/run_experiments.py E4 --out runs/experiments-2026-12-15          # one experiment, live
    python scripts/run_experiments.py E2 E3 --limit 10 --offline --out /tmp/x   # harness check, not evidence
    python scripts/run_experiments.py E5 E7 --replay rec --out /tmp/y   # offline, from a recording

Each experiment writes into ``OUT/<id>/``:

- ``result.json``: :meth:`ExperimentResult.to_dict` plus the run's facts (cases, decisions, backend failures, cost,
  minutes, the backend and model);
- ``cassette.jsonl``: every live exchange (record mode), with each response's ``usage.cost``;
- ``<name>.report.json``: each :class:`EvalReport` the experiment built, without traces.

Live answers vary between runs, so a rerun measures again; the cassette is the record of this run. A request that
times out or is throttled is retried with backoff before the router sees it (``Retrying``); what still fails is
counted under ``backend_failures`` and scored as the router scores it (fail closed), never as a correct decision.

``--replay DIR`` re-runs the experiments on the answers in ``DIR/<id>/cassette.jsonl``, with no key and no network.
Repeated requests get their recorded answers in order. A request the recording lacks fails closed and is counted
under ``misses`` (E9 asks Jev nothing and has no cassette). A replay with no misses reproduces the recorded
``result.json`` apart from its ``run`` block and E1's ``probed_at``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from jevtools.backends.auto import auto
from jevtools.backends.base import Backend
from jevtools.backends.cassette import Cassette
from jevtools.backends.errors import JevRateLimited, JevUnavailable
from jevtools.bench.app.runner import heldout_dir, load_domain
from jevtools.eval.experiments import EXPERIMENTS, run_experiment
from jevtools.eval.harness import router_factory_for
from jevtools.wire import DecisionRequest, DecisionResponse


class Retrying:
    """A backend that retries transient failures (timeouts, throttling) of ``inner`` with exponential backoff."""

    def __init__(self, inner: Backend, attempts: int = 4) -> None:
        self.inner = inner
        self.model = inner.model
        self.name = inner.name
        self.attempts = attempts
        self.retries = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        for attempt in range(self.attempts):
            try:
                return self.inner.decide(request)
            except (JevUnavailable, JevRateLimited):
                if attempt == self.attempts - 1:
                    raise
                self.retries += 1
                time.sleep(5.0 * 3**attempt)
        raise AssertionError("unreachable")

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        import asyncio

        for attempt in range(self.attempts):
            try:
                return await self.inner.adecide(request)
            except (JevUnavailable, JevRateLimited):
                if attempt == self.attempts - 1:
                    raise
                self.retries += 1
                await asyncio.sleep(5.0 * 3**attempt)
        raise AssertionError("unreachable")


def heldout_cases(limit: int | None) -> list[Any]:
    names = sorted(p.name for p in heldout_dir().iterdir() if (p / "cases.jsonl").is_file())
    cases = [case for name in names for case in load_domain(name, heldout_dir())]
    return cases[:limit] if limit is not None else cases


def cassette_cost(path: Path) -> tuple[int, float | None]:
    """Exchanges in a cassette and the sum of their reported ``usage.cost`` (None when none reported one)."""
    if not path.exists():
        return 0, None
    n, costs = 0, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            n += 1
            cost = ((json.loads(line).get("response") or {}).get("usage") or {}).get("cost")
            if cost is not None:
                costs.append(float(cost))
    return n, (sum(costs) if costs else None)


def write(out: Path, result: Any, run: dict[str, Any]) -> None:
    """``result.json`` (the result plus the ``run`` block) and one ``<name>.report.json`` per report."""
    doc = {**result.to_dict(), "run": run}
    (out / "result.json").write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")
    for name, report in result.reports.items():
        report.save(out / f"{name}.report.json", traces=False)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("ids", nargs="+", help="experiment ids (E1 … E10)")
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--limit", type=int, default=None, help="only the first N held-out cases")
    p.add_argument("--offline", action="store_true", help="run on the offline LexicalSimulator (not evidence)")
    p.add_argument("--replay", metavar="DIR", default=None, help="replay DIR/<id>/cassette.jsonl, no Jev call")
    args = p.parse_args(argv)

    cases = heldout_cases(args.limit)
    for eid in (e.upper() for e in args.ids):
        if eid not in EXPERIMENTS:
            print(f"unknown experiment {eid}", file=sys.stderr)
            return 2
        out = Path(args.out) / eid
        out.mkdir(parents=True, exist_ok=True)
        if args.replay is not None:
            replayed = Path(args.replay) / eid / "cassette.jsonl"
            if not replayed.is_file() and EXPERIMENTS[eid].live:
                print(f"{replayed} not found", file=sys.stderr)
                return 1
            backend = Cassette(replayed, mode="replay", sequence=True)
            started, stamp = time.monotonic(), time.strftime("%Y-%m-%dT%H:%M:%S%z")
            result = run_experiment(eid, cases, router_factory_for(backend), backend=backend)
            minutes = (time.monotonic() - started) / 60
            run = {"cases": len(cases), "decisions": {name: len(r.records) for name, r in result.reports.items()},
                   "replayed": str(replayed), "hits": backend.hits, "misses": backend.misses,
                   "backend": backend.name, "model": backend.model, "started": stamp}  # fmt: skip
            write(out, result, run)
            print(f"{eid}: {result.status}, replayed in {minutes:.1f} min, {backend.misses} misses", flush=True)
            continue
        tape = out / "cassette.jsonl"
        if tape.exists() and tape.stat().st_size:
            print(f"{tape} already holds a run; use a new --out", file=sys.stderr)
            return 1
        env = {**os.environ, "JEVTOOLS_BACKEND": "simulator"} if args.offline else None
        live = auto(allow_offline=args.offline, env=env)
        retrying = Retrying(live)
        backend = Cassette(tape, mode="record", inner=retrying)
        factory = router_factory_for(backend)
        started, stamp = time.monotonic(), time.strftime("%Y-%m-%dT%H:%M:%S%z")
        result = run_experiment(eid, cases, factory, allow_offline=args.offline, backend=backend)
        minutes = (time.monotonic() - started) / 60
        exchanges, cost = cassette_cost(tape)
        failures = {name: sum(1 for r in report.records if r.stage == "backend")
                    for name, report in result.reports.items()}  # fmt: skip
        run = {
            "cases": len(cases), "decisions": {name: len(r.records) for name, r in result.reports.items()},
            "backend_failures": failures, "retries": retrying.retries, "exchanges": exchanges, "cost_usd": cost,
            "minutes": round(minutes, 1), "backend": live.name, "model": live.model,
            "started": stamp,
        }  # fmt: skip
        write(out, result, run)
        print(f"{eid}: {result.status} in {minutes:.1f} min, {exchanges} exchanges, cost {cost}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
