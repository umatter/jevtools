## What and why

<!-- One paragraph: the behaviour that changes and the reason. Link the issue if there is one. -->

## Checklist

- [ ] `ruff check .`, `ruff format --check .` and `mypy` are clean; `python -m pytest -q` passes (Python 3.11 for the
      golden fixtures).
- [ ] A change to specified behaviour has an entry in `docs/DECISIONS.md` (`§section: issue → decision`).
- [ ] Golden fixtures (`tests/golden/`): untouched, or regenerated under Python 3.11 for the cases this change moves,
      with the reason above. Any byte change there is a protocol change.
- [ ] Generated artifacts are up to date (`--check` on the generators listed in CLAUDE.md "Commands").
- [ ] Benchmark numbers in `docs/BENCH.md` are rerun if the oracle ceiling moves; no number from the scripted backend,
      the simulator or the oracle is presented as Jev's accuracy.
- [ ] No code path synthesizes an argument value, and no tool-output text can reach a write-side identity or amount
      slot (the "bind, don't write" and channel rules).
- [ ] `CHANGELOG.md` has an entry under "Unreleased".
