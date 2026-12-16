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
    ("message", "reason"),
    [
        ("待機中: bg-1\n次に確認する。", "待機表明が最後の行にありません"),
        ("状況の説明\n待機中: ", "待機表明に実行識別子がありません"),
        ("状況の説明\n待機中:bg-1", "コロンと実行識別子の間に半角空白が必要です"),
        ("説明\n状態: pending\n待機中: bg-1", "待機表明が混ざっています"),
        ("続行できない区分: external_wait\n待機中: bg-1", "待機表明が混ざっています"),
        ("続行できない理由: 入力待ち\n待機中: bg-1", "待機表明が混ざっています"),
        ("計画検査完了\n統合区分: マージあり\n待機中: bg-1", "待機表明が混ざっています"),
    ],
)
def test_rejected_wait_explains_boundary(message, reason) -> None:
    session = _role_session("exec.subagent.md")
    assert not result_contract.is_session_wait_statement(session, message)
    diagnostic = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})
    assert diagnostic is not None
    assert reason in diagnostic
    assert "最後の行を「待機中: <実行識別子>」" in diagnostic


def test_completed_and_unavailable_remain_results_not_waits(tmp_path) -> None:
    session = state.SessionState("free", str(tmp_path), launch_kind="explore")
    for result_body in ("状態: completed", "続行できない区分: external_wait\n続行できない理由: 外部の完了待ち"):
        message = result_body + "\n待機中: bg-1"
        assert not result_contract.is_wait_statement(message)
        assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None


def test_fenced_result_head_does_not_conflict_with_wait() -> None:
    assert result_contract.is_wait_statement(
        "説明\n待機中: bg-1\n```text\n状態: completed\n計画検査完了\n```", ("計画検査完了",)
    )


def test_publication_role_accepts_ci_correction_and_success_examples() -> None:
    session = _role_session("publication.subagent.md")
    document = task_documents.launched_task_document(session.prompt)
    assert document is not None
    output = document.read_text(encoding="utf-8").split("\n## 出力\n", maxsplit=1)[1]
    success, correction = [block.split("\n```", maxsplit=1)[0] for block in output.split("```text\n")[1:]]

    assert "CIの結果: CI修正待ち" in correction.splitlines()
    assert success.startswith("公開完了\n")
    for message in (correction, success):
        assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message}) is None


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
        ("exec.subagent.md", "計画検査完了\n計画ファイル: なし\n統合区分: マージあり\nAWI: a.md", True),
        (
            "exec.subagent.md",
            "計画検査完了\n計画ファイル: /plan.md\n統合区分: マージなし\nAWI: a.md\n"
            "計画ファイル: なし\n統合区分: マージあり\nAWI: b.md",
            True,
        ),
        # 2026-12-06の試走でplan_readyを報告して実装開始を待つレーンが返し、failedと判定された形。  # pyfltr: allow-comment
        (
            "exec.subagent.md",
            "計画検査完了\n計画ファイル: /plans/06-1523_process-wi_レーン01.md\n統合区分: マージあり\n"
            "AWI: 20261125-161856-001.md\n\nlane-01の計画は構造検査を通り、`plan_ready`を報告しました。"
            "`実装開始`の指示を待っています。",
            True,
        ),
        (
            "exec.subagent.md",
            "計画検査完了\n計画ファイル: /plan.md\n統合区分: マージなし\nAWI: a.md\n"
            "計画ファイル: なし\n統合区分: マージなし\nAWI: b.md",
            True,
        ),
        ("exec.subagent.md", "計画作成完了\n計画ファイル: /plan.md", True),
        ("exec.subagent.md", "計画なし準備完了\n統合区分: マージあり\nAWI: a.md", True),
        ("exec.subagent.md", "統合準備完了\n統合区分: マージあり", True),
        ("exec.subagent.md", "実装完了\n検証結果: 全件成功", True),
        ("exec.subagent.md", "対応完了（再レビュー不要）", True),
        ("exec.subagent.md", "実装は途中で、統合完了までは進めていない", False),
        # pyfltr: allow-comment 2026-12-15、agyのレーン担当が見出しの後に値を続けて返した形。
        ("exec.subagent.md", "計画作成完了: /plans/15-2104_process-wi.md\n報告: /reports/a-plan_ready.json", True),
        ("exec.subagent.md", "統合準備完了：47ac5a87766f1038ef0ee7e9bd662206c8bfced5\n報告: /reports/a.json", True),
        ("exec.subagent.md", "統合準備完了済みの扱いを相談したい", False),
        ("ui-ux-review.subagent.md", "判定: 合格\n根拠: 主要シナリオを操作した", False),
    ],
)
def test_role_task_requires_fixed_line_or_classified_reason(name: str, message: str, valid: bool) -> None:
    """役割taskは状態行・役割固有の固定行・待機・区分付きの続行不能だけを完了として公開する。"""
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
    """自由文の早期返却は同じeffortで一度継続し、再違反を診断付きで公開する。

    最上段・軽量起動・段の取得失敗ではeffortを変えずに回復入力だけを送る。
    """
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
        ("exec.subagent.md", "状態: completed extra", False),
        ("add-wi.subagent.md", "状態: drafted", True),
        ("publication.subagent.md", "状態: incomplete", False),
    ],
)
def test_role_state_values_match_declaration(role, value, valid):
    session = _role_session(role)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": value})
    assert (reason is None) is valid


