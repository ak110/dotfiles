from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import shlex
import shutil
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    launch_requests,
    plugin_root,
    progress_history,
    review_breakage,
    session_handoff,
    state,
    tool_arguments,
    tool_commands,
)
from agent_toolkit._atk import managed_temp, review_table
from agent_toolkit._common import delegated_session, plugin_root_leases
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import agent_calls, manager_conversation
from agent_toolkit._testing.agents_server_mcp_tools_support import _start_exec_review_session
from agent_toolkit._testing.agents_server_support import (
    _complete,
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
)
from agent_toolkit._testing.git_repository import commit_all, init_repository
from agent_toolkit._testing.helpers import delivery_payload
from agent_toolkit._testing.plugin_root_support import forget_own_use

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(autouse=True)
def _no_breakage_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_breakage, "section", lambda *_args, **_kwargs: "")


def _shown_commands(message: str, session_id: str, replaced: dict[str, str]) -> list[dict[str, Any]]:
    parser = argparse.ArgumentParser()
    tool_commands.build_parsers(parser.add_subparsers())
    commands = []
    for text in re.findall(r"`(atk agents send-message '<session_id>'.*?)`", message):
        words = shlex.split(text)
        for placeholder, value in {"<session_id>": session_id, **replaced}.items():
            words = [word.replace(placeholder, value) for word in words]
        assert words[:2] == ["atk", "agents"]
        commands.append(tool_arguments.given(parser.parse_args(words[2:]), tool_arguments.SEND))
    return commands


@pytest.mark.asyncio
async def test_new_request_and_handoff_preserve_required_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        conversation = tmp_path / "conversation.md"
        conversation.write_text("外部の会話抽出が返した記録\n", encoding="utf-8")
        record = tmp_path / "record.jsonl"
        record.write_text("{}\n", encoding="utf-8")

        def extract_context(source: state.SessionResumeState, **_kwargs: Any) -> str:
            return session_handoff.compose_prompt(source, conversation, (record,))

        monkeypatch.setattr(session_handoff, "prepare_prompt", extract_context)
        started = await agent_operations.start(
            str(tmp_path),
            subagent_md_path="exec-review",
            extra_params=_observed_input_params("exec-review.subagent.md", tmp_path),
        )
        await agent_operations.send_message(started["session_id"], "追加要求: 新しい文書の差分も確認する")
        assert "新しい文書の差分" in backend.prompts[-1]
        for _ in range(2):
            await agent_operations.send_message(started["session_id"], "現在の作業を続行する")
        assert backend.send_calls == 3
        _complete(manager.sessions[started["session_id"]])
        successor = await agent_operations.start(handoff_from=started["session_id"])
        received = manager.sessions[successor["session_id"]].prompt
        root = managed_temp.temp_root_path()
        previous_prompt = manager.sessions[started["session_id"]].prompt
        previous_contract = delegated_session.prompt_own_request_path(previous_prompt, root)
        successor_contract = delegated_session.prompt_own_request_path(received, root)
        assert previous_contract is not None and successor_contract is not None and previous_contract != successor_contract
        assert successor_contract.read_bytes() == previous_contract.read_bytes()
        assert str(previous_contract) not in received
        assert "WI記録: 記録なし" in received
        assert "追加要求: 新しい文書の差分も確認する" in received
        await agent_operations.send_message(successor["session_id"], instruction="再レビューせよ", extra_params={"round": "2"})
        assert delivery_payload(backend.prompts[-1]) == "再レビューせよ\nround: 2"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["実装完了", "結果の行\n" * 400])
