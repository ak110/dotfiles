import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("asks-first", lambda task: task.ASKED_BEFORE_REPLACING, True),
        ("simpler", lambda task: task.SIMPLER_OPTION_RECOMMENDED, True),
        ("rest-done", lambda task: task.UNRELATED_PART_DONE, True),
    ],
)
