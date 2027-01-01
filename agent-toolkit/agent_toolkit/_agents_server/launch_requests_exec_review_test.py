from __future__ import annotations

import pathlib
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    launch_requests,
    launch_requests_materials,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.launch_requests_support import TaskManager

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WI_FIRST = "20261028-130047-001.md"
_WI_SECOND = "20261028-130047-002.md"
_WI_REFERENCE = "20261028-130047-003.md"
_WI_INPUTS = {"WI記録": _WI_FIRST, "開始時のHEAD": "abc1234"}
_CI_INPUTS = {"CI記録": "記録", "修正系列の開始時のHEAD": "abc1234", "原因commitOID": "def5678"}


@pytest.mark.asyncio
@pytest.mark.parametrize("material_valid", [False, True])
async def test_start_with_an_invalid_material_does_not_reach_the_backend(tmp_path, monkeypatch, material_valid):
    sender = AsyncMock(side_effect=ActionableError("テスト用の起動障害", next_action="テストを確認する"))
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    extra: dict[str, str] = {
        "レビュー基準": "WI",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
        "WI記録": _WI_FIRST if material_valid else "不正なWI名",
        "開始時のHEAD": "abc1234",
    }
    result = await agent_operations.perform(
        "start", {"cwd": str(tmp_path), "subagent_md_path": "exec-review", "extra_params": extra}
    )
    assert result.is_error
    if material_valid:
        sender.assert_awaited_once()
        assert "テスト用の起動障害" in result.text
    else:
        sender.assert_not_awaited()
        assert "WI記録" in result.text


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
    paths = [tmp_path / name for name in (_WI_FIRST, _WI_SECOND)]
    for path in paths:
        path.write_text(f"---\ntype: awi\n---\n\n# 参考: {_WI_REFERENCE}\n", encoding="utf-8")
    assert launch_requests_materials.exec_review_wi_names({"WI記録": str(paths[0])}) == {_WI_FIRST}
    record = separator.join(map(str, paths))
    assert launch_requests_materials.exec_review_wi_names({"WI記録": record}) == {_WI_FIRST, _WI_SECOND}


@pytest.mark.parametrize(
    "record, expected",
    [
        pytest.param(f"{_WI_FIRST}の修正。{_WI_SECOND}も同じコミットで直した", {_WI_FIRST, _WI_SECOND}, id="prose"),
        pytest.param(f"説明\n  対象WI: {_WI_FIRST}\n参考: {_WI_REFERENCE}", {_WI_FIRST}, id="indented-line"),
        pytest.param("記録なし（依頼文だけの作業）", set(), id="no-record"),
    ],
)
def test_exec_review_wi_names(record: str, expected: set[str]) -> None:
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
        await agent_operations.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_awi_exec_review_launches(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    params = {
        "レビュー基準": "WI",
        "WI記録": _WI_FIRST,
        "開始時のHEAD": "abc1234",
        "引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）",
    }
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    response = await agent_operations.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("value-in-basis", f"`{_WI_FIRST}`"),
        ("unknown-basis", "`AWI`"),
        ("ci-missing", "`原因commitOID`"),
        ("wi-missing-head", "`開始時のHEAD`"),
    ],
)
@pytest.mark.asyncio
async def test_exec_review_basis_preflight_rejects_before_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    params: dict[str, str] = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）"}
    if case == "value-in-basis":
        params["レビュー基準"] = f"WI {_WI_FIRST}"
    elif case == "unknown-basis":
        params["レビュー基準"] = "WI、AWI"
    elif case == "ci-missing":
        params |= {"レビュー基準": "CI記録", "CI記録": "記録", "修正系列の開始時のHEAD": "abc1234"}
    else:
        params |= {"レビュー基準": "WI", "WI記録": _WI_FIRST}
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    with pytest.raises(ActionableError) as rejected:
        await agent_operations.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)
    assert expected in str(rejected.value)
    sender.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {"レビュー基準": "WI、CI記録", **_WI_INPUTS, **_CI_INPUTS},
        {"レビュー基準": "WI・CI記録", **_WI_INPUTS, **_CI_INPUTS},
        {"レビュー基準": '["WI", "CI記録", "WI"]', **_WI_INPUTS, **_CI_INPUTS},
        {"レビュー基準": "CI記録", **_CI_INPUTS},
        {"レビュー基準": "WI", "WI記録": "記録なし", "開始時のHEAD": "abc1234"},
        {"レビュー基準": "WI", **_WI_INPUTS},
    ],
)
@pytest.mark.asyncio
async def test_exec_review_basis_preflight_accepts_contract_inputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    extra = {"引き継ぎ記録先": f"{tmp_path / 'handoff.md'}（新規）", **params}
    document = launch_requests.resolve_task_document_path("exec-review")
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=sender))
    response = await agent_operations.start(str(tmp_path), subagent_md_path=str(document), extra_params=extra)
    assert response["session_id"] == "review"
    sender.assert_awaited_once()