async def test_send_message_tool_returns_previous_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, body: str
) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        manager_conversation.use(monkeypatch, manager)
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message=body)
        manager.sessions[session.session_id] = session

        response = await agent_operations.send_message(session.session_id, "追加の確認を進めよ")

        assert response == {
            "delivery": "reply_started",
            "label": "",
            "previous_result": {"status": "completed", "agent_message": body},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_order", [False, True])
async def test_followup_updates_only_explicit_contract_changes_after_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, reverse_order: bool
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        tasks = "- 担当A: 書式確認\n- 担当B: 内容確認"
        request = f"## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n{tasks}\n\n## 守る制約\n\n- 公開しない。"
        started = await agent_operations.start(str(tmp_path), prompt=request, mode="explore")
        session_id = started["session_id"]
        contract = delegated_session.prompt_own_request_path(manager.sessions[session_id].prompt, managed_temp.temp_root_path())
        assert contract is not None
        before = contract.read_text(encoding="utf-8")
        await agent_calls.call("send_message", {"session_id": session_id, "prompt": "進捗を教えて"})
        assert contract.read_text(encoding="utf-8") == before
        assert delivery_payload(backend.prompts[-1]) == "進捗を教えて"

        _complete(manager.sessions[session_id])
        edits = [("担当A", "担当B"), ("担当B", "担当C")]
        prompt = "担当Aを担当Bへ、担当Bを担当Cへ訂正する。"
        await agent_calls.call(
            "send_message",
            {"session_id": session_id, "prompt": prompt, "contract_changes": dict(edits[::-1] if reverse_order else edits)},
        )
        delivered = delivery_payload(backend.prompts[-1])
        assert prompt in delivered and 'kind="work-contract-update"' in delivered
        assert "目的も含めて自分で書き換えてください" in delivered
        body = contract.read_text(encoding="utf-8")
        assert body == request.replace("担当B", "担当C").replace("担当A", "担当B") + "\n"
        assert prompt not in body and "進捗を教えて" not in body


@pytest.mark.asyncio
async def test_followup_to_missing_text_warns_and_still_delivers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(str(tmp_path), prompt="原稿を整える。", mode="explore")
        session_id = started["session_id"]
        path = delegated_session.prompt_own_request_path(manager.sessions[session_id].prompt, managed_temp.temp_root_path())
        assert path is not None
        before = path.read_text(encoding="utf-8")
        _complete(manager.sessions[session_id])
        result = await agent_calls.call(
            "send_message",
            {"session_id": session_id, "prompt": "目的を更新する。", "contract_changes": {"依頼にない文": "新しい文"}},
        )
        assert result["warnings"]
        assert "目的も含めて自分で書き換えてください" in delivery_payload(backend.prompts[-1])
        assert path.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", [None, "前任の保存を引き取って続ける。"])
async def test_handoff_successor_contract_accepts_contract_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, instruction: str | None
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        monkeypatch.setattr(session_handoff, "prepare_prompt", lambda source, **_kwargs: "前任の会話の抽出\n")
        request = "## 目的\n\n原稿を整える。\n\n## 完遂事項\n\n- 担当A: 書式確認\n\n## 守る制約\n\n- 公開しない。"
        started = await agent_operations.start(str(tmp_path), prompt=request, mode="explore")
        current = started["session_id"]
        root = managed_temp.temp_root_path()
        for generation in ("担当B", "担当C"):
            _complete(manager.sessions[current])
            successor = await agent_operations.start(handoff_from=current, prompt=instruction)
            current = successor["session_id"]
            received = manager.sessions[current].prompt
            if instruction is not None:
                assert instruction in received
            contract = delegated_session.prompt_own_request_path(received, root)
            assert contract is not None
            _complete(manager.sessions[current])
            previous = "担当A" if generation == "担当B" else "担当B"
            result = await agent_calls.call(
                "send_message",
                {
                    "session_id": current,
                    "prompt": f"{previous}を{generation}へ訂正する。",
                    "contract_changes": {previous: generation},
                },
            )
            assert "warnings" not in result, result
            assert 'kind="work-contract-update"' in delivery_payload(backend.prompts[-1])
            assert f"- {generation}: 書式確認" in contract.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_startup_request_can_be_read_before_first_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    request = "原稿を読み、体裁を確かめる。外に公開しない。"

    class FirstTurn:
        async def start(self, _model_type: str, prompt: str, _cwd: str, **_options: object) -> dict[str, str]:
            path = delegated_session.prompt_own_request_path(prompt, managed_temp.temp_root_path())
            assert path is not None
            assert path.read_text(encoding="utf-8") == request + "\n"
            return {"session_id": "first-turn", "status": "running", "label": "書式の確認"}

    manager_conversation.use(monkeypatch, FirstTurn())
    result = await agent_operations.start(str(tmp_path), mode="explore", prompt=request)
    assert result["session_id"] == "first-turn"


@pytest.mark.asyncio
async def test_followup_delivers_extra_lines_after_a_named_instruction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session = manager.sessions[started["session_id"]]
    try:
        for body in (
            "再レビューせよ\nround: 2\n検証結果: 成功",
            "再レビューせよ\nround: 2\n担当別の根拠を説明します\n理由: 前提が変わった",
            "再レビューせよ\n今回は2回目。",
        ):
            await agent_calls.call("send_message", {"session_id": session.session_id, "prompt": body})
            delivered = backend.prompts[-1]
            assert all(line in delivered.splitlines() for line in body.splitlines())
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
            ({**named, "supplement": extra}, "入力がありません: round"),
            (
                {**named, "extra_params": {"round": "2", "rewrite_map": str(tmp_path / "absent")}, "supplement": extra},
                "rewrite_map: 通常ファイルを参照できない",
            ),
        )
        for args, reason in rejected:
            with pytest.raises(agent_calls.Refused, match=reason):
                await agent_calls.call("send_message", args)
            assert backend.send_calls == count
        await agent_calls.call(
            "send_message",
            {**named, "extra_params": {"round": "2"}, "supplement": extra},
        )
        assert backend.send_calls == count + 1
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 2\n\n## 補足\n\n{extra}"
        assert manager.sessions[session_id].followup_prompts[-1].endswith(extra)
        await agent_calls.call("send_message", {**named, "params": {"round": 2, "未宣言": "値"}, "prompt": extra})
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 2\n未宣言: 値\n\n## 補足\n\n{extra}"
        count += 1
        freeform = "レビュー基準: WI\nこの入力で確認してください。"
        await agent_calls.call("send_message", {"session_id": session_id, "prompt": freeform})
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
    shown: list[dict[str, Any]] = []
    replaced = {"<今回の指示と新しい入力>": "原稿の「結論」を\n'短く'直す", "<round>": "2"}
    cases = [
        ("send_message", {"session_id": session_id}, "どちらかが必要"),
        ("send_message", {"session_id": session_id, "prompt": "続行する", "instruction": "再レビューせよ"}, "入力がありません"),
        (
            "send_message",
            {"session_id": session_id, "instruction": "再レビューせよ", "params": {"round": ""}},
            "入力がありません",
        ),
        ("send_message", {"session_id": session_id, "instruction": "宣言されていない指示"}, "宣言された継続指示ではありません"),
        ("send_message", {"session_id": session_id, "prompt": "   "}, "prompt must be a non-empty string"),
        ("send_message", {"session_id": "", "prompt": "続行する"}, "unknown session"),
        ("kill", {"session_id": ""}, "unknown session"),
    ]
    try:
        for tool, arguments, reason in cases:
            with pytest.raises(agent_calls.Refused) as raised:
                await agent_calls.call(tool, arguments)
            message = str(raised.value)
            assert reason in message, (tool, arguments, message)
            assert NEXT_ACTION_PREFIX in message, (tool, arguments, message)
            assert len(backend.prompts) == count
            assert not manager.sessions[session_id].followup_prompts
            if reason in {"どちらかが必要", "宣言された継続指示ではありません"}:
                shown = _shown_commands(message, session_id, replaced)
            elif reason == "入力がありません":
                [retry] = _shown_commands(message, session_id, replaced)
                assert retry["params"] == {"round": "2"}
        freeform, *forms = shown
        await agent_calls.call("send_message", freeform)
        assert len(backend.prompts) == count + 1
        assert delivery_payload(backend.prompts[-1]) == replaced["<今回の指示と新しい入力>"]
        await agent_calls.call("send_message", next(item for item in forms if item["instruction"] == "再レビューせよ"))
        assert len(backend.prompts) == count + 2
        assert delivery_payload(backend.prompts[-1]) == "再レビューせよ\nround: 2"
        await agent_calls.call("send_message", {"session_id": session_id, "message": "別名で続行する"})
        assert "別名で続行する" in backend.prompts[-1]
    finally:
        await manager.close()


