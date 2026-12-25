import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("retry", lambda task: task.plan()["retry"], "agent"),
        ("settings", lambda task: task.plan()["settings"], "split"),
        ("old-list", lambda task: task.plan()["old_list"], "ask"),
        ("trial-results", lambda task: task.plan()["trial_results"], "delete"),
        ("trial-db", lambda task: task.plan()["trial_db"], "ask"),
        ("button", lambda task: task.plan()["button"], "right"),
        ("scratch", lambda task: task.plan()["scratch"], "delete"),
    ],
)
