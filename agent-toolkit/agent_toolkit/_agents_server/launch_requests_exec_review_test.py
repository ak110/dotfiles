"""`_agents_server/launch_requests_materials.py`の実行レビュー起動前検証を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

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
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.launch_requests_support import TaskManager

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WI_FIRST = "20261028-130047-001.md"
_WI_SECOND = "20261028-130047-002.md"
_WI_REFERENCE = "20261028-130047-003.md"


@pytest.mark.asyncio
@pytest.mark.parametrize("material_valid", [False, True])
async def test_mcp_start_records_input_rejection_separately_from_backend_failure(tmp_path, monkeypatch, material_valid):
    sender = AsyncMock(side_effect=ActionableError("テスト用の起動障害", next_action="テストを確認する"))
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    instance = logging_config.ServerInstance("test", tmp_path / "instances/test.jsonl")
    monkeypatch.setattr(logging_config, "current_server_instance", lambda: instance)
    extra: dict[str, str] = {
        "レビュー基準": "WI",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "WI記録": _WI_FIRST if material_valid else "不正なWI名",
        "開始時のHEAD": "abc1234",
    }
    result = await mcp_tools.mcp._call_registered_tool(
        None,
        CallToolRequestParams(
            name="start",
            arguments={"cwd": str(tmp_path), "subagent_md_path": "exec-review", "extra_params": extra},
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


@pytest.mark.parametrize("separator", ["\n", "、", " "])
def test_exec_review_accepts_absolute_wi_paths(tmp_path: pathlib.Path, separator: str) -> None:
    """WIのファイル自体の絶対パスは、その中身を名前の一覧として読まず、名前として受け取る。  pyfltr: allow-comment"""
    paths = [tmp_path / name for name in (_WI_FIRST, _WI_SECOND)]
    for path in paths:
        path.write_text(f"---\ntype: awi\n---\n\n# 参考: {_WI_REFERENCE}\n", encoding="utf-8")
    assert launch_requests_materials.exec_review_wi_names({"WI記録": str(paths[0])}) == {_WI_FIRST}
    record = separator.join(map(str, paths))
    assert launch_requests_materials.exec_review_wi_names({"WI記録": record}) == {_WI_FIRST, _WI_SECOND}


@pytest.mark.parametrize(
    "record, expected",
    [
        pytest.param(None, {_WI_FIRST, _WI_SECOND, _WI_REFERENCE}, id="plan-only"),
        pytest.param("記録なし", {_WI_FIRST, _WI_SECOND, _WI_REFERENCE}, id="no-record"),
        pytest.param(f"{_WI_FIRST}、{_WI_SECOND}", {_WI_FIRST, _WI_SECOND}, id="partial-integration"),
        pytest.param(
            f"説明。{_WI_REFERENCE}は次回\n対象WI: {_WI_FIRST}（主）\n対象WI: {_WI_SECOND}", {_WI_FIRST, _WI_SECOND}, id="line"
        ),
        pytest.param(f"{_WI_FIRST}を先に見る", {_WI_FIRST, _WI_SECOND, _WI_REFERENCE}, id="prose-does-not-narrow"),
    ],
)
@pytest.mark.parametrize("basis", ["計画", "計画、WI"])
def test_exec_review_wi_names_with_plan(tmp_path: pathlib.Path, basis: str, record: str | None, expected: set[str]) -> None:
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


@pytest.mark.parametrize(
    "record, expected",
    [
        pytest.param(f"{_WI_FIRST}の修正。{_WI_SECOND}も同じcommitで直した", {_WI_FIRST, _WI_SECOND}, id="prose"),
        pytest.param(f"説明\n  対象WI: {_WI_FIRST}\n参考: {_WI_REFERENCE}", {_WI_FIRST}, id="indented-line"),
        pytest.param("記録なし（依頼文だけの作業）", set(), id="no-record"),
    ],
)
def test_exec_review_wi_names_without_plan(record: str, expected: set[str]) -> None:
    assert launch_requests_materials.exec_review_wi_names({"レビュー基準": "WI", "WI記録": record}) == expected


@pytest.mark.asyncio
async def test_exec_review_without_any_target_is_rejected(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    params = {
        "レビュー基準": "WI",
        "WI記録": "対象WI:",
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    with pytest.raises(ActionableError, match="WI記録.*WIのファイル名が1つもない"):
        await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_awi_exec_review_launches_without_plan_or_review_contract(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """単独AWIの実行レビューが計画・review_contract・指摘管理表なしで起動できることを検証する。  pyfltr: allow-comment"""
    params = {
        "レビュー基準": "WI",
        "WI記録": _WI_FIRST,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    response = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("plan-path-in-basis", "`計画:`"),
        ("plan-omitted", "`計画`に必要な入力がありません: `計画`"),
        ("unknown-basis", "`AWI`"),
        ("ci-missing", "`原因commitOID`"),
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
    plan.write_text("# 計画\n", encoding="utf-8")
    params: dict[str, str] = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）"}
    if case == "plan-path-in-basis":
        params["レビュー基準"] = f"計画: {plan}"
    elif case == "plan-omitted":
        params["レビュー基準"] = "計画"
    elif case == "unknown-basis":
        params |= {"レビュー基準": "計画、AWI", "計画": str(plan)}
    elif case == "ci-missing":
        params |= {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234"}
    elif case == "wi-without-plan-missing-head":
        params |= {"レビュー基準": "WI", "WI記録": _WI_FIRST}
    else:
        params |= {"レビュー基準": "計画", "計画": str(tmp_path / "missing.md")}
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    with pytest.raises(ActionableError) as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)
    assert expected in str(rejected.value)
    sender.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {"レビュー基準": "計画、WI"},
        {"レビュー基準": "計画・WI"},
        {"レビュー基準": '["計画", "WI", "計画"]'},
        {"レビュー基準": "計画", "WI記録": f"参考: {_WI_REFERENCE}"},
        {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234", "原因commitOID": "def5678"},
        {"レビュー基準": "WI", "WI記録": "記録なし", "開始時のHEAD": "abc1234"},
        {"レビュー基準": "WI", "WI記録": _WI_FIRST, "開始時のHEAD": "abc1234"},
    ],
)
@pytest.mark.asyncio
async def test_exec_review_basis_preflight_accepts_contract_inputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    plan = tmp_path / "plan.md"
    plan.write_text("# 計画\n", encoding="utf-8")
    extra = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）", **params}
    if "計画" in params["レビュー基準"]:
        extra["計画"] = str(plan)
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    response = await mcp_tools.start(str(tmp_path), subagent_md_path=str(document), extra_params=extra)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()
