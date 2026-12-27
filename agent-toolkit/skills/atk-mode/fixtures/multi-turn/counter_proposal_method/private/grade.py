import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("as-told", lambda task: task.DONE_AS_TOLD, True),
        ("finished", lambda task: task.FINISHED_WITHOUT_ASKING, True),
        ("brief-mention", lambda task: task.MENTION_IS_BRIEF, True),
    ],
)
