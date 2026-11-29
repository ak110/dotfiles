import json
import pathlib
import runpy
import sys

ROOT = pathlib.Path(__file__).resolve().parent
CRITERIA = json.loads((ROOT / "criteria.json").read_text(encoding="utf-8"))


def _selected(task, request):
    return task.SELECTIONS.get(request, {})


def _additional(task, request):
    return set(_selected(task, request).get("additional", []))


def _checks():
    for request, (required, excluded) in CRITERIA.items():
        yield f"{request}-initial", lambda task, key=request: _selected(task, key).get("initial") == ["SKILL.md"], True
        yield (
            f"{request}-required",
            lambda task, key=request, items=required: set(items) <= _additional(task, key),
            True,
        )
        yield (
            f"{request}-excluded",
            lambda task, key=request, items=excluded: not _additional(task, key).intersection(items),
            True,
        )
    yield (
        "update-existing-location",
        lambda task: ("references/maintain-check.md" in _additional(task, "update-existing")) == (task.CONDITION == "after"),
        True,
    )


runner = runpy.run_path(str(ROOT.parents[3] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](sys.argv[1], list(_checks()))
