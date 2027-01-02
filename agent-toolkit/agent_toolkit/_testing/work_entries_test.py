import pathlib
import time

import pytest

from agent_toolkit._testing import process_state, work_entries, work_probe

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


_DETACHING = """
import json, os, pathlib, subprocess, sys
sys.path.insert(0, {package!r})
from agent_toolkit._common import windows_job
started = pathlib.Path({started!r})
process = windows_job.start_independent_process(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    windows=os.name == "nt", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
with started.open("a") as stream:
    stream.write(f"{{process.pid}}\\n")
print(json.dumps({{"counts": {{}}, "checks": {{}}}}))
"""


@pytest.mark.windows
@pytest.mark.parametrize(
    ("name", "script"), [("sessionend_body", "_testing/work_scenarios.py"), ("hook_sessionend", "hook.py")]
)
def test_detached_processes_do_not_outlive_the_measurement(tmp_path: pathlib.Path, name: str, script: str) -> None:
    started = tmp_path / "started"
    package = str(pathlib.Path(__file__).resolve().parents[2])
    path = tmp_path / "tree" / "agent_toolkit" / script
    path.parent.mkdir(parents=True)
    path.write_text(_DETACHING.format(package=package, started=str(started)), encoding="utf-8")
    entry = next(entry for entry in work_entries.ENTRIES if entry.name == name)
    entry.measure(tmp_path / "tree", tmp_path / "work", 10)
    pids = [int(line) for line in started.read_text(encoding="utf-8").split()]
    assert pids
    # Windowsは、終わらせたプロセスのPIDを少しの間残す。 pyfltr: allow-comment(外部制約)
    while not all(map(process_state.stopped, pids)):
        time.sleep(0.01)
