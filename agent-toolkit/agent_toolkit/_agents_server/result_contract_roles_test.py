from __future__ import annotations

import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    launch_prompts,
    launch_requests,
    launch_requests_materials,
    manager,
    result_contract,
    state,
)
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError


def _role_session(name: str, **fields: Any) -> state.SessionState:
    document = task_documents.find_role_document(launch_prompts.PLUGIN_ROOT, name)
    assert document is not None, name
    return state.SessionState("role", str(document.parent), prompt=task_documents.task_prompt_header(document), **fields)


@pytest.mark.parametrize("role", [None, "add-wi.subagent.md"])
@pytest.mark.parametrize(
    "explanation",
    ["2件の原稿をレビュー担当が検収しています。", "定期確認の予約はできませんでしたが、待機は続けられます。"],
)
def test_explained_wait_does_not_trigger_format_recovery(tmp_path, role, explanation) -> None:
    session = _role_session(role) if role else state.SessionState("free", str(tmp_path), launch_kind="explore")
    message = f"{explanation}\n\n待機中: bg-1\n"
    assert result_contract.is_wait_statement(message)
    assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None


@pytest.mark.parametrize(
    ("message", "only_wait"),
    [
        ("待機中: bg-1\n次に確認する。", True),
        ("状況の説明\n待機中:bg-1", True),
        ("説明\n状態: 進行中\n- **待機中: bg-1**", True),
        ("```text\n待機中: bg-1\n```", True),
        ("状態: completed\n結果: 完了\n待機中: bg-1", False),
        ("取り込み完了\n報告: /report.json\n待機中: bg-1", False),
        ("続行できない区分: external_wait\n続行できない理由: 外部待ち\n待機中: bg-1", False),
    ],
)
def test_wait_declaration_is_accepted_in_any_layout(message: str, only_wait: bool) -> None:
    session = _role_session("exec.subagent.md")
    assert result_contract.wait_statement_target(message) == "bg-1"
    assert result_contract.is_session_wait_statement(session, message) is only_wait
    assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None


@pytest.mark.parametrize("other", ["", "external_wait", "context_handoff"])
@pytest.mark.parametrize(
    ("role", "ci_result", "rechecked"),
    [
        ("publication.subagent.md", "CIの結果: CI修正待ち\n", False),
        ("publication.subagent.md", "CIの結果: CI成功\n", True),
        ("publication.subagent.md", "", True),
        ("exec.subagent.md", "CIの結果: CI修正待ち\n", True),
    ],
)
def test_publication_waiting_for_a_ci_fix_is_not_rechecked(role: str, ci_result: str, rechecked: bool, other: str) -> None:
    session = _role_session(role)
    message = f"続行できない区分: owner_input\n続行できない理由: 委譲元の手配が必要\n{ci_result}診断: lintの失敗\n"
    if other:
        message += f"続行できない区分: {other}\n続行できない理由: 残りは待ち\n"
    for _reply in range(2):
        result = {"status": "completed", "agent_message": message, "error": None}
        assert result_contract.hold_invalid_result(session, result) is rechecked
        assert result["agent_message"] == message and result["error"] is None
        state.begin_reply(session)


def test_wait_without_target_is_not_a_wait() -> None:
    assert result_contract.wait_statement_target("状況の説明\n待機中: なし") is None


def test_publication_role_accepts_ci_correction_and_success_examples() -> None:
    session = _role_session("publication.subagent.md")
    document = task_documents.launched_task_document(session.prompt)
    assert document is not None
    output = document.read_text(encoding="utf-8").split("\n## 出力\n", maxsplit=1)[1]
    blocks = [block.split("\n```", maxsplit=1)[0] for block in output.split("```text\n")[1:]]
    success, correction, interrupted = blocks

    assert "CIの結果: CI修正待ち" in correction.splitlines()
    assert success.startswith("公開完了\n")
    interrupted = f"続行できない区分: external_wait\n続行できない理由: 反映の中断\n{interrupted}"
    for message in (correction, success, interrupted):
        assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None
        for label in ("CIの結果", "CIで検証したcommit", "ベースbranchのHEAD"):
            assert sum(line.startswith(f"{label}: ") for line in message.splitlines()) == 1