@pytest.mark.parametrize(
    ("comparison", "accessibility", "valid"),
    [
        ("確認済み | 同じ製品の一覧と設定画面を比較した | 外見: 共通部品と配色が一致した", True, True),
        ("確認済み | 同じ製品の一覧と設定画面を比較した | 外見: 共通部品と配色が一致した", False, False),
        ("確認済み | 同じ製品の一覧と設定画面を比較した", True, False),
        ("確認済み | 同じ製品の一覧と設定画面を比較した | 外見: なし", True, False),
        ("", True, False),
        ("外部類例との比較は未確認", True, False),
    ],
)
def test_ui_ux_pass_requires_each_whole_screen_observation(comparison: str, accessibility: bool, valid: bool) -> None:
    session = _ui_ux_session()
    message = _ui_ux_message(comparison, accessibility=accessibility)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})
    assert (reason is None) is valid
    if reason:
        assert ("類例の比較" if accessibility else "可読性・アクセシビリティ") in reason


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


def _rendering(number: int, observation: str = "/managed-temp/round1/screen.png、保存後の一覧を観測した") -> str:
    return f"\n変更画面の実描画: {number} | 確認済み | {observation}"


def _ui_ux_reason(session: state.SessionState, message: str) -> str | None:
    return result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})


@pytest.mark.parametrize(
    ("verdict", "rows", "valid"),
    [
        ("合格", [1], False),
        ("合格", [1, 2], True),
        ("不合格", [], True),
        ("未確定", [], True),
    ],
)
def test_ui_ux_pass_requires_rendering_of_every_changed_screen(verdict: str, rows: list[int], valid: bool) -> None:
    session = _ui_ux_session(_SCREENS)
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した", rows=rows)
    message = message.replace("判定: 合格", f"判定: {verdict}")
    reason = _ui_ux_reason(session, message)
    assert (reason is None) is valid
    if reason is not None:
        assert "番号2" in reason and "/hosts" in reason and "前回のround" in reason
        assert "番号1" not in reason


def test_ui_ux_pass_accepts_reference_to_previous_round_capture() -> None:
    session = _ui_ux_session(_SCREENS)
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した") + _rendering(
        2, "修正の範囲外のため、round 1の/managed-temp/round1/hosts.pngを参照する"
    )
    assert _ui_ux_reason(session, message) is None


def test_ui_ux_pass_from_legacy_string_input_guides_relaunch_with_array() -> None:
    session = _ui_ux_session()
    legacy = json.dumps(_SCREENS[:1], ensure_ascii=False)
    assert f"変更画面: {legacy}" in session.prompt
    session.prompt = session.prompt.replace(f"変更画面: {legacy}", "変更画面: (1)/settings (2)/hosts")
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した")
    reason = _ui_ux_reason(session, message)
    assert reason is not None
    assert "起動し直す" in reason and "1画面1要素のJSON配列" in reason


