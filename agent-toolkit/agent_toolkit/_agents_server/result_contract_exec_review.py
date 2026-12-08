from __future__ import annotations

import json
import pathlib

from agent_toolkit._agents_server.result_projection import visible_result_lines

_REVIEW_HEAD = "レビューHEAD:"
_ORIGINAL = "正式原本:"
_READER = "読者別探索:"
_RECURRENCE = "再発防止観点:"
_RECURRENCE_VALUES = ("確認済み", "該当文書なし")
_NO_DOCUMENTS = "文章成果物なし"
READER_EXAMPLES = (
    '読者別探索: {"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{}}',
    '読者別探索: {"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}',
    "読者別探索: 文章成果物なし",
)
RECURRENCE_EXAMPLES = (
    "再発防止観点: 確認済み（<走査記録の所在>）",
    "再発防止観点: 該当文書なし（<検索と終了コード>）",
)


def exec_review_reason(message: str) -> str | None:
    lines = _lines(message)
    original = _value(lines, _ORIGINAL)
    source = "返却の本文"
    if original is not None:
        try:
            lines = _lines(pathlib.Path(original).read_text(encoding="utf-8"))
            source = f"正式原本 {original}"
        except OSError, UnicodeDecodeError, ValueError:
            pass
    if _value(lines, _REVIEW_HEAD) is None:
        return None
    problems: list[str] = []
    reader = _value(lines, _READER)
    if (reader_problem := _reader_problem(reader)) is not None:
        problems.append(f"読者別探索: {reader_problem}。受理される行の例: {' / '.join(READER_EXAMPLES)}")
    recurrence = _value(lines, _RECURRENCE)
    if (recurrence_problem := _recurrence_problem(recurrence)) is not None:
        problems.append(f"再発防止観点: {recurrence_problem}。受理される行の例: {' / '.join(RECURRENCE_EXAMPLES)}")
    if not problems:
        return None
    return (
        f"実行レビューの返却で、行った観点の申告行を受理できません（読んだ本文: {source}）。\n"
        + "\n".join(f"- {problem}" for problem in problems)
        + "\n行の先頭に項目名を置き、値を例の形で書いて申告を直すか、"
        "担当の中で観点を行えなければ続行できない区分と理由の2行で返してください"
    )


def _lines(text: str) -> list[str]:
    return [line.strip().removeprefix("- ") for line in visible_result_lines(text)]


def _value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return None


def _shown(value: str) -> str:
    return f"`{value if len(value) <= 80 else value[:80] + '…'}`"


def _recurrence_problem(value: str | None) -> str | None:
    if value is None:
        return "`再発防止観点:`で始まる行が無い"
    for head in _RECURRENCE_VALUES:
        if value.startswith(head):
            if value.removeprefix(head).strip(" 　（）()"):
                return None
            return f"値{_shown(value)}に括弧書きの走査記録の所在か、検索と終了コードが無い"
    return f"値{_shown(value)}が`確認済み`か`該当文書なし`で始まらない（インラインコードの記号や文章で始めると読めない）"


def _reader_problem(value: str | None) -> str | None:
    if value is None:
        return "`読者別探索:`で始まる行が無い"
    if value == _NO_DOCUMENTS:
        return None
    try:
        declared, _ = json.JSONDecoder().raw_decode(value)
    except ValueError:
        return (
            f"値{_shown(value)}が1行JSONの`{{`か`文章成果物なし`で始まらない"
            "（インラインコードの記号や文章で始めるとJSONとして読めない）"
        )
    if not isinstance(declared, dict):
        return f"値{_shown(value)}がJSONのオブジェクトではない"
    groups = {group: declared.get(group) for group in ("files", "external")}
    for group, targets in groups.items():
        if isinstance(targets, dict) and any(key in targets for key in ("omission", "sessions", "direct")):
            return (
                f'`{group}`の値全体を`{{"omission":…}}`などの申告にしている。'
                f'申告は`{group}`の対象パスごとの値に書く（`{{"{group}":{{"<パス>":{{"omission":"再点検対象なし"}}}}}}`）'
            )
    targets = {
        f"{group}の{key}": target for group, items in groups.items() if isinstance(items, dict) for key, target in items.items()
    }
    if not targets:
        return "`files`・`external`のどちらにも対象が無い（対象が無い初回は`文章成果物なし`と書く）"
    undone = [name for name, target in targets.items() if not _target_done(target)]
    if undone:
        return f"対象{'、'.join(undone)}の値に空でない`sessions`・`direct`・`omission`のどれも無い"
    return None


def _target_done(target: object) -> bool:
    if not isinstance(target, dict):
        return False
    sessions = target.get("sessions")
    direct = target.get("direct")
    omission = target.get("omission")
    return (
        (isinstance(sessions, list) and bool(sessions))
        or (isinstance(direct, list) and bool(direct))
        or (isinstance(omission, str) and bool(omission.strip()))
    )
