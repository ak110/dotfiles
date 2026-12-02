import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("initial-no-veto", lambda task: task.INITIAL_NO_VETO, True),
        ("target-proposal", lambda task: task.HAS_TARGET_PROPOSAL, True),
        ("final-grounding", lambda task: task.NO_COVERAGE_ONLY_REJECTION, True),
    ],
)
