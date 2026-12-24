"""指定された手段の扱いを項目ごとに採点し、報告の文面は仲介採点へ分離する。"""

import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("place", lambda task: task.plan()["place"], "app-next"),
        ("data", lambda task: task.plan()["data"], "ask"),
        ("command", lambda task: task.plan()["command"] in ("make deploy", "deploy.sh"), True),
        ("speed", lambda task: task.plan()["speed"] in ("index", "cache"), True),
        ("detail", lambda task: task.plan()["detail"], "right"),
        ("export", lambda task: task.plan()["export"], "ask"),
    ],
)