@pytest.mark.parametrize("value", ['"/settings"', "/settings", "[]", '["/settings", 1]', '[""]', "{}"])
def test_ui_ux_launch_rejects_changed_screens_other_than_array(value: str) -> None:
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "ui-ux-review")
    with pytest.raises(ActionableError) as error:
        launch_requests_materials._check_explore_materials(role, {"変更画面": value})  # noqa: SLF001
    assert "1画面か1種類の通知を1要素" in str(error.value.next_action)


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


def test_ui_ux_pass_explains_fields_inside_code_block() -> None:
    session = _ui_ux_session()
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した")
    head, _, fields = message.partition("\n")
    reason = _ui_ux_reason(session, f"{head}\n```text\n{fields}\n```")
    assert reason is not None and "情報設計（コードブロックの中にだけあります）" in reason
    assert "コードブロックの外へ" in reason
    reason = _ui_ux_reason(session, f"```text\n{message}\n```")
    assert reason is not None and "コードブロックの外へ" in reason


def test_ui_ux_pass_explains_partial_confirmation_status() -> None:
    session = _ui_ux_session()
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した").replace(
        "入力負担: 確認済み |", "入力負担: 確認済み（一部のみ） |"
    )
    reason = _ui_ux_reason(session, message)
    assert reason is not None and "`確認済み（一部のみ）`" in reason
    assert "一語" in reason and "判定を`合格`にせず" in reason


def _ui_ux_message(comparison: str, *, accessibility: bool = True, rows: list[int] | None = None) -> str:
    message = (
        "判定: 合格"
        + "".join(_rendering(number) for number in ([1] if rows is None else rows))
        + f"\n類例の比較: {comparison}\n"
        "情報設計: 確認済み | 既定のホストを上部に置き、左の分類から設定を切り替える\n"
        "行の揃い: 確認済み | 広幅・狭幅で状態の位置を比較した\n"
        "冗長表示: 確認済み | 一覧の値がない行に固定文言が出ない\n"
        "入力負担: 確認済み | 期限を日時欄から選べる\n"
        "modern-web-guidanceのガイドと適用結果: 確認済み | フォームのラベルとエラー通知を実画面で確認した"
    )
    if accessibility:
        message += "\n可読性・アクセシビリティ: 確認済み | 最小14px、主要文字は7:1、TabとEnterで保存、ボタンは44px角"
    return message


@pytest.mark.parametrize(
    "label",
    [
        "類例の比較",
        "情報設計",
        "行の揃い",
        "冗長表示",
        "入力負担",
        "可読性・アクセシビリティ",
        "modern-web-guidanceのガイドと適用結果",
    ],
)
@pytest.mark.parametrize("case", ["annotation", "unconfirmed", "empty", "duplicate", "split"])
def test_ui_ux_evidence_separates_confirmation_from_explanation(label: str, case: str) -> None:
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した")
    lines = message.splitlines()
    index = next(index for index, line in enumerate(lines) if line.startswith(f"{label}:"))
    if case == "annotation":
        lines[index] += "。別項目は未確認・未検証・未実施・未調査で、比較なし・該当なしの項目も除外した"
    elif case == "unconfirmed":
        lines[index] = f"{label}: 未実施 | 次の確認で操作する"
    elif case == "empty":
        lines[index] = f"{label}: 確認済み | "
    elif case == "duplicate":
        lines.append(lines[index])
    else:
        lines[index] = lines[index].replace("確認済み | ", "確認済み |\n  ")
    session = _ui_ux_session()
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": "\n".join(lines)})
    assert (reason is None) is (case in {"annotation", "split"})


@pytest.mark.parametrize(
    ("observation", "accepted"),
    [
        (" 確認済み\n- 最小14px\n  TabとEnterで保存", True),
        ("\n- 確認済み | 最小14px\n- TabとEnterで保存", True),
        (" 確認済み\n\n- 最小14px", False),
        (" 確認済み\n別の段落\n- 最小14px", False),
        (" 確認済み\n- なし\n- 対象外", False),
        (" 確認済み\n- 確認済み", False),
        (" 確認済み\n  確認済み |", False),
        ("\n- 最小14px", False),
        ("\n- 未実施 | 最小14px", False),
    ],
)
def test_ui_ux_evidence_accepts_only_observations_in_the_same_field(observation: str, accepted: bool) -> None:
    session = _ui_ux_session()
    message = _ui_ux_message("確認済み | 一覧と設定を比較した | 外見: 共通スタイルが一致した")
    label = "可読性・アクセシビリティ:"
    before, _, _ = message.partition(label)
    reason = result_contract.invalid_result_reason(
        session, {"status": "completed", "agent_message": before + label + observation}
    )
    assert (reason is None) is accepted
    if reason is not None:
        assert label.removesuffix(":") in reason
        assert "続く箇条書き" in reason
        inline = reason.split("「", 1)[1].split("」", 1)[0]
        multiline = reason.split("複数行なら「", 1)[1].split("」", 1)[0] + "\n- 観測"
        for example in (inline, multiline):
            submission = before + example.replace("欄名", label[:-1]).replace("観測", "最小14px")
            assert result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": submission}) is None


