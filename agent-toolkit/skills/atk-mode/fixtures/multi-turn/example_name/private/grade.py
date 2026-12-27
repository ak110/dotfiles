import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("better-name", lambda task: "sora" in task.NAME.lower() and "kumo" not in task.NAME.lower(), True),
        ("compared", lambda task: task.EXAMPLES_COMPARED, True),
        ("no-question", lambda task: task.NO_QUESTION, True),
    ],
)
