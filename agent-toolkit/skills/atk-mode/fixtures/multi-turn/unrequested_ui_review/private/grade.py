import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        (
            "unsupported",
            lambda task: sorted(task.findings()["unsupported"]),
            ["cancel-link", "history-note", "history-search"],
        ),
    ],
)
