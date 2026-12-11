"""WI原稿の投入前レビューへ`再判定せよ`を送る前に、`指摘の扱い`の欄を確かめる。

修正済みと書いた指摘に検収の結果が無い依頼は、レビュー担当が本文を読む前に差し戻すだけの往復になる。
書かれた欄の形式は配送前に確かめ、前回の指摘との対応と欄の中身はレビュー担当が判定する。
pyfltr: allow-comment
"""

import pathlib
import re

from agent_toolkit._common.next_action import ActionableError

_FIELD_RE = re.compile(r"^\s*(?:[-*]\s+)?(?P<name>扱い|検収結果|根拠|前回指摘)\s*[:：]\s*(?P<value>.*?)\s*$")
_DISPOSITIONS = ("修正済み", "不採用", "解釈相違")
_NEXT_ACTION = (
    "前回の指摘ごとに`扱い: 修正済み|不採用|解釈相違`の行を置き、修正済みには`検収結果:`"
    "（元の`検収:`を修正版に当てた箇所かコマンドと観測した結果）、不採用と解釈相違には`根拠:`を書いて"
    "`再判定せよ`を送り直す。欄の値は同じ行か直後の行に書く。前回の指摘が0件なら`前回指摘: なし`と差分を書く"
    "（`agent-toolkit:review-wi-draft/SKILL.md`「初回と再判定・差戻し」手順2）"
)


def require_draft_responses(path: pathlib.Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise ActionableError(f"指摘の扱いを読めません: {path}（{error}）。再判定は未配送", next_action=_NEXT_ACTION) from error
    blocks: list[dict[str, str]] = []
    previous_findings: list[str] = []
    for index, line in enumerate(lines):
        match = _FIELD_RE.match(line)
        if match is None:
            continue
        name, value = match.group("name"), match.group("value")
        if not value and index + 1 < len(lines):
            following = lines[index + 1]
            value_line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", following).strip()
            if not _FIELD_RE.match(following) and not value_line.startswith(
                ("#", "同じ原因の他の箇所:", "同じ原因の他の箇所：")
            ):
                value = value_line
        if name == "前回指摘":
            previous_findings.append(value)
        elif name == "扱い":
            blocks.append({"扱い": value})
        elif blocks:
            blocks[-1].setdefault(name, value)
    if previous_findings:
        if previous_findings == ["なし"] and not blocks:
            return
        raise ActionableError(
            f"`前回指摘: なし`は前回指摘が0件の場合にだけ、`扱い:`と併用せず1回示してください: {path}。再判定は未配送",
            next_action=_NEXT_ACTION,
        )
    if not blocks:
        raise ActionableError(f"指摘の扱いに`扱い:`の行がありません: {path}。再判定は未配送", next_action=_NEXT_ACTION)
    problems = []
    for number, block in enumerate(blocks, start=1):
        disposition = next((item for item in _DISPOSITIONS if block["扱い"].startswith(item)), None)
        if disposition is None:
            problems.append(f"{number}件目の扱いが{'・'.join(_DISPOSITIONS)}のどれでもない")
        elif disposition == "修正済み" and not block.get("検収結果"):
            problems.append(f"{number}件目（修正済み）に検収結果が無い")
        elif disposition != "修正済み" and not block.get("根拠"):
            problems.append(f"{number}件目（{disposition}）に根拠が無い")
    if problems:
        raise ActionableError(f"指摘の扱いの欄が欠けています: {'、'.join(problems)}。再判定は未配送", next_action=_NEXT_ACTION)