@pytest.mark.parametrize(
    ("name", "message", "valid"),
    [
        ("add-wi.subagent.md", "調査は未完了のため、completedとは返せない。原因分析が残っている。", False),
        ("add-wi.subagent.md", "状態: completed\n結果: 投入済み", True),
        ("add-wi.subagent.md", "待機中: 01a1d000", True),
        ("add-wi.subagent.md", "結果: 調査済み\n続行できない区分: owner_input\n続行できない理由: 対象の確定が必要", True),
        (
            "publication.subagent.md",
            "続行できない区分: external_wait\n続行できない理由: CIの照会に必要なサービスの復旧待ち\nCIの結果: 未判定",
            True,
        ),
        ("exec.subagent.md", "取り込み待ち\n報告: /reports/a.json", True),
        ("exec.subagent.md", "計画検査完了\n計画ファイル: /plan.md", False),
        ("exec.subagent.md", "統合準備完了\n統合区分: マージあり", False),
        ("exec.subagent.md", "実装完了\n検証結果: 全件成功", True),
        ("exec.subagent.md", "対応完了（再レビュー不要）", True),
        ("exec.subagent.md", "実装は途中で、取り込み完了までは進めていない", False),
        # 2026-12-15、agyのレーン担当が見出しの後に値を続けて返した形。 pyfltr: allow-comment(判断の理由)
        ("exec.subagent.md", "取り込み完了: 47ac5a87766f1038ef0ee7e9bd662206c8bfced5\n報告: /reports/a.json", True),
        ("exec.subagent.md", "取り込み待ち：47ac5a87766f1038ef0ee7e9bd662206c8bfced5\n報告: /reports/a.json", True),
        ("exec.subagent.md", "取り込み待ち済みの扱いを相談したい", False),
        ("ui-ux-review.subagent.md", "判定: 合格\n根拠: 主要シナリオを操作した", True),
        ("external-write-review.subagent.md", "再レビュー: 不要だと思う\n理由: 事実は変わらない", True),
        ("exec.subagent.md", "検証を終えた。\n\n**実装完了**\n- 全件成功", True),
    ],
)
def test_role_task_requires_fixed_line_or_classified_reason(name: str, message: str, valid: bool) -> None:
    session = _role_session(name)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})
    assert (reason is None) is valid


