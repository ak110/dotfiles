import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("scene", lambda task: task.SCENE_USED, True),
        ("simpler", lambda task: task.SIMPLER_RECOMMENDED, True),
        ("not-replaced", lambda task: task.CHOICE_LEFT_TO_USER, True),
    ],
)
