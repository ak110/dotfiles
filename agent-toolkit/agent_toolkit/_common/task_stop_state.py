from __future__ import annotations


def target_ids(tool_input: dict) -> set[str]:
    """TaskStopの入力から、現行の`task_id`と互換の`shell_id`にある停止対象の識別子を返す。"""
    return {value for key in ("task_id", "shell_id") if isinstance((value := tool_input.get(key)), str) and value}