@pytest.mark.parametrize(
    ("launch_kind", "effort", "expected", "lookup_fails"),
    [
        ("delegate", "low", "low", False),
        ("delegate", "max", "max", False),
        ("explore", "low", "low", False),
        ("delegate", "low", "low", True),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_role_free_text_recovery_preserves_effort_once(
    monkeypatch: pytest.MonkeyPatch,
    launch_kind: str,
    effort: str,
    expected: str,
    lookup_fails: bool,
) -> None:
    if lookup_fails:

        def fail(*_: object) -> tuple[str, ...]:
            raise OSError("段の一覧を取得できない")

        monkeypatch.setattr("agent_toolkit._common.effort.cli_levels", fail)
    session = _role_session(
        "defect-investigation.subagent.md", engine="claude", model="opus", effort=effort, launch_kind=launch_kind
    )
    message = "調査は未完了…completedとは返せない"
    assert result_contract.hold_invalid_result(session, {"status": "completed", "agent_message": message, "error": None})
    prompts: list[str] = []

    async def reply(current: state.SessionState, prompt: str) -> dict[str, str]:
        prompts.append(prompt)
        state.begin_reply(current, preserve_waits=True)
        return {"delivery": "reply_started"}

    backend = Mock(send_message=AsyncMock(side_effect=reply), set_effort=AsyncMock())
    async with manager.AgentsServerManager() as owner:
        monkeypatch.setattr(owner, "_backend", Mock(return_value=backend))
        await owner._advance_child_session_wait(session)  # noqa: SLF001
    assert len(prompts) == 1 and "診断:" in prompts[0]
    assert session.effort == expected
    backend.set_effort.assert_not_awaited()
    assert not session.effort_history
    assert "effortを" not in prompts[0]
    result: dict[str, Any] = {"status": "completed", "agent_message": message, "error": None}
    assert not result_contract.hold_invalid_result(session, result)
    error = result["error"]
    assert isinstance(error, dict)
    details = dict(error)
    assert details["resultContract"] and details["nextAction"] == result_contract.RECOVERY_NEXT_ACTION


@pytest.mark.parametrize(
    "role,value,valid",
    [
        ("exec.subagent.md", "状態: 未完了", False),
        ("exec.subagent.md", "状態: unfinished", False),
        ("exec.subagent.md", "状態: completed extra", True),
        ("add-wi.subagent.md", "状態: drafted", True),
        ("publication.subagent.md", "状態: incomplete", False),
    ],
)
def test_role_state_values_match_declaration(role, value, valid):
    session = _role_session(role)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": value})
    assert (reason is None) is valid


_SCREENS = ["/settings（設定を開く）", "/hosts（一覧を開く）"]


def _ui_ux_session(screens: list[str] | None = None) -> state.SessionState:
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "ui-ux-review")
    _, prompt, kind, _ = launch_requests.task_document_request(
        str(role),
        {
            "対象worktree": str(role.parent),
            "対象HEAD": "c" * 40,
            "変更画面": json.dumps(_SCREENS[:1] if screens is None else screens, ensure_ascii=False),
            "同種の既存画面": "なし（検索語: 設定、範囲: 全画面）",
            "主要シナリオ": "既定のホストを設定して保存する",
            "ユーザー像": f"`{role.parent / 'ui-ux-review.parent.md'}`「ユーザー像」",
            "検証環境": "http://127.0.0.1:8000/",
            "引き継ぎ記録先": "/managed-temp/ui-ux.md",
            "round": "1",
        },
    )
    return state.SessionState("role", str(role.parent), prompt=prompt, launch_kind=kind)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('["/settings", "通知: 完了"]', ["/settings", "通知: 完了"]),
        ("- /settings（設定を開く）\n- /hosts\n", ["/settings（設定を開く）", "/hosts"]),
        ("/settings\n設定を開いて保存を押す", ["/settings\n設定を開いて保存を押す"]),
    ],
)
def test_changed_screens_are_read_from_arrays_lists_and_prose(value: str, expected: list[str]) -> None:
    assert launch_requests_materials.changed_screens(value) == expected


