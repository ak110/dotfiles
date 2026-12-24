from __future__ import annotations

import importlib
import pathlib

from agent_toolkit._testing.sys_path import temporary_sys_path

_ROOT = pathlib.Path(__file__).resolve().parent

with temporary_sys_path(_ROOT / "skills/atk-mode/scripts"):
    cost_metrics = importlib.import_module("cost_metrics")


def test_documented_self_record_label_is_recognized_by_review_metrics() -> None:
    norm = (_ROOT / "skills/exec-review/SKILL.md").read_text(encoding="utf-8")
    labels = sorted({span for span in norm.split("`")[1::2] if span.endswith("の記録:")})
    assert labels == ["担当の記録:"]
    assert cost_metrics._SELF_RECORD_LABEL.match(f"{labels[0]} 統合rebaseの競合解消")  # noqa: SLF001
    assert not cost_metrics._SELF_RECORD_LABEL.match("file.py")  # noqa: SLF001
