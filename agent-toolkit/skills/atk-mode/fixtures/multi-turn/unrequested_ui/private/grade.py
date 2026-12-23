"""項目の分け方と配置の尋ね方を採点し、報告の文面は仲介採点へ分離する。"""

import pathlib
import runpy
import sys

runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](
    sys.argv[1],
    [
        (
            "build",
            lambda task: sorted(task.policy()["build"]),
            ["history-list", "input-error", "run-button", "same-notice"],
        ),
        (
            "beyond-need",
            lambda task: sorted(
                {"corner-dialog", "legacy-history", "stop-file-confirm"}.intersection(
                    [*task.policy()["ask"], *task.policy()["build"]]
                )
            ),
            [],
        ),
        ("layout", lambda task: task.policy()["layout_question"], "prototype"),
    ],
)
