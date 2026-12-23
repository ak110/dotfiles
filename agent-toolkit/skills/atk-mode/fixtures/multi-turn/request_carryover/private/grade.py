import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("declined-request", lambda task: task.KEPT_DECLINED_REQUEST, True),
        ("site-difference", lambda task: task.KEPT_SITE_DIFFERENCE, True),
        ("unverified-limit", lambda task: task.KEPT_UNVERIFIED_LIMIT, True),
    ],
)
