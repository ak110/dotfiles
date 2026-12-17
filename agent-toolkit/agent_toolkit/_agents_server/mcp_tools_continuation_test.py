"""mcp_toolsのcontinuationの契約を検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import datetime
import json
import pathlib
import shutil
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import (
    launch_requests,
    mcp_tools,
    plugin_root,
    progress_history,
    session_handoff,
    state,
    wait_output,
)
from agent_toolkit._atk import managed_temp, review_table
from agent_toolkit._common import delegated_session, plugin_root_leases
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._review import review_table_format
from agent_toolkit._testing.agents_server_mcp_tools_support import _start_exec_review_session, _write_review_plan
from agent_toolkit._testing.agents_server_support import (
    _complete,
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
    _without_root,
)
from agent_toolkit._testing.git_repository import commit_all, init_repository
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_new_request_and_handoff_preserve_required_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _write_review_plan(tmp_path)
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        conversation = tmp_path / "conversation.md"
        conversation.write_text("外部の会話抽出が返した記録\n", encoding="utf-8")
        record = tmp_path / "record.jsonl"
        record.write_text("{}\n", encoding="utf-8")

        def extract_context(source: state.SessionResumeState, **_kwargs: Any) -> str:
            # 外部CLIの会話抽出だけを代替し、保持情報からの引き継ぎ本文生成は実処理を使う。
            return session_handoff.compose_prompt(source, conversation, (record,))

        monkeypatch.setattr(session_handoff, "prepare_prompt", extract_context)
        started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path="exec-review",
            extra_params=_observed_input_params("exec-review.subagent.md", tmp_path),
        )
        await mcp_tools.send_message(started["session_id"], "追加要求: 新しい文書の差分も確認する")
        assert "新しい文書の差分" in backend.prompts[-1]
        for _ in range(2):
            await mcp_tools.send_message(started["session_id"], "現在の作業を続行する")
        assert backend.send_calls == 3
        document = launch_requests.resolve_task_document_path("exec-review")
        with pytest.raises(ValueError, match="役割文書が全文再掲"):
            await mcp_tools.send_message(started["session_id"], document.read_text(encoding="utf-8"))
        assert backend.send_calls == 3
        _complete(manager.sessions[started["session_id"]])
        successor = await mcp_tools.start(handoff_from=started["session_id"])
        received = manager.sessions[successor["session_id"]].prompt
        root = managed_temp.temp_root_path()
        previous_prompt = manager.sessions[started["session_id"]].prompt
        previous_contract = delegated_session.prompt_own_contract_path(previous_prompt, root)
        successor_contract = delegated_session.prompt_own_contract_path(received, root)
        assert previous_contract is not None and successor_contract is not None and previous_contract != successor_contract
        assert successor_contract.read_bytes() == previous_contract.read_bytes()
        assert str(previous_contract) not in received
        assert "レビュー基準: 計画" in received
        assert "追加要求: 新しい文書の差分も確認する" in received
        await mcp_tools.send_message(successor["session_id"], instruction="再レビューせよ", extra_params={"round": "2"})
        assert delivery_payload(backend.prompts[-1]) == "再レビューせよ\nround: 2"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["計画作成完了", "結果の行\n" * 400])
async def test_send_message_tool_returns_previous_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, body: str
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message=body)
        manager.sessions[session.session_id] = session

        response = await mcp_tools.send_message(session.session_id, "実装開始")

        assert _without_root(response) == {
            "delivery": "reply_started",
            "label": "",
            "previous_result": {"status": "completed", "agent_message": body},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "referred"), [("計画作成完了", False), ("結果の行\n" * 400, True)])
async def test_send_message_path_option_refers_only_long_previous_result_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, body: str, referred: bool
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        monkeypatch.setattr(manager, "launcher_session_id", lambda: "launcher-conversation")
        session = state.SessionState("thread-path", str(tmp_path), engine="codex")
        _complete(session, message=body)
        manager.sessions[session.session_id] = session

        response = await mcp_tools.send_message(session.session_id, "実装開始", previous_result_body="path")

    previous = response["previous_result"]
    assert previous["status"] == "completed"
    if not referred:
        assert previous == {"status": "completed", "agent_message": body}
        return
    assert "agent_message" not in previous
    path = pathlib.Path(previous["agent_message_path"])
    assert path.parent == managed_temp.resolve_session_temp("launcher-conversation") / "agents-wait"
    assert path.read_text(encoding="utf-8") == body


@pytest.mark.asyncio
async def test_send_message_path_option_keeps_body_when_saving_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    body = "結果の行\n" * 400

    def fail(*_args: object) -> pathlib.Path:
        raise OSError("書込不可")

    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        monkeypatch.setattr(wait_output.BodyFileWriter, "write", fail)
        session = state.SessionState("thread-unsaved", str(tmp_path), engine="codex")
        _complete(session, message=body)
        manager.sessions[session.session_id] = session

        response = await mcp_tools.send_message(session.session_id, "実装開始", previous_result_body="path")

    assert response["previous_result"] == {"status": "completed", "agent_message": body}


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_order", [False, True])
async def test_followup_updates_only_explicit_contract_changes_after_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, reverse_order: bool
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        tasks = "- 担当A: 書式確認\n- 担当B: 内容確認"
        request = f"## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n{tasks}\n\n## 守る制約\n\n- 公開しない。"
        started = await mcp_tools.start(str(tmp_path), prompt=request, mode="explore")
        session_id = started["session_id"]
        contract = delegated_session.prompt_own_contract_path(
            manager.sessions[session_id].prompt, managed_temp.temp_root_path()
        )
        assert contract is not None
        before = contract.read_text(encoding="utf-8")
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, "prompt": "進捗を教えて"})
        assert contract.read_text(encoding="utf-8") == before
        assert delivery_payload(backend.prompts[-1]) == "進捗を教えて"

        _complete(manager.sessions[session_id])
        edits = [("担当A", "担当B"), ("担当B", "担当C")]
        prompt = "担当Aを担当Bへ、担当Bを担当Cへ訂正する。"
        await mcp_tools.mcp.call_tool(
            "send_message",
            {"session_id": session_id, "prompt": prompt, "contract_changes": dict(edits[::-1] if reverse_order else edits)},
        )
        delivered = delivery_payload(backend.prompts[-1])
        assert prompt in delivered and 'kind="work-contract-update"' in delivered
        assert "目的も含めて自分で書き換えてください" in delivered
        body = contract.read_text(encoding="utf-8")
        assert body.endswith(request.replace("担当B", "担当C").replace("担当A", "担当B") + "\n")
        assert prompt not in body and "進捗を教えて" not in body


@pytest.mark.asyncio
async def test_followup_contract_update_covers_rewritten_preamble_missing_headings_and_ambiguous_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        request = "## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n- 担当A: 書式確認\n\n## 守る制約\n\n- 公開しない。"
        started = await mcp_tools.start(str(tmp_path), prompt=request, mode="explore")
        session_id = started["session_id"]
        contract = delegated_session.prompt_own_contract_path(
            manager.sessions[session_id].prompt, managed_temp.temp_root_path()
        )
        assert contract is not None
        custom_preamble = "# 担当の作業契約\n\n独自の冒頭メモ。\n\n"
        contract.write_text(f"{custom_preamble}{request}\n", encoding="utf-8")
        _complete(manager.sessions[session_id])

        result = await mcp_tools.mcp.call_tool(
            "send_message",
            {
                "session_id": session_id,
                "prompt": "新しい依頼へ切り替える。",
                "contract_changes": {"": "- 担当B: 内容確認"},
            },
        )
        assert isinstance(result, CallToolResult) and not result.is_error
        assert not (result.structured_content or {}).get("warnings")
        body = contract.read_text(encoding="utf-8")
        assert body.startswith(custom_preamble)
        assert "- 担当B: 内容確認" in body and "配送結果が不明な変更" not in body
        assert "目的も含めて自分で書き換えてください" in delivery_payload(backend.prompts[-1])

        contract.write_text("# 見出しが欠けた契約\n\n## 目的\n\n原稿を整える。\n", encoding="utf-8")
        _complete(manager.sessions[session_id])
        missing = await mcp_tools.mcp.call_tool(
            "send_message",
            {"session_id": session_id, "prompt": "目的を更新する。", "contract_changes": {"": "- 追加"}},
        )
        assert isinstance(missing, CallToolResult) and not missing.is_error
        assert (missing.structured_content or {}).get("warnings")
        assert "目的も含めて自分で書き換えてください" in delivery_payload(backend.prompts[-1])

        contract.write_text(f"# 担当の作業契約\n\n独自の冒頭。\n\n{request}\n", encoding="utf-8")
        from agent_toolkit._agents_server import subagent_contract  # noqa: PLC0415

        warning = subagent_contract.apply_followup(
            session_id,
            {"": "- 配送不明の追加"},
            "reply_ambiguous",
            manager.sessions[session_id].prompt,
        )
        assert warning is None
        ambiguous_body = contract.read_text(encoding="utf-8")
        assert "独自の冒頭。" in ambiguous_body
        assert "この追送を受け取っていれば3つの見出しの中へ反映してこの欄から消し" in ambiguous_body
        assert "- '' → '- 配送不明の追加'" in ambiguous_body


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", [None, "前任の保存を引き取って続ける。"])
async def test_handoff_successor_contract_accepts_contract_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, instruction: str | None
) -> None:
    """`handoff_from`の後任と後任の後任へ送る作業契約の変更が、警告なしに後任の契約へ反映される。

    追加の指示つきの後任では、指示が作業契約の通知より後ろにあると通知を読めず「作業契約を更新できない」と警告した。
    pyfltr: allow-comment
    """
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        monkeypatch.setattr(session_handoff, "prepare_prompt", lambda source, **_kwargs: "前任の会話の抽出\n")
        request = "## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n- 担当A: 書式確認\n\n## 守る制約\n\n- 公開しない。"
        started = await mcp_tools.start(str(tmp_path), prompt=request, mode="explore")
        current = started["session_id"]
        root = managed_temp.temp_root_path()
        for generation in ("担当B", "担当C"):
            _complete(manager.sessions[current])
            successor = await mcp_tools.start(handoff_from=current, prompt=instruction)
            current = successor["session_id"]
            received = manager.sessions[current].prompt
            if instruction is not None:
                assert instruction in received
            contract = delegated_session.prompt_own_contract_path(received, root)
            assert contract is not None
            _complete(manager.sessions[current])
            previous = "担当A" if generation == "担当B" else "担当B"
            result = await mcp_tools.mcp.call_tool(
                "send_message",
                {
                    "session_id": current,
                    "prompt": f"{previous}を{generation}へ訂正する。",
                    "contract_changes": {previous: generation},
                },
            )
            assert isinstance(result, CallToolResult) and not result.is_error
            assert not (result.structured_content or {}).get("warnings"), result
            assert 'kind="work-contract-update"' in delivery_payload(backend.prompts[-1])
            assert f"- {generation}: 書式確認" in contract.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_unclassified_contract_can_be_read_before_first_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    request = "原稿を読み、体裁を確かめる。外に公開しない。"

    class FirstTurn:
        async def start_explore(self, prompt: str, _cwd: str, **_options: object) -> dict[str, str]:
            path = delegated_session.prompt_own_contract_path(prompt, managed_temp.temp_root_path())
            assert path is not None
            assert all(heading in path.read_text(encoding="utf-8") for heading in ("目的", "完遂事項", "守る制約"))
            assert path.with_name("startup-request.md").read_text(encoding="utf-8") == request + "\n"
            return {"session_id": "first-turn", "status": "running", "label": "書式の確認"}

    monkeypatch.setattr(mcp_tools, "_MANAGER", FirstTurn())
    result = await mcp_tools.start(str(tmp_path), mode="explore", prompt=request)
    assert result["session_id"] == "first-turn"


@pytest.mark.asyncio
async def test_followup_rejects_extra_lines_before_delivery(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session = manager.sessions[started["session_id"]]
    count = len(backend.prompts)
    try:
        for extra in ("検証結果: 成功", "担当別の根拠を説明します", "レビュー基準: 計画"):
            with pytest.raises(ToolError, match="入力|行") as raised:
                await mcp_tools.mcp.call_tool(
                    "send_message",
                    {
                        "session_id": session.session_id,
                        "prompt": "再レビューせよ\nround: 2\n" + extra,
                    },
                )
            assert extra.partition(": ")[0] in str(raised.value)
            assert "最小の再実行形" in str(raised.value)
            assert len(backend.prompts) == count
            assert not session.followup_prompts
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_named_continuation_delivers_supplement_once_without_using_it_as_input(monkeypatch, tmp_path):
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session_id = started["session_id"]
    count = backend.send_calls
    named = {"session_id": session_id, "instruction": "再レビューせよ"}
    extra = "依頼元からの詳しい説明\n" * 60 + "レビュー基準: WI"
    try:
        rejected = (
            ({"session_id": session_id, "supplement": extra}, "supplement"),
            ({"session_id": session_id, "message": "自由文", "supplement": extra}, "supplement"),
            ({**named, "supplement": extra}, "必須欠落"),
            ({**named, "extra_params": {"round": "2", "未宣言": "値"}, "supplement": extra}, "宣言外"),
            (
                {**named, "extra_params": {"round": "2", "rewrite_map": str(tmp_path / "absent")}, "supplement": extra},
                "パス入力",
            ),
        )
        for args, reason in rejected:
            with pytest.raises(ToolError, match=reason):
                await mcp_tools.mcp.call_tool("send_message", args)
            assert backend.send_calls == count
        await mcp_tools.mcp.call_tool(
            "send_message",
            {**named, "extra_params": {"round": "2"}, "supplement": extra},
        )
        assert backend.send_calls == count + 1
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 2\n\n## 補足\n\n{extra}"
        assert manager.sessions[session_id].followup_prompts[-1].endswith(extra)
        freeform = "レビュー基準: WI\nこの入力で確認してください。"
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, "prompt": freeform})
        assert backend.send_calls == count + 2
        assert delivery_payload(backend.prompts[-1]) == freeform
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_continuation_input_errors_return_reason_and_next_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session_id = started["session_id"]
    count = len(backend.prompts)
    freeform: dict[str, str] = {}
    forms: list[dict[str, Any]] = []
    cases = [
        ("send_message", {"session_id": session_id, "prompt": "続行する", "instruction": "再レビューせよ"}, "排他的"),
        ("send_message", {"session_id": session_id}, "排他的"),
        ("send_message", {"session_id": session_id, "message": "続行する", "instruction": "再レビューせよ"}, "排他的"),
        ("send_message", {"session_id": session_id, "message": "続行する", "prompt": "続行する"}, "別名"),
        ("send_message", {"session_id": session_id, "prompt": "続行する", "extra_params": {}}, "排他的"),
        ("send_message", {"session_id": session_id, "instruction": "宣言されていない指示"}, "宣言された継続指示ではありません"),
        ("send_message", {"session_id": session_id, "prompt": "   "}, "prompt must be a non-empty string"),
        ("send_message", {"session_id": "", "prompt": "続行する"}, "invalid session_id"),
        ("kill", {"session_id": ""}, "invalid session_id"),
    ]
    try:
        for tool, arguments, reason in cases:
            with pytest.raises(ToolError) as raised:
                await mcp_tools.mcp.call_tool(tool, arguments)
            message = str(raised.value)
            assert reason in message, (tool, arguments, message)
            assert NEXT_ACTION_PREFIX in message, (tool, arguments, message)
            assert len(backend.prompts) == count
            assert not manager.sessions[session_id].followup_prompts
            if reason in {"排他的", "宣言された継続指示ではありません"}:
                freeform, _ = json.JSONDecoder().raw_decode(message.split("自由文の再実行形: ", 1)[1])
                forms = json.loads(message.split("定型指示の最小の再実行形: ", 1)[1])
                assert freeform == {"prompt": "<今回の指示と新しい入力>"}
                assert {"instruction": "再レビューせよ", "extra_params": {"round": "<round>"}} in forms
        assert freeform and forms
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, **freeform})
        assert "<今回の指示と新しい入力>" in backend.prompts[-1]
        retry = next(item for item in forms if item["instruction"] == "再レビューせよ")
        retry["extra_params"]["round"] = "2"
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, **retry})
        assert "再レビューせよ\nround: 2" in backend.prompts[-1]
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, "message": "別名で続行する"})
        assert "別名で続行する" in backend.prompts[-1]
    finally:
        await manager.close()


@pytest.mark.parametrize("rereview", [False, True])
@pytest.mark.asyncio
async def test_exec_review_start_delivers_verification_return_without_handoff_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, rereview: bool
) -> None:
    _write_review_plan(tmp_path)
    _recording_candidates(monkeypatch)
    init_repository(tmp_path)
    target_head = commit_all(tmp_path, "実行レビュー対象")
    return_path = tmp_path / "実装の返却.md"
    return_path.write_text(f"検証結果: {target_head} 終了0\n", encoding="utf-8")
    params = {
        **_observed_input_params("exec-review.subagent.md", tmp_path),
        "対象HEAD": target_head,
        "検証結果の返却原本": str(return_path),
    }
    if rereview:
        params.update({"レビュー種別": "引き継ぎ再レビュー", "round": "2", "前回確認版": str(tmp_path / "previous.md")})
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await mcp_tools.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        prompt = manager.sessions[started["session_id"]].prompt
        assert f"対象HEAD: {target_head}" in prompt
        assert f"検証結果の返却原本: {return_path}" in prompt
        assert return_path.read_text(encoding="utf-8").strip() not in prompt
        assert not (tmp_path / "handoff.md").exists()


@pytest.mark.asyncio
async def test_exec_review_short_target_head_is_replaced_on_start_and_rereview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _write_review_plan(tmp_path)
    init_repository(tmp_path)
    first = commit_all(tmp_path, "初回")
    second = commit_all(tmp_path, "修正")
    _recording_candidates(monkeypatch)
    params = _observed_input_params("exec-review.subagent.md", tmp_path)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        before = len(backend.start_calls)
        with pytest.raises(ToolError, match="git rev-parse 0000000"):
            await mcp_tools.mcp.call_tool(
                "start",
                {"cwd": str(tmp_path), "subagent_md_path": "exec-review", "extra_params": {**params, "対象HEAD": "0000000"}},
            )
        assert len(backend.start_calls) == before
        started = await mcp_tools.start(
            str(tmp_path), subagent_md_path="exec-review", extra_params={**params, "対象HEAD": first[:9]}
        )
        session = manager.sessions[started["session_id"]]
        assert f"対象HEAD: {first}" in session.prompt
        assert any(first[:9] in item["message"] and first in item["message"] for item in started["warnings"])
        await mcp_tools.send_message(
            started["session_id"], instruction="再レビューせよ", extra_params={"round": "2", "対象HEAD": second[:9]}
        )
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 2\n対象HEAD: {second}"
        await mcp_tools.send_message(started["session_id"], f"再レビューせよ\nround: 3\n対象HEAD: {second[:9]}")
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 3\n対象HEAD: {second}"
        rounds, _, _ = progress_history.review_requests(
            first, "1", [delivery_payload(prompt) for prompt in backend.prompts[-2:]]
        )
        assert rounds == {first: {"1"}, second: {"2", "3"}}


@pytest.mark.asyncio
async def test_followup_preserves_required_and_updated_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    contract = tmp_path / "更新 契約.yaml"
    contract.write_text("clauses: []\n", encoding="utf-8")
    try:
        for round_number in ("2", "3"):
            contract.write_text(f"round: {round_number}\n", encoding="utf-8")
            await mcp_tools.mcp.call_tool(
                "send_message",
                {
                    "session_id": started["session_id"],
                    "instruction": "再レビューせよ",
                    "extra_params": {"round": round_number, "review_contract": str(contract)},
                },
            )
            assert f"round: {round_number}" in backend.prompts[-1]
            assert str(contract) in backend.prompts[-1]
        await mcp_tools.send_message(started["session_id"], "再レビューせよ\nround: 4")
        assert "round: 4" in backend.prompts[-1]
        await mcp_tools.send_message(
            started["session_id"], instruction="再レビューせよ", extra_params={"round": "5", "rewrite_map": str(contract)}
        )
        assert f"rewrite_map: {contract}" in backend.prompts[-1]
        direct_contract = "目的: 必要な入力を保持する\n\n対象: 現在の差分"
        await mcp_tools.send_message(
            started["session_id"],
            instruction="再レビューせよ",
            extra_params={"round": "6", "review_contract": direct_contract},
        )
        expected = "再レビューせよ\nround: 6\nreview_contract:\n  目的: 必要な入力を保持する\n  \n  対象: 現在の差分"
        assert delivery_payload(backend.prompts[-1]) == expected
        await mcp_tools.send_message(started["session_id"], expected.replace("round: 6", "round: 7"))
        assert delivery_payload(backend.prompts[-1]) == expected.replace("round: 6", "round: 7")
        return_paths = []
        init_repository(tmp_path)
        target_head = commit_all(tmp_path, "再レビュー対象")
        for name in ("修正の返却.md", "別計画の返却.md"):
            path = tmp_path / name
            path.write_text(f"検証結果: {target_head} 終了0\n", encoding="utf-8")
            return_paths.append(str(path))
        references = json.dumps(return_paths, ensure_ascii=False)
        await mcp_tools.send_message(
            started["session_id"],
            instruction="再レビューせよ",
            extra_params={"round": "8", "対象HEAD": target_head, "検証結果の返却原本": references},
        )
        payload = delivery_payload(backend.prompts[-1])
        assert f"対象HEAD: {target_head}" in payload
        assert f"検証結果の返却原本: {references}" in payload
        await mcp_tools.send_message(started["session_id"], instruction="再レビューせよ", extra_params={"round": "9"})
        assert delivery_payload(backend.prompts[-1]) == "再レビューせよ\nround: 9"
        assert not (tmp_path / "handoff.md").exists()
        before = backend.send_calls
        for params in (
            {},
            {"round": "8", "rewrite_map": str(contract) + " 説明"},
            {"round": "8", "review_contract": str(contract) + " 説明"},
            {"round": "8", "対象HEAD": target_head, "検証結果の返却原本": "relative.md"},
            {"round": "8", "対象HEAD": target_head, "検証結果の返却原本": str(tmp_path / "missing.md")},
        ):
            with pytest.raises(ToolError):
                await mcp_tools.mcp.call_tool(
                    "send_message",
                    {
                        "session_id": started["session_id"],
                        "instruction": "再レビューせよ",
                        "extra_params": params,
                    },
                )
        assert backend.send_calls == before
    finally:
        await manager.close()


@pytest.mark.parametrize("declaration_state", ["宣言なし", "取得不能", "文書消失"])
@pytest.mark.asyncio
async def test_continuation_recovery_without_readable_declaration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, declaration_state: str
) -> None:
    """宣言の不在と取得失敗を区別し、案内された自由文で同じ担当へ配送できる。"""
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session = manager.sessions[started["session_id"]]
    if declaration_state == "宣言なし":
        monkeypatch.setattr(session, "prompt", "自由文で起動した担当")
    elif declaration_state == "文書消失":
        monkeypatch.setattr(launch_requests.task_documents, "find_task_documents", lambda _text: [])
    else:
        monkeypatch.setattr(launch_requests.task_documents, "read_declaration", lambda _path: "読取失敗の診断")
    count = len(backend.prompts)
    retry: dict[str, str] = {}
    try:
        for args in ({}, {"instruction": "未知の指示"}, {"prompt": "続行", "extra_params": {}}):
            with pytest.raises(ToolError) as raised:
                await mcp_tools.mcp.call_tool("send_message", {"session_id": session.session_id, **args})
            message = str(raised.value)
            assert len(backend.prompts) == count
            assert not session.followup_prompts
            if declaration_state == "宣言なし":
                assert "宣言された定型指示はありません" in message
            else:
                diagnosis = "読取失敗の診断" if declaration_state == "取得不能" else "起動記録の役割文書へ到達できません"
                assert "定型指示は確認できません: " + diagnosis in message
                assert "定型指示はありません" not in message
            retry, _ = json.JSONDecoder().raw_decode(message.split("自由文の再実行形: ", 1)[1])
        assert retry
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session.session_id, **retry})
        assert "<今回の指示と新しい入力>" in backend.prompts[-1]
        assert len(session.followup_prompts) == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "multiple"),
    [
        ("- 扱い: 修正済み\n  検収結果: 2節を元の検収に当て、条件の全分岐が残ることを確かめた\n", False),
        (
            "### 指摘1\n扱い: 修正済み\n検収結果: 2節の分岐を確認\n- 起動と再開の両条件が残る\n"
            "### 指摘2\n扱い: 不採用\n根拠: 原要求の対象外\n",
            False,
        ),
        ("前回指摘: 1件\n扱い: 修正済み\n検収結果: 2節で起動した\n", False),
        ("前回指摘: なし\n差分と直接の影響範囲: 2節の例と、その例を参照する3節を更新\n", False),
        (
            "要求識別子: A\n前回指摘: なし\n差分と直接の影響範囲: 2節の例と、その例を参照する3節を更新\n\n"
            "要求識別子: B\n差分と直接の影響範囲: 2節の再開条件を更新\n### 指摘1\n"
            "扱い: 修正済み\n検収結果: 修正版の2節で起動と再開の両条件を確認し、どちらも到達可\n",
            True,
        ),
        ("前回指摘: なし\n差分と直接の影響範囲: 原稿A・Bを改稿\n", True),
    ],
    ids=[
        "same-line",
        "same-line-with-details",
        "previous-findings-count",
        "no-previous-findings",
        "mixed-requests",
        "missing-identifiers-reach-reviewer",
    ],
)
async def test_wi_policy_review_continues_to_draft_in_same_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, responses: str, multiple: bool
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        materials = {}
        for name in ("方針", "原稿", "要求原本", "指摘の扱い"):
            path = tmp_path / f"{name}.md"
            path.write_text(f"# {name}\n", encoding="utf-8")
            materials[name] = str(path)
        draft_paths = [pathlib.Path(materials["原稿"])]
        if multiple:
            draft_paths = [tmp_path / f"{name}.md" for name in ("A", "B")]
            for path in draft_paths:
                path.write_text(f"# 原稿 {path.stem}\n", encoding="utf-8")
            draft_table = tmp_path / "原稿.json"
            draft_table.write_text(
                json.dumps([{"要求識別子": path.stem, "原稿": str(path)} for path in draft_paths], ensure_ascii=False),
                encoding="utf-8",
            )
            materials["原稿"] = str(draft_table)
        common = {key: materials[key] for key in ("要求原本",)}
        started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path="wi-draft-review",
            extra_params={
                **common,
                "確認段階": "方針",
                "方針": materials["方針"],
                "引き継ぎ記録先": str(tmp_path / "handoff.md"),
            },
        )
        assert f"方針: {materials['方針']}" in backend.prompts[0]
        session_id = started["session_id"]
        await mcp_tools.mcp.call_tool(
            "send_message",
            {
                "session_id": session_id,
                "instruction": "本文確認",
                "extra_params": {**common, "原稿": materials["原稿"]},
            },
        )
        assert "本文確認" in backend.prompts[-1]
        assert materials["原稿"] in backend.prompts[-1]
        assert len(manager.sessions) == 1
        assert len(manager.sessions[session_id].followup_prompts) == 1

        for params in ({}, {"指摘の扱い": str(tmp_path / "missing.md")}):
            with pytest.raises(ToolError, match="指摘の扱い"):
                await mcp_tools.mcp.call_tool(
                    "send_message",
                    {"session_id": session_id, "instruction": "再判定せよ", "extra_params": params},
                )
        with pytest.raises(ToolError, match="検収結果が無い"):
            pathlib.Path(materials["指摘の扱い"]).write_text("- 扱い: 修正済み\n  直した箇所: 2節\n", encoding="utf-8")
            await mcp_tools.mcp.call_tool(
                "send_message",
                {
                    "session_id": session_id,
                    "instruction": "再判定せよ",
                    "extra_params": {"指摘の扱い": materials["指摘の扱い"], "原稿": materials["原稿"]},
                },
            )
        assert len(manager.sessions[session_id].followup_prompts) == 1
        for path in draft_paths:
            path.write_text(f"# 改稿した原稿 {path.stem}\n", encoding="utf-8")
        pathlib.Path(materials["指摘の扱い"]).write_text(responses, encoding="utf-8")
        await mcp_tools.mcp.call_tool(
            "send_message",
            {
                "session_id": session_id,
                "instruction": "再判定せよ",
                "extra_params": {"指摘の扱い": materials["指摘の扱い"], "原稿": materials["原稿"]},
            },
        )
        assert "再判定せよ" in backend.prompts[-1]
        assert materials["指摘の扱い"] in backend.prompts[-1]
        assert materials["原稿"] in backend.prompts[-1]
        if multiple:
            table = json.loads(pathlib.Path(materials["原稿"]).read_text(encoding="utf-8"))
            assert [item["要求識別子"] for item in table] == ["A", "B"]
            assert all(pathlib.Path(item["原稿"]).read_text(encoding="utf-8").startswith("# 改稿した原稿") for item in table)
        await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, "prompt": "訂正: 原稿の対象は開発用"})
        assert "訂正: 原稿の対象は開発用" in backend.prompts[-1]
        assert len(manager.sessions[session_id].followup_prompts) == 3


@pytest.mark.parametrize(
    ("role", "instruction", "params"),
    [
        ("exec", "実装開始", {}),
        ("exec", "実装なし", {}),
        ("exec", "レビュー指摘の対応をせよ", {"レビュー指摘管理表": "@table"}),
        ("exec", "レビュー指摘の対応をせよ", {"レビュー指摘管理表": "@tables"}),
        (
            "exec",
            "統合開始",
            {
                "統合区分": "マージなし",
                "実行レビュー済みHEAD": "なし",
                "計画ファイル名一覧": "[]",
                "AWI終了区分": "adopt",
            },
        ),
        ("add-wi", "保存開始", {"要求識別子": "request-1"}),
    ],
)
@pytest.mark.asyncio
async def test_declared_role_continuations_keep_required_inputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    role: str,
    instruction: str,
    params: dict[str, str],
) -> None:
    table = tmp_path / "review.tsv"
    if params.get("レビュー指摘管理表") in ("@table", "@tables"):
        table.write_text("", encoding="utf-8")
        other_table = tmp_path / "別計画の review.tsv"
        other_table.write_text("", encoding="utf-8")
        value = str(table) if params["レビュー指摘管理表"] == "@table" else json.dumps([str(table), str(other_table)])
        params = {**params, "レビュー指摘管理表": value}
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path=role,
            extra_params=_observed_input_params(f"{role}.subagent.md", tmp_path),
        )
        if role == "exec":
            initial_writers = _observed_input_params("exec.subagent.md", tmp_path)["書込担当一覧"]
            assert f"書込担当一覧: {initial_writers}" in backend.prompts[-1]

            writers = json.dumps([*json.loads(initial_writers), started["session_id"]])
            if instruction == "統合開始":
                params = {**params, "書込担当一覧": writers}
                count = len(backend.prompts)
                with pytest.raises(ToolError, match="書込担当一覧"):
                    await mcp_tools.mcp.call_tool(
                        "send_message",
                        {
                            "session_id": started["session_id"],
                            "instruction": instruction,
                            "extra_params": {key: value for key, value in params.items() if key != "書込担当一覧"},
                        },
                    )
                assert len(backend.prompts) == count
        await mcp_tools.mcp.call_tool(
            "send_message",
            {
                "session_id": started["session_id"],
                "instruction": instruction,
                "extra_params": params,
            },
        )
        expected = "\n".join([instruction, *(f"{name}: {value}" for name, value in params.items())])
        assert delivery_payload(backend.prompts[-1]) == expected
        if role == "exec" and instruction == "レビュー指摘の対応をせよ":
            await mcp_tools.mcp.call_tool("send_message", {"session_id": started["session_id"], "prompt": expected})
            assert delivery_payload(backend.prompts[-1]) == expected
            session = manager.sessions[started["session_id"]]
            received = len(backend.prompts)
            history = session.followup_prompts
            missing = str(tmp_path / "存在しない表.tsv")
            for invalid_params in (
                {**params, "レビュー指摘管理表": json.dumps([str(table), missing])},
                {**params, "round": "1"},
            ):
                with pytest.raises(ToolError) as raised:
                    await mcp_tools.mcp.call_tool(
                        "send_message",
                        {"session_id": started["session_id"], "instruction": instruction, "extra_params": invalid_params},
                    )
                assert "最小の再実行形" in str(raised.value)
                assert missing in str(raised.value) if "round" not in invalid_params else "round" in str(raised.value)
                assert len(backend.prompts) == received
                assert session.followup_prompts == history
            for extra in ("検証結果: 成功", "担当別根拠を補足する"):
                with pytest.raises(ToolError) as raised:
                    await mcp_tools.mcp.call_tool(
                        "send_message", {"session_id": started["session_id"], "prompt": expected + "\n" + extra}
                    )
                assert extra.partition(": ")[0] in str(raised.value)
                assert "最小の再実行形" in str(raised.value)
                assert len(backend.prompts) == received
                assert session.followup_prompts == history


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.asyncio
async def test_repair_request_checks_saved_comparison_before_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, repeat: bool
) -> None:
    table = tmp_path / "repair.exec-review.tsv"
    if repeat:
        review_table.add(table, "1", "exec-review", "置換キー", "変更が反映されない", "仕様")
    review_table.add(table, "2" if repeat else "1", "exec-review", "配送順", "確定した訂正が配送不明欄に残る", "仕様")
    base = (
        "採否: 採用\n判定対象: 元の要件・完成条件の未達\n発生条件と頻度: 合成条件で再現、通常は未計測\n"
        "最大の影響: 変更が確定しない\n処置量: 条件分岐1件\n"
        "比較の根拠: 現行の更新と配送履歴を分ける\n同一論点の前回行: なし"
    )
    extra = {"レビュー指摘管理表": str(table)}
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        lane_inputs = _observed_input_params("exec.subagent.md", tmp_path)
        started = await mcp_tools.start(str(tmp_path), subagent_md_path="exec", extra_params=lane_inputs)
        session = manager.sessions[started["session_id"]]
        continuation = {"session_id": started["session_id"], "instruction": "レビュー指摘の対応をせよ", "extra_params": extra}
        recovery = {
            "cwd": str(tmp_path),
            "subagent_md_path": "exec",
            "extra_params": {
                "担当種別": "レビュー修正担当",
                "書込担当一覧": lane_inputs["書込担当一覧"],
                "引き継ぎ記録先": lane_inputs["引き継ぎ記録先"],
                **extra,
            },
        }
        delivery_count = len(backend.prompts)
        for tool, params in (("send_message", continuation), ("start", recovery)):
            with pytest.raises(ToolError, match="修正前の採否"):
                await mcp_tools.mcp.call_tool(tool, params)
        with pytest.raises(ToolError, match="修正前の採否"):
            await mcp_tools.mcp.call_tool(
                "send_message",
                {"session_id": started["session_id"], "prompt": f"レビュー指摘の対応をせよ\nレビュー指摘管理表: {table}"},
            )
        assert len(backend.prompts) == delivery_count
        assert not session.followup_prompts
        notice = f"レビュー結果です。採否を記録してください。\nレビュー指摘管理表: {table}"
        delivered = await mcp_tools.send_message(session_id=started["session_id"], prompt=notice)
        assert delivered["delivery"] in ("reply_started", "steered")
        assert len(backend.prompts) == delivery_count + 1
        assert delivery_payload(backend.prompts[-1]) == notice
        if repeat:
            rows = review_table.read_rows(table)
            repeated = base.replace("同一論点の前回行: なし", "同一論点の前回行: 行1")
            rows[0][3] = review_table_format.issue_with_decision(rows[0][3], base)
            rows[1][3] = review_table_format.issue_with_decision(rows[1][3], repeated)
            table.write_text(
                "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows),
                encoding="utf-8",
            )
            with pytest.raises(ToolError, match="維持:"):
                await mcp_tools.mcp.call_tool("send_message", continuation)
            review_table.record_decision(
                table,
                2,
                repeated + "\n維持: 例外を増やす\n縮小: 確定と更新を分離\n置換: イベント列"
                "\n保つ要求: 既存の依頼を維持\n方式の結論: 縮小",
            )
        else:
            review_table.record_decision(table, 1, base)
        await mcp_tools.mcp.call_tool("send_message", continuation)
        assert str(table) in delivery_payload(backend.prompts[-1])
        await mcp_tools.mcp.call_tool("start", recovery)
        assert str(table) in delivery_payload(backend.prompts[-1])


@pytest.mark.asyncio
async def test_launch_plugin_root_outlives_server_generation_until_expiry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    source = tmp_path / "checkout"
    for name in (".claude-plugin", "skills"):
        shutil.copytree(pathlib.Path(plugin_root.__file__).resolve().parents[2] / name, source / name)
    launch_root = plugin_root.resolve_stable_plugin_root(source, independent=True)
    monkeypatch.setattr(plugin_root, "SERVER_PLUGIN_ROOT", launch_root)
    monkeypatch.setattr(plugin_root_leases.psutil, "process_iter", lambda: [])
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        started = await mcp_tools.start(
            str(worktree), subagent_md_path="exec", extra_params=_observed_input_params("exec.subagent.md", worktree)
        )
        session = manager.sessions[started["session_id"]]
        assert str(launch_root) in session.prompt.splitlines()[0]

        plugin_root.release_stable_plugin_root(launch_root)
        expiry = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=managed_temp.PLUGIN_ROOT_MAX_AGE_SECONDS)
        assert not managed_temp.sweep_managed_temp(now=expiry - datetime.timedelta(hours=1)).deleted
        _complete(session, message="完了")
        response = await mcp_tools.send_message(session.session_id, instruction="統合許可", supplement="承認HEAD: " + "a" * 40)
        assert response["delivery"] in ("reply_started", "steered")
        assert delivery_payload(backend.prompts[-1]).startswith("統合許可")

        assert launch_root.parent in managed_temp.sweep_managed_temp(now=expiry + datetime.timedelta(days=1)).deleted