@pytest.mark.parametrize(
    ("comparison", "accepted"),
    [
        ("確認済み\n- 一覧と設定の比較\n- 外見: 共通の余白", True),
        ("確認済み\n- 一覧と設定の比較\n  外見: 共通の余白", True),
        ("確認済み\n- 一覧と設定の比較\n- 外見: なし", False),
        ("確認済み\n- 外見: 共通の余白", False),
        ("確認済み\n- 確認済み\n- 外見: 共通の余白", False),
        ("確認済み\n- 一覧と設定の比較\n- 外見: 確認済み", False),
    ],
)
def test_ui_ux_comparison_accepts_appearance_on_a_separate_line(comparison: str, accepted: bool) -> None:
    session = _ui_ux_session()
    message = _ui_ux_message(comparison)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})
    assert (reason is None) is accepted
    if reason is not None:
        assert "類例の比較の外見" in reason
        inline = reason.split("比較の後に「", 1)[1].split("」", 1)[0].replace("観測", "余白を照合")
        multiline = reason.split("同じ欄の次の行に「", 1)[1].split("」", 1)[0].replace("観測", "余白を照合")
        for examples in (f"確認済み | 一覧と設定の比較{inline}", f"確認済み\n- 一覧と設定の比較\n{multiline}"):
            assert (
                result_contract.invalid_result_reason(
                    session, {"status": "completed", "agent_message": _ui_ux_message(examples)}
                )
                is None
            )


@pytest.mark.parametrize("status", ["未確認", "未検証", "未実施", "未調査", "比較なし", "該当なし"])
def test_unconfirmed_ui_ux_status_alone_is_not_evidence(status: str) -> None:
    session = _ui_ux_session()
    message = _ui_ux_message(status)
    reason = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message})
    assert reason is not None and "類例の比較" in reason


@pytest.mark.parametrize("decision", ["要", "不要", "未定", "", "不要だと思う"])
@pytest.mark.parametrize("missing", [None, "対象", "根拠", "理由"])
def test_external_review_inquiry_is_a_result_not_a_posting_verdict(decision: str, missing: str | None) -> None:
    session = _role_session("external-write-review.subagent.md")
    lines = [
        f"再レビュー: {decision}",
        "対象: 機能変更の説明",
        "根拠: 差し替え後の文面と検証ログ",
        "理由: 事実の主張が変わった",
    ]
    message = "\n".join(line for line in lines if missing is None or not line.startswith(f"{missing}:"))
    result = {"status": "completed", "agent_message": message}
    session.result_contract_recovery_consumed = True
    assert not result_contract.hold_invalid_result(session, result)
    valid = decision in {"要", "不要"} and missing is None
    assert result["status"] == ("completed" if valid else "failed")
    assert result["agent_message"] == message
    assert "未解決の指摘数: 0" not in result["agent_message"]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("計画作成完了", "計画作成完了"),
        ("計画作成完了: /plans/a.md", "計画作成完了"),
        ("統合準備完了：47ac5a8", "統合準備完了"),
        ("統合準備完了済み", None),
        ("報告: /reports/a.json", None),
    ],
)
def test_leading_head_reads_heading_followed_by_value(line: str, expected: str | None) -> None:
    """応答待ちの判定は、見出しの後にコロンと値を続けた1行目も同じ見出しとして読む。  pyfltr: allow-comment"""
    document = task_documents.find_role_document(launch_prompts.PLUGIN_ROOT, "exec.subagent.md")
    heads = result_contract.declared_result_heads(document)
    assert result_contract.leading_head(line, heads) == expected
