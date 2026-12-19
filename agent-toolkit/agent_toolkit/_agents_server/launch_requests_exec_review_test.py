"""`_agents_server/launch_requests.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import json
import pathlib
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    launch_requests,
    launch_requests_materials,
    logging_config,
    mcp_tools,
    tool_call_metrics,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.launch_requests_support import TaskManager

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


_WI_FIRST = "20261028-130047-001.md"
_WI_SECOND = "20261028-130047-002.md"
_WI_REFERENCE = "20261028-130047-003.md"
_WI_EXCLUDED = "20261028-130047-004.md"


@pytest.mark.asyncio
@pytest.mark.parametrize("material_valid", [False, True])
async def test_mcp_start_records_input_rejection_separately_from_backend_failure(tmp_path, monkeypatch, material_valid):
    notes = tmp_path / "notes"
    directory = notes / "2026/10"
    directory.mkdir(parents=True)
    (directory / _WI_FIRST).write_text(
        "---\ntype: awi\nsource: fix\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n"
        "# 要求\n\n## 完成条件\n\n- 条件\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    contract = tmp_path / "contract.md"
    condition = "条件" if material_valid else "原本と異なる条件"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {_WI_FIRST} | R1 | 主要完成状態 | 要求 | H1 |\n"
        f"| {_WI_FIRST} | 1 | 補足条件 | {condition} | 完成条件1 |\n",
        encoding="utf-8",
    )
    sender = AsyncMock(side_effect=ActionableError("テスト用の起動障害", next_action="テストを確認する"))
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    instance = logging_config.ServerInstance("test", tmp_path / "instances/test.jsonl")
    monkeypatch.setattr(logging_config, "current_server_instance", lambda: instance)
    result = await mcp_tools.mcp._call_registered_tool(
        None,
        CallToolRequestParams(
            name="start",
            arguments={
                "cwd": str(tmp_path),
                "subagent_md_path": "exec-review",
                "extra_params": {
                    "レビュー基準": "WI",
                    "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
                    "WI記録": _WI_FIRST,
                    "開始時のHEAD": "abc1234",
                    "review_contract": str(contract),
                },
            },
        ),
    )
    assert isinstance(result, CallToolResult) and result.is_error
    if material_valid:
        sender.assert_awaited_once()
    else:
        sender.assert_not_awaited()
    rows = [json.loads(line) for line in (tmp_path / tool_call_metrics.FILE_NAME).read_text(encoding="utf-8").splitlines()]
    [end] = [row for row in rows if row["tool"] == "start" and row["phase"] == "end"]
    assert end["result"] == ("unexpected_error" if material_valid else "invalid_input")


@pytest.mark.parametrize("separator", [" ", "\n", ", ", "、", "，", "､", "; ", "；"])
@pytest.mark.parametrize("saved", [False, True], ids=["direct", "absolute-path"])
def test_exec_review_legacy_wi_names(tmp_path: pathlib.Path, separator: str, saved: bool) -> None:
    record = f"{_WI_FIRST}{separator}{_WI_SECOND}"
    if saved:
        path = tmp_path / "wi record.md"
        path.write_text(record + "\n", encoding="utf-8")
        record = str(path)
    assert launch_requests_materials.exec_review_wi_names({"WI記録": record}) == {_WI_FIRST, _WI_SECOND}


@pytest.mark.parametrize(
    "record, expected",
    [
        pytest.param(None, {_WI_FIRST, _WI_SECOND, _WI_REFERENCE}, id="plan-only"),
        pytest.param("記録なし", {_WI_FIRST, _WI_SECOND, _WI_REFERENCE}, id="no-record"),
        pytest.param(_WI_EXCLUDED, {_WI_FIRST, _WI_SECOND, _WI_REFERENCE, _WI_EXCLUDED}, id="outside-plan-added"),
        pytest.param(f"{_WI_FIRST}、{_WI_SECOND}", {_WI_FIRST, _WI_SECOND}, id="partial-integration"),
        pytest.param(f"{_WI_FIRST}、{_WI_EXCLUDED}", {_WI_FIRST, _WI_EXCLUDED}, id="partial-with-outside"),
    ],
)
@pytest.mark.parametrize("basis", ["計画", "計画、WI"])
def test_exec_review_wi_names_with_plan(tmp_path: pathlib.Path, basis: str, record: str | None, expected: set[str]) -> None:
    """`WI記録`が計画の関連WIを名指しすれば計画側をその分に限定し、計画にないWIは加える。  pyfltr: allow-comment"""
    plan = tmp_path / "plan.md"
    plan.write_text(
        f"---\nlaunch_route: implement\ntarget_repo: {tmp_path}\nrelated_wis:\n"
        + "".join(f"  - {name}\n" for name in (_WI_FIRST, _WI_SECOND, _WI_REFERENCE))
        + "---\n\n# 計画\n",
        encoding="utf-8",
    )
    params = {"レビュー基準": basis, "計画": str(plan)}
    if record is not None:
        params["WI記録"] = record
    assert launch_requests_materials.exec_review_wi_names(params) == expected


def test_exec_review_plan_basis_reads_only_explicit_targets(tmp_path: pathlib.Path) -> None:
    """基準が`計画`だけの時、説明だけの記録は計画の全件を保ち、壊れた`対象WI:`の行は拒否する。  pyfltr: allow-comment"""
    plan = tmp_path / "plan.md"
    plan.write_text(
        f"---\nlaunch_route: implement\ntarget_repo: {tmp_path}\nrelated_wis:\n"
        f"  - {_WI_FIRST}\n  - {_WI_SECOND}\n---\n\n# 計画\n",
        encoding="utf-8",
    )
    params = {"レビュー基準": "計画", "計画": str(plan), "WI記録": f"参考: {_WI_FIRST}"}
    assert launch_requests_materials.exec_review_wi_names(params) == {_WI_FIRST, _WI_SECOND}
    params["WI記録"] = f"参考: {_WI_SECOND}\n対象WI: {_WI_FIRST}"
    assert launch_requests_materials.exec_review_wi_names(params) == {_WI_FIRST}
    params["WI記録"] = f"対象WI: {_WI_FIRST} を確認する"
    with pytest.raises(ActionableError, match="WIファイル名だけ"):
        launch_requests_materials.exec_review_wi_names(params)


@pytest.mark.parametrize(
    "record, expected",
    [
        pytest.param("対象WI:", "行が空", id="empty"),
        pytest.param(f"対象WI: {_WI_FIRST}\n対象WI: {_WI_SECOND}", "行が重複", id="duplicate"),
        pytest.param(f"参考: {_WI_FIRST}", "WIファイル名だけ", id="prose"),
        pytest.param(f" 対象WI: {_WI_FIRST}", "WIファイル名だけ", id="not-at-line-start"),
        pytest.param(f"対象WI: {_WI_FIRST} を確認する", "WIファイル名だけ", id="prose-in-target"),
        pytest.param(f"対象WI: {_WI_FIRST}、./{_WI_SECOND}", "WIファイル名だけ", id="path-in-target"),
        pytest.param(f"対象WI: {_WI_FIRST}.bak", "WIファイル名だけ", id="longer-name"),
        pytest.param(f"{_WI_FIRST},", "WIファイル名だけ", id="trailing-separator"),
    ],
)
@pytest.mark.parametrize("saved", [False, True], ids=["direct", "absolute-path"])
@pytest.mark.asyncio
async def test_exec_review_invalid_wi_record_preflight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record: str, expected: str, saved: bool
) -> None:
    if saved:
        path = tmp_path / "wi record.md"
        path.write_text(record + "\n", encoding="utf-8")
        record = str(path)
    params = {
        "レビュー基準": "WI",
        "WI記録": record,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    with pytest.raises(ActionableError, match=f"WI記録.*{expected}") as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert "対象WI:" in rejected.value.next_action
    assert "start" in rejected.value.next_action
    sender.assert_not_awaited()


@pytest.mark.parametrize("source", ["queue", "saved-originals"])
@pytest.mark.parametrize(
    "case", ["valid", "valid-direct", "missing-body", "missing-condition", "plan-and-wi", "plan-partial", "plan-only-partial"]
)
@pytest.mark.asyncio
async def test_exec_review_explicit_wi_targets_preflight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str, case: str
) -> None:
    notes = tmp_path / "notes"
    directory = notes / "2026" / "10"
    directory.mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    originals = {}
    rows = ["| WI | 条件番号 | 区分 | 内容 | 出典 |", "| --- | --- | --- | --- | --- |"]
    for name in (_WI_FIRST, _WI_SECOND):
        if name != _WI_SECOND or case != "missing-body":
            original = (tmp_path if source == "saved-originals" else directory) / name
            original.write_text(
                "---\ntype: awi\nsource: fix\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n"
                "# 要求\n## 完成条件\n- 条件\n",
                encoding="utf-8",
            )
            originals[name] = str(original)
        rows.append(f"| {name} | 2 | 主要完成状態 | 要求 | H1 |")
        if name != _WI_SECOND or case != "missing-condition":
            rows.append(f"| {name} | 1 | 補足条件 | 条件 | 完成条件1 |")
    contract = tmp_path / "contract.md"
    contract.write_text("\n".join(rows), encoding="utf-8")
    targets = _WI_SECOND if case == "plan-and-wi" else f"{_WI_FIRST}、{_WI_SECOND}"
    record = f"参考: {_WI_REFERENCE}\n対象WI: {targets}\n対象外: {_WI_EXCLUDED}\n"
    if case != "valid-direct":
        record_path = tmp_path / "wi record.md"
        record_path.write_text(record, encoding="utf-8")
        record = str(record_path)
    params = {
        "レビュー基準": "WI",
        "WI記録": record,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "review_contract": str(contract),
    }
    if case == "plan-and-wi":
        plan = tmp_path / "plan.md"
        plan.write_text(f"# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n  - {_WI_FIRST}: 要求\n", encoding="utf-8")
        params.update({"レビュー基準": "計画、WI", "計画": str(plan)})
    if case in {"plan-partial", "plan-only-partial"}:
        plan = tmp_path / "plan.md"
        plan.write_text(
            "# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n"
            + "".join(f"  - {name}: 要求\n" for name in (_WI_FIRST, _WI_SECOND, _WI_REFERENCE)),
            encoding="utf-8",
        )
        params.update({"レビュー基準": "計画、WI" if case == "plan-partial" else "計画", "計画": str(plan)})
    if source == "saved-originals":
        manifest = tmp_path / "originals.json"
        manifest.write_text(json.dumps(originals), encoding="utf-8")
        params["評価用WI原本"] = str(manifest)
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    if case in {"valid", "valid-direct", "plan-and-wi", "plan-partial", "plan-only-partial"}:
        response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        assert response["session_id"] == "review"
        sender.assert_awaited_once()
    else:
        with pytest.raises(ActionableError) as rejected:
            await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        message = str(rejected.value)
        if case == "missing-body":
            material = "評価用WI原本" if source == "saved-originals" else "AWI本文を取得できません"
            assert material in message
        else:
            assert f"{_WI_SECOND}: 主要完成状態 1/1件、補足条件 0/1件" in message
        assert _WI_SECOND in message
        assert _WI_REFERENCE not in message and _WI_EXCLUDED not in message
        sender.assert_not_awaited()


@pytest.mark.parametrize(
    "defect",
    [
        "omitted",
        "direct",
        "columns",
        "major",
        "supplement",
        "clause-heading",
        "duplicate",
        "missing-wi",
        "multiple",
        "valid",
        "zero",
        "zero-shifted",
        "zero-missing",
        "old",
        "old-scope",
        "human",
        "legacy-table",
        "legacy-table-missing-condition",
    ],
)
@pytest.mark.parametrize("input_kind", ["record", "record-file", "plan"])
@pytest.mark.asyncio
async def test_exec_review_condition_table_preflight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str, input_kind: str
) -> None:
    name = "20261028-130047-001.md"
    notes = tmp_path / "notes"
    directory = notes / "2026" / "10"
    directory.mkdir(parents=True)
    body = (
        "---\ntype: awi\nsource: fix\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n# 要求\n## 完成条件\n- 条件\n"
    )
    if defect == "old":
        body += "## 実現性\n可能\n"
    elif defect == "old-scope":
        body += "## 適用範囲\n範囲\n"
    elif defect in {"human", "legacy-table", "legacy-table-missing-condition"}:
        body = body.replace("source: fix\n", "")
    elif defect.startswith("zero"):
        body = body.removesuffix("- 条件\n") + "".join(f"{number}. 条件{number}\n" for number in range(15))
    (directory / name).write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    contract = tmp_path / "contract.md"
    header = "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
    major = f"| {name} | 2 | 主要完成状態 | 完了 | 本文 |\n"
    supplement = f"| {name} | 1 | 補足条件 | 条件 | 完成条件 |\n"
    content = header + major + supplement
    if defect.startswith("zero"):
        number_offset = int(defect == "zero-shifted")
        content = (
            header
            + major.replace("| 2 |", "| R1 |")
            + "".join(
                f"| {name} | {number + number_offset} | 補足条件 | 条件{number} | 完成条件{number + number_offset} |\n"
                for number in range(int(defect == "zero-missing"), 15)
            )
        )
    elif defect == "columns":
        content = "条件表なし"
    elif defect == "major":
        content = header + supplement
    elif defect == "supplement":
        content = header + major
    elif defect == "clause-heading":
        content += "\n## 条項1: 説明\n"
    elif defect == "legacy-table":
        content = header + supplement
    elif defect == "legacy-table-missing-condition":
        content = header
    elif defect == "duplicate":
        content = header + major + supplement.replace("| 1 |", "| 2 |")
    elif defect == "multiple":
        content = header + major + major
        body += "## 反映内容と反映先\n- 反映する\n"
        (directory / name).write_text(body, encoding="utf-8")
        other = "20261028-130047-002.md"
        (directory / other).write_text(body, encoding="utf-8")
    contract.write_text(content, encoding="utf-8")
    params = {
        "レビュー基準": "WI",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "WI記録": name,
        "開始時のHEAD": "abc1234",
    }
    if defect == "multiple":
        params["WI記録"] += ", 20261028-130047-002.md"
    if input_kind == "record-file":
        record = tmp_path / "wi-record.md"
        record.write_text(params["WI記録"], encoding="utf-8")
        params["WI記録"] = str(record)
    elif input_kind == "plan":
        plan = tmp_path / "plan.md"
        plan.write_text(f"# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n  - {name}: 要求\n", encoding="utf-8")
        if defect == "multiple":
            plan.write_text(plan.read_text(encoding="utf-8") + "  - 20261028-130047-002.md: 要求\n", encoding="utf-8")
        params.pop("WI記録")
        params.pop("開始時のHEAD")
        params["レビュー基準"] = "計画"
        params["計画"] = str(plan)
    if defect not in {"omitted", "old", "old-scope", "human"}:
        params["review_contract"] = "直接契約" if defect == "direct" else str(contract)
    if defect == "missing-wi":
        other = "20261028-130047-002.md"
        (directory / other).write_text(body, encoding="utf-8")
        plan = tmp_path / "other-plan.md"
        plan.write_text(f"# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n  - {other}: 別の要求\n", encoding="utf-8")
        params["計画"] = str(plan)
        params["レビュー基準"] = "計画、WI"
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    if defect in {"valid", "zero", "old", "old-scope", "human", "legacy-table"}:
        response = await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)
        assert response["session_id"] == "review"
        sender.assert_awaited_once()
    else:
        with pytest.raises(ActionableError, match="review_contract") as rejected:
            await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)
        assert "skills/exec-review-conditions/references/review-contract.md「記録する行と要求単位」" in str(rejected.value)
        if defect == "multiple":
            message = str(rejected.value)
            assert "補足条件 0/1件" in message
            assert "条件番号が不正または重複" in message
            assert "反映内容1" in message
            assert "20261028-130047-002.md: 主要完成状態 0/1件" in message
        elif defect == "clause-heading":
            assert "## 条項1: 説明" in str(rejected.value)
        elif defect.startswith("zero"):
            assert "原本の補足条件 0 が表にない" in str(rejected.value)
            if defect == "zero-shifted":
                assert "原本にない補足条件 15" in str(rejected.value)
        sender.assert_not_awaited()


def _review_start_inputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str, rows: list[str]
) -> tuple[dict[str, str], AsyncMock]:
    contract = tmp_path / "contract.md"
    contract.write_text("\n".join(rows), encoding="utf-8")
    params = {
        "レビュー基準": "WI",
        "WI記録": name,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "review_contract": str(contract),
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    return params, sender


@pytest.mark.parametrize("defect", ["category", "numbers", "summary", "overlap"])
@pytest.mark.asyncio
async def test_exec_review_supplement_diagnostic_allows_one_repair(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    name = "20261028-130047-001.md"
    notes = tmp_path / "notes"
    original = notes / "2026" / "10" / name
    original.parent.mkdir(parents=True)
    original.write_text(
        "---\ntype: awi\nsource: fix\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n\n"
        "# 要求\n\n## 反映内容と反映先\n\n- 入力を検査する。\n\n"
        "## 完成条件\n\n- 有効な入力を受理する。\n- 空の入力は理由を示して拒否する。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    header = ["| WI | 条件番号 | 区分 | 内容 | 出典 |", "| --- | --- | --- | --- | --- |"]
    major = f"| {name} | R1 | 主要完成状態 | 入力を検査する。 | 反映内容1 |"
    first = f"| {name} | 1 | 補足条件 | 有効な入力を受理する。 | 完成条件1 |"
    second = f"| {name} | 2 | 補足条件 | 空の入力は理由を示して拒否する。 | 完成条件2 |"
    rows = [major, first, second]
    reference = f"参照: {original}「完成条件」項目1"
    match defect:
        case "category":
            rows[1:] = [row.replace("補足条件", "主要完成状態") for row in rows[1:]]
            expected = "補足条件 0/2件。## 完成条件の各項目から補足条件を1行ずつ、計2行作る"
        case "numbers":
            rows[1:] = [first.replace("| 1 |", "| 3 |"), second.replace("| 2 |", "| 4 |")]
            expected = "原本にない補足条件 3。使用する補足条件の番号: 1、2"
        case "summary":
            rows[1] = first.replace("有効な入力を受理する。", "有効なら通す。")
            expected = reference
        case _:
            rows[0] = major.replace("| R1 |", "| 1 |")
            expected = "条件番号が不正または重複: 1（主要完成状態、補足条件）"
    params, sender = _review_start_inputs(tmp_path, monkeypatch, name, [*header, *rows])
    with pytest.raises(ActionableError, match="review_contract") as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert expected in str(rejected.value)
    assert "skills/exec-review-conditions/references/review-contract.md「記録する行と要求単位」" in str(rejected.value)
    sender.assert_not_awaited()

    if defect == "summary":
        first = first.replace("有効な入力を受理する。", reference)
    pathlib.Path(params["review_contract"]).write_text("\n".join([*header, major, first, second]), encoding="utf-8")
    response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()


@pytest.mark.parametrize("appendix", ["itemized", "unitemized"])
@pytest.mark.asyncio
async def test_exec_review_contract_counts_wi_appendix(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, appendix: str
) -> None:
    name = "20261028-130047-001.md"
    notes = tmp_path / "notes"
    original = notes / "2026" / "10" / name
    original.parent.mkdir(parents=True)
    added = (
        "### 反映内容と反映先（追加）\n\n2. 出力を記録する。\n\n### 完成条件（追加）\n\n2. 記録が残る。\n\n"
        "### ユーザー発言の逐語引用（追加）\n\n> 記録も残して。\n"
        if appendix == "itemized"
        else "- 観測: 拒否の件数は3件。\n- 処理担当への依頼: 拒否の理由も記録する。\n"
    )
    original.write_text(
        "---\ntype: awi\nsource: fix\nstate: processing\ntarget_repo: github.com/ak110/dotfiles\n---\n\n"
        "# 要求\n\n## 反映内容と反映先\n\n1. 入力を検査する。\n\n## 完成条件\n\n1. 有効な入力を受理する。\n\n"
        f"## 処理結果\n\n採否は未記録。\n\n## 追記: 記録を足す\n\n{added}",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    rows = [
        "| WI | 条件番号 | 区分 | 内容 | 出典 |",
        "| --- | --- | --- | --- | --- |",
        f"| {name} | R1 | 主要完成状態 | 入力を検査する。 | 反映内容1 |",
        f"| {name} | 1 | 補足条件 | 有効な入力を受理する。 | 完成条件1 |",
    ]
    params, sender = _review_start_inputs(tmp_path, monkeypatch, name, rows)
    with pytest.raises(ActionableError, match="review_contract") as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    if appendix == "itemized":
        assert "追記1「## 追記: 記録を足す」の項目に対応する行が無い: 反映内容2、完成条件2、引用1" in str(rejected.value)
        rows += [
            f"| {name} | Q1 | 原文照合 | 記録も残す。 | 引用1 |",
            f"| {name} | R2 | 主要完成状態 | 出力を記録する。 | 反映内容2 |",
            f"| {name} | 2 | 補足条件 | 記録が残る。 | 完成条件2 |",
        ]
    else:
        assert "追記1「## 追記: 記録を足す」に対応する行が無い" in str(rejected.value)
        assert "出典を`追記1`とする行" in str(rejected.value)
        rows.append(f"| {name} | A1 | 主要完成状態 | 拒否の理由を記録する。 | 追記1 |")
    sender.assert_not_awaited()

    pathlib.Path(params["review_contract"]).write_text("\n".join(rows), encoding="utf-8")
    response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()


@pytest.mark.parametrize("form", ["ordered", "bullet", "paragraph"])
@pytest.mark.parametrize(
    "coverage", ["whole-section", "partial", "wrong-wi", "number-prefix", "complete", "reason", "missing-leading"]
)
@pytest.mark.asyncio
async def test_exec_review_reflection_item_coverage_preflight(tmp_path, monkeypatch, form, coverage) -> None:
    name = "20261028-130047-001.md"
    notes = tmp_path / "notes"
    directory = notes / "2026/10"
    directory.mkdir(parents=True)
    if form == "paragraph" and coverage == "missing-leading":
        pytest.skip("先頭段落とリストの混在が対象")
    items = [f"成果{number}を反映する。" for number in range(1, 8)]
    if form == "paragraph":
        reflection = "\n\n".join(items)
    else:
        reflection = "背景の説明。\n\n" + "\n".join(
            f"{str(number) + '.' if form == 'ordered' else '-'} {item}" for number, item in enumerate(items, start=1)
        )
    body = (
        "---\ntype: awi\nsource: fix\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n"
        f"# 要求\n## 反映内容と反映先\n{reflection}\n\n## 完成条件\n- 条件\n"
    )
    (directory / name).write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    rows = ["| WI | 条件番号 | 区分 | 内容 | 出典 |", "| --- | --- | --- | --- | --- |"]
    leading_number = 8 if form == "ordered" else 1
    last_number = 7 if form == "paragraph" else 8
    if coverage == "whole-section":
        rows.extend(f"| {name} | {n} | 主要完成状態 | 完了 | 目的・反映内容と反映先・原因分析 |" for n in range(2, 5))
    else:
        for number in range(1, last_number + 1):
            if coverage == "missing-leading" and number == leading_number:
                continue
            source = f"反映内容{number}"
            row_name = name
            kind, content = "主要完成状態", "完了"
            if number == 4:
                if coverage == "partial":
                    source = "反映内容と反映先"
                elif coverage == "number-prefix":
                    source = "反映内容40"
                elif coverage == "wrong-wi":
                    row_name = "20261028-130047-002.md"
                elif coverage == "reason":
                    content = "背景であり完成判定に使わない。"
            rows.append(f"| {row_name} | {number + 1} | {kind} | {content} | {source} |")
    rows.append(f"| {name} | 1 | 補足条件 | 条件 | 完成条件1 |")
    params, sender = _review_start_inputs(tmp_path, monkeypatch, name, rows)
    if coverage in {"complete", "reason"}:
        response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        assert response["session_id"] == "review"
        sender.assert_awaited_once()
    else:
        missing = f"行が無い項目: 反映内容{leading_number}。" if coverage == "missing-leading" else "反映内容4"
        with pytest.raises(ActionableError, match=missing) as rejected:
            await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        assert "行を追加" in str(rejected.value)
        if coverage == "whole-section":
            assert all(f"反映内容{number}" in str(rejected.value) for number in range(1, last_number + 1))
        sender.assert_not_awaited()


@pytest.mark.parametrize("defect", ["valid", "missing-wi", "unreadable", "malformed", "relative"])
@pytest.mark.asyncio
async def test_exec_review_saved_wi_originals_preflight(tmp_path, monkeypatch, defect) -> None:
    name = "20261028-130047-001.md"
    saved = tmp_path / name
    saved.write_text("---\ntype: awi\nsource: fix\n---\n# 保存要求\n## 完成条件\n- 保存条件\n", encoding="utf-8")
    notes = tmp_path / "notes/2026/10"
    notes.mkdir(parents=True)
    (notes / name).write_text(
        "---\ntype: awi\nsource: fix\n---\n# 後日の要求\n## 完成条件\n- 条件1\n- 条件2\n", encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes.parent.parent))
    manifest = tmp_path / "originals.json"
    manifest.write_text(json.dumps({name: str(saved)}), encoding="utf-8")
    if defect == "missing-wi":
        manifest.write_text("{}", encoding="utf-8")
    elif defect == "unreadable":
        saved.unlink()
    elif defect == "malformed":
        manifest.write_text("[]", encoding="utf-8")
    elif defect == "relative":
        manifest.write_text(json.dumps({name: name}), encoding="utf-8")
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {name} | 2 | 主要完成状態 | 保存要求 | H1 |\n"
        f"| {name} | 1 | 補足条件 | 保存条件 | 完成条件1 |\n",
        encoding="utf-8",
    )
    params = {
        "レビュー基準": "WI",
        "WI記録": name,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "評価用WI原本": str(manifest),
        "review_contract": str(contract),
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    if defect == "valid":
        response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        assert response["session_id"] == "review"
        sender.assert_awaited_once()
    else:
        with pytest.raises(ActionableError, match="評価用WI原本"):
            await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        sender.assert_not_awaited()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("plan-path-in-basis", "`計画: "),
        ("plan-omitted", "`計画`に必要な入力がありません: `計画`"),
        ("unknown-basis", "`AWI`"),
        ("duplicate-basis", "重複"),
        ("ci-missing", "`原因commitOID`"),
        ("ci-contract-missing", "`review_contract`"),
        ("plan-ci-contract-missing", "`review_contract`"),
        ("wi-without-plan-missing-head", "`開始時のHEAD`"),
        ("plan-unreadable", "通常ファイルを参照できない"),
    ],
)
@pytest.mark.asyncio
async def test_exec_review_basis_preflight_rejects_before_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    plan = tmp_path / "plan.md"
    plan.write_text("# 計画\n## 概要\n### 計画メタ情報\n- 関連WI: なし\n", encoding="utf-8")
    params = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）"}
    if case == "plan-path-in-basis":
        params["レビュー基準"] = f"計画: {plan}"
    elif case == "plan-omitted":
        params["レビュー基準"] = "計画"
    elif case == "unknown-basis":
        params |= {"レビュー基準": "計画、AWI", "計画": str(plan)}
    elif case == "duplicate-basis":
        params |= {"レビュー基準": "計画, 計画", "計画": str(plan)}
    elif case == "ci-missing":
        params |= {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234"}
    elif case in {"ci-contract-missing", "plan-ci-contract-missing"}:
        params |= {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234", "原因commitOID": "def5678"}
        if case == "plan-ci-contract-missing":
            params |= {"レビュー基準": "計画、CI記録", "計画": str(plan)}
    elif case == "wi-without-plan-missing-head":
        params |= {"レビュー基準": "WI", "WI記録": "20261028-130047-001.md"}
    else:
        params |= {"レビュー基準": "計画", "計画": str(tmp_path / "missing.md")}
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    with pytest.raises(ActionableError) as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)
    assert expected in str(rejected.value)
    if case != "plan-unreadable":
        assert "レビュー基準" in rejected.value.next_action
    if case == "plan-omitted":
        assert "`レビュー基準: WI`・`WI記録: 記録なし`・`開始時のHEAD`・`review_contract`" in rejected.value.next_action
    sender.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {"レビュー基準": "計画、WI"},
        {"レビュー基準": "計画", "WI記録": f"参考: {_WI_REFERENCE}"},
        {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234", "原因commitOID": "def5678"},
        {"レビュー基準": "WI", "WI記録": "記録なし", "開始時のHEAD": "abc1234"},
        {
            "レビュー基準": "WI",
            "WI記録": "記録なし",
            "開始時のHEAD": "abc1234",
            "review_contract": "条項: 取り込み\n内容: 手順書の成果\n出典: 指示",
        },
    ],
)
@pytest.mark.asyncio
async def test_exec_review_basis_preflight_accepts_contract_inputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    plan = tmp_path / "plan.md"
    plan.write_text("# 計画\n## 概要\n### 計画メタ情報\n- 関連WI: なし\n", encoding="utf-8")
    extra = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）", **params}
    if "計画" in params["レビュー基準"]:
        extra["計画"] = str(plan)
    if "CI記録" in params["レビュー基準"]:
        extra["review_contract"] = "条項: CI修正\n内容: 変更の認可範囲を保つ\n出典: CI記録"
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=sender))
    response = await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=extra)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()


@pytest.mark.parametrize("source_form", ["bare", "qualified", "wrong-number", "wrong-wi", "duplicate", "prose"])
@pytest.mark.asyncio
async def test_exec_review_quote_sources_preflight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source_form: str
) -> None:
    notes = tmp_path / "notes"
    directory = notes / "2026" / "10"
    directory.mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    name = _WI_FIRST
    quotes = [f"原文{number}。" for number in range(1, 12)]
    quote_section = "\n\n".join(f"> {quote}" for quote in quotes)
    (directory / name).write_text(
        "---\ntype: awi\nsource: process-wi\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n\n"
        f"# 要求\n\n## 反映内容と反映先\n\n- 条件を満たす。\n\n## ユーザー発言の逐語引用\n\n{quote_section}\n",
        encoding="utf-8",
    )
    rows = [
        "| WI | 条件番号 | 区分 | 内容 | 出典 |",
        "| --- | --- | --- | --- | --- |",
        f"| {name} | 反映1 | 主要完成状態 | 条件を満たす。 | 反映内容1 |",
    ]
    for number, quote in enumerate(quotes, 1):
        source = f"引用{number}"
        if source_form == "qualified":
            source = f"{name} {source}"
        elif number == 1:
            source = {
                "wrong-number": f"{name} 引用11",
                "wrong-wi": f"{_WI_SECOND} 引用1",
                "prose": f"参照: {name} 引用1",
            }.get(source_form, source)
        rows.append(f"| {name} | 引用{number} | 原文照合 | {quote} | {source} |")
    if source_form == "duplicate":
        rows.append(f"| {name} | 別の条件 | 原文照合 | {quotes[0]} | {name} 引用1 |")
    params, sender = _review_start_inputs(tmp_path, monkeypatch, name, rows)
    if source_form in {"bare", "qualified"}:
        response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        assert response["session_id"] == "review"
        sender.assert_awaited_once()
    else:
        with pytest.raises(ActionableError, match="引用1 に対応する原文照合行が無いか重複"):
            await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        sender.assert_not_awaited()
