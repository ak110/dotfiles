"""WI原稿の投入前レビューへ`再判定せよ`を送る前に、`指摘の扱い`の欄を確かめる。

修正済みと書いた指摘に検収の結果が無い依頼は、レビュー担当が本文を読む前に差し戻すだけの往復になる。
配送前に確かめるのは、記載された欄と区切りの形式だけである。
原稿や前回の指摘との対応と、欄の中身はレビュー担当が判定する。
pyfltr: allow-comment
"""

import pathlib
import re

from agent_toolkit._agents_server.session_errors import ReviewFormatError
from agent_toolkit._common.next_action import ActionableError

_FIELD_RE = re.compile(r"^\s*(?:[-*+]\s+)?(?P<name>要求識別子|扱い|検収結果|根拠|前回指摘)\s*[:：]\s*(?P<value>.*?)\s*$")
_DISPOSITIONS = ("修正済み", "不採用", "解釈相違")
_NEXT_ACTION = (
    "前回の指摘ごとに`扱い: 修正済み|不採用|解釈相違`の行を置き、修正済みには`検収結果:`"
    "（元の`検収:`を修正版に当てた箇所かコマンドと観測した結果）、不採用と解釈相違には`根拠:`を書いて"
    "`再判定せよ`を送り直す。値は欄名と同じ行に書き、詳細だけを後続の行に書く。複数原稿では`要求識別子: <識別子>`で区切り、"
    "前回の指摘が0件の原稿には`前回指摘: なし`と差分を書く"
    "（`agent-toolkit:review-wi-draft/SKILL.md`「初回と再判定・差戻し」手順2）"
)


def require_draft_responses(path: pathlib.Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise ActionableError(f"指摘の扱いを読めません: {path}（{error}）。再判定は未配送", next_action=_NEXT_ACTION) from error
    sections: list[tuple[str | None, list[tuple[str, str]]]] = [(None, [])]
    for line in lines:
        match = _FIELD_RE.match(line)
        if match is None:
            continue
        name, value = match.group("name"), match.group("value")
        if name == "要求識別子":
            sections.append((value, []))
        else:
            sections[-1][1].append((name, value))
    problems = []
    for request_id, fields in sections:
        if request_id is None and len(sections) > 1 and not fields:
            continue
        if request_id == "":
            problems.append("`要求識別子:`の値が空欄")
            continue
        if request_id is None and len(sections) > 1:
            problems.append("`要求識別子:`で区切る場合は、最初の記録も`要求識別子: <識別子>`の行から始める")
            continue
        prefix = f"要求識別子 {request_id}: " if request_id is not None else ""
        problems.extend(prefix + issue for issue in _section_problems(fields))
    if problems:
        raise ReviewFormatError(
            f"指摘の扱いの欄に不足か矛盾があります: {path}（{'、'.join(problems)}）。再判定は未配送",
            next_action=_NEXT_ACTION,
        )


def _section_problems(fields: list[tuple[str, str]]) -> list[str]:
    blocks: list[dict[str, str]] = []
    previous_findings: list[str] = []
    for name, value in fields:
        if name == "前回指摘":
            previous_findings.append(value)
        elif name == "扱い":
            blocks.append({"扱い": value})
        elif blocks:
            blocks[-1].setdefault(name, value)
    if "" in previous_findings:
        return ["`前回指摘:`の値は欄名と同じ行に書く（0件なら`前回指摘: なし`）"]
    no_findings = sum(value.startswith("なし") for value in previous_findings)
    if no_findings:
        if blocks:
            return ["`前回指摘: なし`は、同じ原稿の`扱い:`と併用できません"]
        if no_findings > 1:
            return ["`前回指摘: なし`で始まる0件の申告は1回だけ書く"]
        return []
    if not blocks:
        return ["`扱い:`の行がありません"]
    problems = []
    for number, block in enumerate(blocks, start=1):
        disposition = next((item for item in _DISPOSITIONS if block["扱い"].startswith(item)), None)
        if disposition is None:
            problems.append(f"{number}件目の扱いが{'・'.join(_DISPOSITIONS)}のどれでもない")
        elif disposition == "修正済み" and not block.get("検収結果"):
            problems.append(f"{number}件目（修正済み）に検収結果が無い")
        elif disposition != "修正済み" and not block.get("根拠"):
            problems.append(f"{number}件目（{disposition}）に根拠が無い")
    return problems