@pytest.mark.parametrize("rereview", [False, True])
@pytest.mark.asyncio
async def test_exec_review_start_delivers_verification_return_without_handoff_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, rereview: bool
) -> None:
    _recording_candidates(monkeypatch)
    init_repository(tmp_path)
    target_head = commit_all(tmp_path, "実行レビュー対象")
    return_path = tmp_path / "実装の返却.md"
    return_path.write_text(f"検証結果: {target_head} 終了0\n", encoding="utf-8")
    params = {
        **_observed_input_params("exec-review.subagent.md", tmp_path),
        "対象HEAD": target_head,
        "検証結果のファイル": str(return_path),
    }
    if rereview:
        params.update({"レビュー種別": "引き継ぎ再レビュー", "round": "2", "前回確認版": str(tmp_path / "previous.md")})
    async with _manager_with_fake("codex") as (manager, _):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(str(tmp_path), subagent_md_path="exec-review", extra_params=params)
        prompt = manager.sessions[started["session_id"]].prompt
        assert f"対象HEAD: {target_head}" in prompt
        assert f"検証結果のファイル: {return_path}" in prompt
        assert return_path.read_text(encoding="utf-8").strip() not in prompt
        assert not (tmp_path / "handoff.md").exists()


@pytest.mark.asyncio
async def test_exec_review_short_target_head_is_replaced_on_start_and_rereview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    init_repository(tmp_path)
    first = commit_all(tmp_path, "初回")
    second = commit_all(tmp_path, "修正")
    _recording_candidates(monkeypatch)
    params = _observed_input_params("exec-review.subagent.md", tmp_path)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        before = len(backend.start_calls)
        with pytest.raises(agent_calls.Refused, match="git rev-parse 0000000"):
            await agent_calls.call(
                "start",
                {"cwd": str(tmp_path), "subagent_md_path": "exec-review", "extra_params": {**params, "対象HEAD": "0000000"}},
            )
        assert len(backend.start_calls) == before
        started = await agent_operations.start(
            str(tmp_path), subagent_md_path="exec-review", extra_params={**params, "対象HEAD": first[:9]}
        )
        session = manager.sessions[started["session_id"]]
        assert f"対象HEAD: {first}" in session.prompt
        assert any(first[:9] in item["message"] and first in item["message"] for item in started["warnings"])
        await agent_operations.send_message(
            started["session_id"], instruction="再レビューせよ", extra_params={"round": "2", "対象HEAD": second[:9]}
        )
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 2\n対象HEAD: {second}"
        await agent_operations.send_message(started["session_id"], f"再レビューせよ\nround: 3\n対象HEAD: {second[:9]}")
        assert delivery_payload(backend.prompts[-1]) == f"再レビューせよ\nround: 3\n対象HEAD: {second}"
        requests = progress_history.review_requests(first, "1", [delivery_payload(prompt) for prompt in backend.prompts[-2:]])
        assert requests == [(first, "1"), (second, "2"), (second, "3")]