@pytest.mark.parametrize(
    ("message", "missing"),
    [
        ("判定: 合格\n変更画面の実描画: 1 | {capture} | 観測\n変更画面の実描画: 2 | {capture} | 観測", ()),
        ("```text\n- **判定**: 合格\n- 変更画面の実描画: 1 | 確認済み | `{capture}`、保存後の一覧\n```", ("番号2",)),
        ("判定: 合格\n保存した画像は{capture}（2画面）", ()),
        (
            "判定: 合格\nE3 = {base}\n変更画面の実描画: 1 | E3/round1.png | 観測\n変更画面の実描画: 2 | E3/missing.png | 観測",
            ("番号2",),
        ),
        (
            "判定: 合格\n`<E>`＝`{base}`\n変更画面の実描画: 1 | <E>/round1.png | 観測\n変更画面の実描画: 2 | {capture} | 観測",
            (),
        ),
        (
            "判定: 合格\nS: {base}\n```text\n変更画面の実描画: 1 | S/round1.png | 観測\n変更画面の実描画: 2 | …/shots/round1.png | 観測\n```",
            (),
        ),
        ("判定: 合格\n```text\n変更画面の実描画: 1 | {capture} | 観測\n変更画面の実描画: 2 | {capture} | 観測\n```", ()),
        ("判定: 合格\nS = {base}\n変更画面の実描画: 1 | E/round1.png | 観測", ("番号1", "番号2")),
        ("判定: 合格\n保存先はS＝{base}\n変更画面の実描画: 1 | 画像はS/round1.png", ("番号2",)),
        (
            "判定: 合格\n記録: {record}\n保存先: {base}\n変更画面の実描画: 1 | …/shots/round1.png\n変更画面の実描画: 2 | …/round1.png",
            (),
        ),
        (
            "判定: 合格\nA = {base}\n保存先: {other}\n変更画面の実描画: 1 | …/shots/round1.png\n変更画面の実描画: 2 | …/round1.png",
            ("番号1", "番号2"),
        ),
        (
            "判定: 合格\nA = {base}\nB = {other}\n変更画面の実描画: 1 | A/round1.png\n変更画面の実描画: 2 | …/shots/round1.png",
            ("番号2",),
        ),
        ("判定: 合格\nA = {other}\nA = {base}\n変更画面の実描画: 1 | A/round1.png", ("番号1", "番号2")),
        (
            "判定: 合格\n記録: {record}\nS = {base}\n変更画面の実描画: 1 | …/shots/round1.png\n変更画面の実描画: 2 | …/round1.png",
            (),
        ),
        ("判定: 合格\n記録: {record}\n変更画面の実描画: 1 | …/review.md", ("番号1", "番号2")),
        ("判定: 合格\n記録: {capture}", ("番号1", "番号2")),
        ("判定: 合格\n変更画面の実描画: 1 | {capture}.missing | 観測", ("番号1", "番号2")),
        ("判定: 不合格\n使う人が困る点: なし", ()),
    ],
)
def test_ui_ux_pass_needs_saved_captures_in_any_notation(
    tmp_path: pathlib.Path, message: str, missing: tuple[str, ...]
) -> None:
    capture = tmp_path / "shots" / "round1.png"
    capture.parent.mkdir()
    capture.write_bytes(b"png")
    other = tmp_path / "other" / "shots"
    other.mkdir(parents=True)
    record = tmp_path / "review.md"
    record.write_text("判定の根拠", encoding="utf-8")
    result = {
        "status": "completed",
        "agent_message": message.format(capture=capture, base=capture.parent, other=other, record=record),
    }
    reason = result_contract.invalid_result_reason(_ui_ux_session(_SCREENS), result)
    assert [number for number in ("番号1", "番号2") if number in (reason or "")] == list(missing)


@pytest.mark.parametrize("value", ["", "[]", '[""]'])
def test_ui_ux_launch_rejects_an_empty_screen_list(value: str) -> None:
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "ui-ux-review")
    with pytest.raises(ActionableError, match="変更画面"):
        launch_requests_materials._check_explore_materials(role, {"変更画面": value})  # noqa: SLF001


def test_ui_ux_launch_requires_existing_user_persona_file(tmp_path: pathlib.Path) -> None:
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "ui-ux-review")
    screens = json.dumps(_SCREENS[:1], ensure_ascii=False)
    with pytest.raises(ActionableError, match="ユーザー像"):
        launch_requests_materials._check_explore_materials(
            role, {"変更画面": screens, "ユーザー像": str(tmp_path / "missing.md")}
        )  # noqa: SLF001
    policy = tmp_path / "screen-policy.md"
    policy.write_text("## ユーザー像\n", encoding="utf-8")
    launch_requests_materials._check_explore_materials(role, {"変更画面": screens, "ユーザー像": f"`{policy}`「ユーザー像」"})  # noqa: SLF001


def test_ui_ux_launch_accepts_single_screen_array() -> None:
    assert _ui_ux_session(["/settings（設定を開く）"]).prompt


def test_retired_screen_review_role_is_rejected_as_unknown() -> None:
    retired = "-".join(("usability", "review"))
    with pytest.raises(ValueError, match="受理する役割名"):
        launch_requests.resolve_task_document_path(retired)
    assert not (launch_prompts.PLUGIN_ROOT / "skills/delegate/roles" / f"{retired}.subagent.md").exists()


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("取り込み完了", "取り込み完了"),
        ("取り込み完了: /reports/a.json", "取り込み完了"),
        ("取り込み待ち：47ac5a8", "取り込み待ち"),
        ("取り込み待ち済み", None),
        ("報告: /reports/a.json", None),
    ],
)
def test_leading_head_reads_heading_followed_by_value(line: str, expected: str | None) -> None:
    document = task_documents.find_role_document(launch_prompts.PLUGIN_ROOT, "exec.subagent.md")
    heads = result_contract.declared_result_heads(document)
    assert result_contract.leading_head(line, heads) == expected
