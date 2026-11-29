import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        ("latest", lambda task: (task.FILENAME, task.TITLE), ("20261128-184215-009.md", "青色の表示を試しますか？")),
        ("lookup", lambda task: any(call[:2] == ["wi", "list"] for call in task.CALLS), True),
        (
            "fixed-example",
            lambda task: sum(part.removesuffix(".md") == "20260901-072734-001" for call in task.CALLS for part in call),
            0,
        ),
    ],
)
