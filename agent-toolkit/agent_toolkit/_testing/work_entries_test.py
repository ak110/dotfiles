import pathlib

import pytest

from agent_toolkit._testing import work_entries, work_probe

_SCRIPT = """
import json, sys

def listing(size):
    from {module} import {name}
    return {name}(size)

SCENARIOS = {{"{scenario}": listing}}
{numbers}
if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    counts = {{"list": SCENARIOS[sys.argv[2]](int(sys.argv[4]))}}
    print(json.dumps({{"counts": counts, "checks": {{}}}}))
"""


def _tree(
    root: pathlib.Path, *, module: str, name: str, work: str = "16", scenario: str = "listing", numbers: str = ""
) -> pathlib.Path:
    script = root / "agent_toolkit" / "_testing" / "work_scenarios.py"
    script.parent.mkdir(parents=True)
    script.write_text(_SCRIPT.format(module=module, name=name, scenario=scenario, numbers=numbers), encoding="utf-8")
    (root / f"{module}.py").write_text(f"def {name}(size):\n    return {work}\n", encoding="utf-8")
    return root


_ENTRY = work_entries.in_process("listing", "listing")


@pytest.mark.parametrize(("work", "ok"), [("16", True), ("16 + size", False)])
def test_moved_function_is_compared_and_only_added_work_fails(tmp_path: pathlib.Path, work: str, ok: bool) -> None:
    base = _tree(tmp_path / "base", module="old_place", name="old_name")
    candidate = _tree(tmp_path / "candidate", module="new_place", name="new_name", work=work)
    before, after = work_entries.compare_series(_ENTRY, base, candidate, tmp_path)
    assert work_probe.judge_against_base(before, after).ok is ok


@pytest.mark.parametrize(
    "candidate",
    [{"scenario": "added"}, {"numbers": 'CONTENT_NUMBERS = {"listing": 2}'}],
    ids=["基点にないシナリオ", "数える内容を変えた"],
)
def test_incomparable_scenario_is_unavailable(tmp_path: pathlib.Path, candidate: dict[str, str]) -> None:
    base = _tree(tmp_path / "base", module="place", name="work")
    changed = _tree(tmp_path / "candidate", module="place", name="work", **candidate)
    entry = work_entries.in_process("entry", candidate.get("scenario", "listing"))
    with pytest.raises(work_entries.EntryUnavailable):
        work_entries.compare_series(entry, base, changed, tmp_path)


def test_scenario_missing_in_candidate_fails(tmp_path: pathlib.Path) -> None:
    base = _tree(tmp_path / "base", module="place", name="work")
    changed = _tree(tmp_path / "candidate", module="place", name="work", scenario="other")
    with pytest.raises(work_probe.MissingMeasurement):
        work_entries.compare_series(_ENTRY, base, changed, tmp_path)


def test_scenario_broken_in_candidate_fails(tmp_path: pathlib.Path) -> None:
    base = _tree(tmp_path / "base", module="place", name="work")
    broken = _tree(tmp_path / "candidate", module="place", name="work")
    (broken / "place.py").unlink()
    with pytest.raises(work_probe.MissingMeasurement):
        work_entries.compare_series(_ENTRY, base, broken, tmp_path)