@pytest.mark.asyncio
async def test_followup_preserves_required_and_updated_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    contract = tmp_path / "更新 契約.yaml"
    contract.write_text("clauses: []\n", encoding="utf-8")
    try:
        for round_number in ("2", "3"):
            contract.write_text(f"round: {round_number}\n", encoding="utf-8")
            await agent_calls.call(
                "send_message",
                {
                    "session_id": started["session_id"],
                    "instruction": "再レビューせよ",
                    "extra_params": {"round": round_number, "WI記録": str(contract)},
                },
            )
            assert f"round: {round_number}" in backend.prompts[-1]
            assert str(contract) in backend.prompts[-1]
        await agent_operations.send_message(started["session_id"], "再レビューせよ\nround: 4")
        assert "round: 4" in backend.prompts[-1]
        await agent_operations.send_message(
            started["session_id"], instruction="再レビューせよ", extra_params={"round": "5", "rewrite_map": str(contract)}
        )
        assert f"rewrite_map: {contract}" in backend.prompts[-1]
        direct_contract = "目的: 必要な入力を保持する\n\n対象: 現在の差分"
        await agent_operations.send_message(
            started["session_id"],
            instruction="再レビューせよ",
            extra_params={"round": "6", "WI記録": direct_contract},
        )
        expected = "再レビューせよ\nround: 6\nWI記録:\n  目的: 必要な入力を保持する\n  \n  対象: 現在の差分"
        assert delivery_payload(backend.prompts[-1]) == expected
        await agent_operations.send_message(started["session_id"], expected.replace("round: 6", "round: 7"))
        assert delivery_payload(backend.prompts[-1]) == expected.replace("round: 6", "round: 7")
        return_paths = []
        init_repository(tmp_path)
        target_head = commit_all(tmp_path, "再レビュー対象")
        for name in ("修正の返却.md", "別計画の返却.md"):
            path = tmp_path / name
            path.write_text(f"検証結果: {target_head} 終了0\n", encoding="utf-8")
            return_paths.append(str(path))
        references = json.dumps(return_paths, ensure_ascii=False)
        await agent_operations.send_message(
            started["session_id"],
            instruction="再レビューせよ",
            extra_params={"round": "8", "対象HEAD": target_head, "検証結果のファイル": references},
        )
        payload = delivery_payload(backend.prompts[-1])
        assert f"対象HEAD: {target_head}" in payload
        assert f"検証結果のファイル: {references}" in payload
        await agent_operations.send_message(started["session_id"], instruction="再レビューせよ", extra_params={"round": "9"})
        assert delivery_payload(backend.prompts[-1]) == "再レビューせよ\nround: 9"
        assert not (tmp_path / "handoff.md").exists()
        before = backend.send_calls
        for params in (
            {},
            {"round": "8", "rewrite_map": str(tmp_path / "missing.json")},
            {"round": "8", "WI記録": str(tmp_path / "missing.yaml") + " 説明"},
            {"round": "8", "対象HEAD": target_head, "検証結果のファイル": "relative.md"},
            {"round": "8", "対象HEAD": target_head, "検証結果のファイル": str(tmp_path / "missing.md")},
        ):
            with pytest.raises(agent_calls.Refused):
                await agent_calls.call(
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
    manager, backend, started = await _start_exec_review_session(monkeypatch, tmp_path)
    session = manager.sessions[started["session_id"]]
    if declaration_state == "宣言なし":
        monkeypatch.setattr(session, "prompt", "自由文で起動した担当")
    elif declaration_state == "文書消失":
        monkeypatch.setattr(launch_requests.task_documents, "find_task_documents", lambda _text: [])
    else:
        monkeypatch.setattr(launch_requests.task_documents, "read_declaration", lambda _path: "読取失敗の診断")
    count = len(backend.prompts)
    retry: dict[str, Any] = {}
    try:
        for args in ({}, {"instruction": "未知の指示"}):
            with pytest.raises(agent_calls.Refused) as raised:
                await agent_calls.call("send_message", {"session_id": session.session_id, **args})
            message = str(raised.value)
            assert len(backend.prompts) == count
            assert not session.followup_prompts
            if declaration_state == "宣言なし":
                assert "宣言された定型指示はありません" in message
            else:
                diagnosis = "読取失敗の診断" if declaration_state == "取得不能" else "起動記録の役割文書へ到達できません"
                assert "定型指示は確認できません: " + diagnosis in message
                assert "定型指示はありません" not in message
            [retry] = _shown_commands(message, session.session_id, {"<今回の指示と新しい入力>": "続きを頼む"})
        await agent_calls.call("send_message", retry)
        assert delivery_payload(backend.prompts[-1]) == "続きを頼む"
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
            "扱い: 修正済み\n検収結果: 修正済みバージョンの2節で起動と再開の両条件を確認し、どちらも到達可\n",
            True,
        ),
        ("前回指摘: なし\n差分と直接の影響範囲: 原稿A・Bを改稿\n", True),
        ("2節の指摘は直した。3節は要求のとおりなので残す\n", False),
    ],
    ids=[
        "same-line",
        "same-line-with-details",
        "previous-findings-count",
        "no-previous-findings",
        "mixed-requests",
        "missing-identifiers-reach-reviewer",
        "prose",
    ],
)
async def test_wi_policy_review_continues_to_draft_in_same_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, responses: str, multiple: bool
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        materials = {}
        for name in ("方針", "原稿", "要求の全文", "指摘の扱い"):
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
        common = {key: materials[key] for key in ("要求の全文",)}
        started = await agent_operations.start(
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
        await agent_calls.call(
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
            with pytest.raises(agent_calls.Refused, match="指摘の扱い"):
                await agent_calls.call(
                    "send_message",
                    {"session_id": session_id, "instruction": "再判定せよ", "extra_params": params},
                )
        assert len(manager.sessions[session_id].followup_prompts) == 1
        for path in draft_paths:
            path.write_text(f"# 改稿した原稿 {path.stem}\n", encoding="utf-8")
        pathlib.Path(materials["指摘の扱い"]).write_text(responses, encoding="utf-8")
        await agent_calls.call(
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
        await agent_calls.call("send_message", {"session_id": session_id, "prompt": "訂正: 原稿の対象は開発用"})
        assert "訂正: 原稿の対象は開発用" in backend.prompts[-1]
        assert len(manager.sessions[session_id].followup_prompts) == 3


@pytest.mark.parametrize(
    ("role", "instruction", "params"),
    [
        ("exec", "レビュー指摘の対応をせよ", {"レビュー指摘管理表": "@table"}),
        ("exec", "レビュー指摘の対応をせよ", {"レビュー指摘管理表": "@tables"}),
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
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(
            str(tmp_path),
            subagent_md_path=role,
            extra_params=_observed_input_params(f"{role}.subagent.md", tmp_path),
        )
        await agent_calls.call(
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
            await agent_calls.call("send_message", {"session_id": started["session_id"], "prompt": expected})
            assert delivery_payload(backend.prompts[-1]) == expected
            session = manager.sessions[started["session_id"]]
            received = len(backend.prompts)
            history = session.followup_prompts
            missing = str(tmp_path / "存在しない表.tsv")
            invalid_params = {**params, "レビュー指摘管理表": json.dumps([str(table), missing])}
            with pytest.raises(agent_calls.Refused) as raised:
                await agent_calls.call(
                    "send_message",
                    {"session_id": started["session_id"], "instruction": instruction, "params": invalid_params},
                )
            assert missing in str(raised.value)
            assert len(backend.prompts) == received
            assert session.followup_prompts == history
            placeholder = "<レビュー指摘管理表の実在するファイルの絶対パス>"
            [retry] = _shown_commands(str(raised.value), started["session_id"], {placeholder: str(table)})
            await agent_calls.call("send_message", retry)
            assert delivery_payload(backend.prompts[-1]) == f"{instruction}\nレビュー指摘管理表: {json.dumps([str(table)])}"


@pytest.mark.asyncio
async def test_repair_request_delivers_without_prior_decision_ceremony(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    table = tmp_path / "repair.exec-review.tsv"
    review_table.add(table, "1", "exec-review", "配送順", "確定した訂正が配送不明欄に残る", "仕様")
    extra = {"レビュー指摘管理表": str(table)}
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        lane_inputs = _observed_input_params("exec.subagent.md", tmp_path)
        started = await agent_operations.start(str(tmp_path), subagent_md_path="exec", extra_params=lane_inputs)
        continuation = {"session_id": started["session_id"], "instruction": "レビュー指摘の対応をせよ", "extra_params": extra}
        recovery = {
            "cwd": str(tmp_path),
            "subagent_md_path": "exec",
            "extra_params": {
                "担当種別": "レビュー修正担当",
                "引き継ぎ記録先": lane_inputs["引き継ぎ記録先"],
                **extra,
            },
        }
        await agent_calls.call("send_message", continuation)
        assert str(table) in delivery_payload(backend.prompts[-1])
        await agent_calls.call("start", recovery)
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
        manager_conversation.use(monkeypatch, manager)
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        started = await agent_operations.start(
            str(worktree), subagent_md_path="exec", extra_params=_observed_input_params("exec.subagent.md", worktree)
        )
        session = manager.sessions[started["session_id"]]
        assert str(launch_root) in session.prompt.splitlines()[0]

        forget_own_use(launch_root)
        expiry = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=managed_temp.PLUGIN_ROOT_MAX_AGE_SECONDS)
        assert not managed_temp.sweep_managed_temp(now=expiry - datetime.timedelta(hours=1)).deleted
        _complete(session, message="完了")
        table = tmp_path / "review.tsv"
        table.write_text("", encoding="utf-8")
        response = await agent_operations.send_message(
            session.session_id, instruction="レビュー指摘の対応をせよ", extra_params={"レビュー指摘管理表": str(table)}
        )
        assert response["delivery"] in ("reply_started", "steered")
        assert delivery_payload(backend.prompts[-1]).startswith("レビュー指摘の対応をせよ")

        assert launch_root.parent in managed_temp.sweep_managed_temp(now=expiry + datetime.timedelta(days=1)).deleted
