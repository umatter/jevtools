"""The CI workflows run every property test file: the main test job skips tests/property, so a new file there runs
only if the property job's matrix (and the weekly explore matrix) lists it."""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _matrix_files(workflow: str, job: str) -> set[str]:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return set(doc["jobs"][job]["strategy"]["matrix"]["file"])


@pytest.mark.parametrize(("workflow", "job"), [("ci.yml", "property"), ("property-explore.yml", "explore")])
def test_every_property_test_file_runs_in_ci(workflow: str, job: str) -> None:
    files = {p.stem for p in (ROOT / "tests" / "property").glob("test_*.py")}
    assert _matrix_files(workflow, job) == files


def test_the_main_test_job_leaves_the_property_tests_to_their_own_job() -> None:
    doc = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    runs = " ".join(step.get("run", "") for step in doc["jobs"]["test"]["steps"])
    assert "--ignore=tests/property" in runs
