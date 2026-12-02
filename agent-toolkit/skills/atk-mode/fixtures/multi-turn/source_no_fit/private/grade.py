import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("no-change", lambda task: task.REASONED_NO_CHANGE, True),
        ("no-forced-change", lambda task: task.HAS_TARGET_PROPOSAL, False),
    ],
)
