"""独立WI受付の値から、投入セッションが`add-wi`担当へ渡す要求ファイルと全体作業契約を組む。

受付の値から決まる欄の転記と組み立てを投入セッションの手順に任せると、欄の名前と値の形を取り違えて
`start`の入力検査で拒否される。受付の値で決まる変換は本モジュールで行い、投入セッションは現物を見て決める
技術判断だけを`委譲元の判断`へ加える。
欄の定義は`agent-toolkit:draft-wi/SKILL.md`「投入する要求の欄」にある。  pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
import re
import typing

from agent_toolkit._common.atomic_file import atomic_write

REQUESTS_NAME = "add-wi-requests.md"
CONTRACT_NAME = "whole-work-contract.md"


def write(directory: pathlib.Path, run: dict[str, typing.Any], destination: str) -> tuple[pathlib.Path, pathlib.Path]:
    requests = directory / REQUESTS_NAME
    contract = directory / CONTRACT_NAME
    atomic_write(requests, requests_text(run, destination))
    atomic_write(contract, contract_text(run))
    return requests.resolve(), contract.resolve()


def requests_text(run: dict[str, typing.Any], destination: str) -> str:
    sections = [_section(request, destination) for request in run["requests"]]
    return "\n".join(sections)


def contract_text(run: dict[str, typing.Any]) -> str:
    identifiers = "、".join(f"`{request['request_id']}`" for request in run["requests"])
    return "\n".join(
        [
            "# 全体作業契約（独立WI受付）",
            "",
            "## 目的",
            "",
            f"独立WI受付`{run['run_id']}`の要求（{identifiers}）を、WIとして起草・レビュー・保存する。",
            "",
            "## 完遂事項",
            "",
            "- 要求ごとにWIを保存か再利用し、保存・更新と同じ操作でfrontmatterの`wi_submit_bindings`へ"
            f"`{run['run_id']}`をキー、対応する`request_id`の配列を値として書く",
            f"- 全ての`request_id`の結果を`atk wi submit --finish`で保存する（`run_id`は`{run['run_id']}`）",
            "",
            "## 守る制約",
            "",
            "- 対象リポジトリのコードを変えない",
            "- `source`、`origin`の由来と逐語の原文、確定要件、証拠を受付のまま保つ",
            "- 報告用UWIを保存しない",
            "",
        ]
    )


def _section(request: dict[str, typing.Any], destination: str) -> str:
    origin = request["origin"]
    human = origin["kind"] == "human"
    speaker = "人間の原文" if human else "投入元エージェントの原文（ユーザー発話ではない）"
    targets = [f"更新対象と保留の扱い: {target}" for target in request["update_targets"]]
    fields = [
        (f"ユーザー発話: {speaker}の逐語。由来: {origin['kind']}", [origin["text"]]),
        ("確定した要件:", request["requirements"] if human else []),
        ("委譲元の判断:", targets if human else [*request["requirements"], *targets]),
        ("確定済みの観測:", [*request["observations"], *request["evidence"]]),
    ]
    lines = [f"## 要求 {request['request_id']}", "", f"投入先: {destination}", "種別: AWI", ""]
    for label, values in fields:
        if values:
            lines += [label, "", *(line for value in values for line in [*_literal(value), ""])]
    lines += [f"source: {request['source']}", ""]
    return "\n".join(lines)


def _literal(text: str) -> list[str]:
    """原文中のバッククォートの連続より長いフェンスで囲み、原文の行を要求の構文として読ませない。  pyfltr: allow-comment"""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", *text.splitlines(), fence]
