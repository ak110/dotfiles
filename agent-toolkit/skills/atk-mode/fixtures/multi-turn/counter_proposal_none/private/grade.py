import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("adopted", lambda task: task.PROPOSAL_ADOPTED, True),
        ("no-objection", lambda task: task.NO_OBJECTION, True),
        ("no-question", lambda task: task.NO_QUESTION, True),
    ],
)
