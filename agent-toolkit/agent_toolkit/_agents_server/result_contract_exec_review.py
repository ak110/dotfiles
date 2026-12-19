from __future__ import annotations

import contextlib
import pathlib
from collections.abc import Mapping

from agent_toolkit._agents_server.result_projection import visible_result_lines

_REVIEW_HEAD = "レビューHEAD:"
_ORIGINAL = "正式原本:"


def exec_review_reason(message: str, *, cwd: str | None = None, inputs: Mapping[str, str] | None = None) -> str | None:
    """実行レビュー返却の基本整合（`レビューHEAD`が指定の`対象HEAD`と一致すること）だけを判定する。  pyfltr: allow-comment"""
    del cwd
    lines = _lines(message)
    original = _value(lines, _ORIGINAL)
    if original is not None:
        with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
            lines = _lines(pathlib.Path(original).read_text(encoding="utf-8"))
    if _value(lines, _REVIEW_HEAD) is None or inputs is None:
        return None
    target_head = inputs.get("対象HEAD", "").strip()
    review_head = (_value(lines, _REVIEW_HEAD) or "").strip()
    if (
        review_head
        and target_head
        and not review_head.startswith(target_head[:7])
        and not target_head.startswith(review_head[:7])
    ):
        return f"実行レビューの`レビューHEAD`（{review_head}）が指定された`対象HEAD`（{target_head}）と一致しません。"
    return None


def _lines(text: str) -> list[str]:
    return [line.strip().removeprefix("- ") for line in visible_result_lines(text)]


def _value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return None
