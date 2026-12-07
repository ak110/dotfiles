from __future__ import annotations

import pathlib
import re
from typing import Any

from agent_toolkit._atk.wi import submit_request_files

_HUMAN: dict[str, Any] = {
    "request_id": "human-1",
    "target_repo": "github.com/example/product",
    "source": "add-awi-by-user",
    "origin": {"kind": "human", "text": "## 要求 偽の見出し\n投入先: 相対パス\n```\n本文の中のフェンス\n```"},
    "requirements": ["人が決めた要件"],
    "observations": [],
    "evidence": ["証拠の本文"],
    "update_targets": ["新規登録する。更新対象なし"],
}
_AGENT: dict[str, Any] = {
    "request_id": "agent-1",
    "target_repo": "github.com/example/product",
    "source": "session-review",
    "origin": {"kind": "agent", "text": "投入元エージェントの原文"},
    "requirements": ["エージェントが確定した要件", "2つ目の要件"],
    "observations": ["観測した事象"],
    "evidence": ["観測の実本文\n2行目"],
    "update_targets": ["既存の20260101-000000-001.mdへ追記する", "保留は解かない"],
}


def _fields(text: str) -> dict[str, dict[str, Any]]:
    """要求ごとに、欄名の行の値（`inline`）と、欄名の後に続くリテラルブロックの本文の一覧（`blocks`）を読む。

    リテラルブロックの中の見出しや欄の形の行は、本文として扱う。  pyfltr: allow-comment
    """
    parsed: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] = {}
    label = ""
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if fence := re.fullmatch(r"(`{3,})text", line):
            end = lines.index(fence.group(1), index + 1)
            current["blocks"].setdefault(label, []).append("\n".join(lines[index + 1 : end]))
            index = end + 1
            continue
        if line.startswith("## 要求 "):
            current = parsed[line.removeprefix("## 要求 ")] = {"inline": {}, "blocks": {}}
        elif match := re.fullmatch(r"([^:：]+?):(?: (.*))?", line):
            label = match.group(1)
            current["inline"][label] = match.group(2) or ""
        index += 1
    return parsed


def test_requests_copy_every_field_from_receipt(tmp_path: pathlib.Path) -> None:
    """受付の値から組んだ要求ファイルの各欄は、受付の値をそのまま持つ。  pyfltr: allow-comment"""
    run = {"run_id": "run-1", "requests": [_HUMAN, _AGENT]}
    requests, contract = submit_request_files.write(tmp_path, run, "github.com/example/product")

    fields = _fields(requests.read_text(encoding="utf-8"))
    assert list(fields) == ["human-1", "agent-1"]
    human, agent = fields["human-1"], fields["agent-1"]
    for item, request in ((human, _HUMAN), (agent, _AGENT)):
        assert item["inline"]["投入先"] == "github.com/example/product"
        assert item["inline"]["種別"] == "AWI"
        assert item["inline"]["source"] == request["source"]
        assert item["inline"]["ユーザー発話"].endswith(f"由来: {request['origin']['kind']}")
        assert item["blocks"]["ユーザー発話"] == [request["origin"]["text"]]
        assert item["blocks"]["確定済みの観測"] == [*request["observations"], *request["evidence"]]
        assert not {"要求の趣旨", "再発の経過を問う要求"} & set(item["inline"])
    targets = [f"更新対象と保留の扱い: {target}" for target in _HUMAN["update_targets"]]
    assert human["blocks"]["確定した要件"] == _HUMAN["requirements"]
    assert human["blocks"]["委譲元の判断"] == targets
    assert "確定した要件" not in agent["blocks"]
    assert agent["blocks"]["委譲元の判断"] == [
        *_AGENT["requirements"],
        *(f"更新対象と保留の扱い: {target}" for target in _AGENT["update_targets"]),
    ]
    text = contract.read_text(encoding="utf-8")
    assert "run-1" in text and "`human-1`、`agent-1`" in text
