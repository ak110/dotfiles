"""引き継ぎ起動が使う記録と、終了時の結果の候補除外・案内の契約を検証する。"""

from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import (
    handoff_next_action,
    launch_requests,
    manager_start,
    mcp_tools,
    record_paths,
    resume_waits,
    session_handoff,
    state,
)
from agent_toolkit._atk import config
from agent_toolkit._common import delegated_session, session_registry, task_documents, unavailable_candidates
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    _codex_model_rejected_error,
    _complete,
    _install_backend,
    _manager_with_fake,
    _observed_input_params,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("has_handoff", [False, True])
def test_record_only_handoff_uses_the_conversation_and_any_unique_recovery_input(tmp_path, monkeypatch, has_handoff):
    record = tmp_path / "conversation.jsonl"
    record.write_text("{}\n", encoding="utf-8")
    handoff = tmp_path / "handoff.md"
    if has_handoff:
        handoff.write_text("会話にない実行識別子", encoding="utf-8")
    monkeypatch.setattr(record_paths, "find_session_record", lambda _: SimpleNamespace(paths=(record,), engine="claude"))
    session = state.SessionState(
        "previous",
        str(tmp_path),
        engine="claude",
        model_type="execute",
        prompt=f"元の依頼\n引き継ぎ記録先: {handoff}（新規）",
    )
    prompt = session_handoff.prepare_prompt(session, record_only=True)
    assert f"会話の原本: {record}" in prompt
    assert f"引き継ぎ記録先: {handoff}（継続）" in prompt
    assert (f"引き継ぎ記録: {handoff}" in prompt) is has_handoff
    assert handoff.is_file() is has_handoff


@pytest.mark.parametrize(
    ("launch_kind", "seconds", "record_only"),
    [("explore", 299, False), ("explore", 300, True), ("explore", None, True), ("delegate", 1, True)],
)
def test_claude_cache_boundary_uses_the_model_response(launch_kind, seconds, record_only):
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    session = state.SessionState(
        "claude-session",
        "",
        engine="claude",
        launch_kind=launch_kind,
        updated_at=now.isoformat(),
        last_model_response_at=(now - datetime.timedelta(seconds=seconds)).isoformat() if seconds is not None else None,
    )
    assert session_handoff.cache_window_elapsed(session, now) is record_only


@pytest.mark.parametrize("evidence", ["current", "different-worktree", "older"])
@pytest.mark.asyncio
async def test_next_turn_uses_confirmed_recovery_not_a_configured_candidate_alone(monkeypatch, tmp_path, evidence):
    candidates = [("claude", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    async with _manager_with_fake("claude") as (manager, backend):
        result = await manager.start("execute", "元の作業", str(tmp_path))
        predecessor = manager.sessions[result["session_id"]]
        predecessor.model, predecessor.effort = "second", "medium"
        predecessor.launch_preference = {
            "preferred": {"engine": "claude", "model": "first", "effort": "high"},
            "reason": "unavailable",
        }
        assert predecessor.started_at is not None
        peer_zone = datetime.timezone(datetime.timedelta(hours=12 if evidence == "older" else -12))
        observed = datetime.datetime.fromisoformat(predecessor.started_at) + datetime.timedelta(
            seconds=-1 if evidence == "older" else 1
        )
        peer = state.SessionState(
            "peer",
            str(tmp_path / "different") if evidence == "different-worktree" else str(tmp_path),
            model="first",
            effort="high",
            engine="claude",
            model_type="execute",
            last_model_response_at=observed.astimezone(peer_zone).isoformat(),
        )
        peer.model_output_observed = True
        manager.sessions[peer.session_id] = peer
        running = await manager.send_message(predecessor.session_id, "稼働中の訂正")
        assert running["delivery"] == "steered"
        _complete(predecessor, message="最新の結果")

        reply = await manager.send_message(predecessor.session_id, "次の仕事")
        if evidence == "current":
            assert reply["handoff_reason"] == "preferred_recovered"
            assert predecessor.followup_prompts == ("稼働中の訂正",)
            assert backend.send_calls == 1
        else:
            assert reply["delivery"] == "reply_started"
            assert backend.send_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("evidence", "recovered"), [(False, False), (True, False), (True, True)])
async def test_weekly_fallback_checks_its_own_quota_only_at_continuation(monkeypatch, tmp_path, evidence, recovered):
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "fallback", "high")])
    async with _manager_with_fake("claude") as (manager, backend):
        start = await manager.start("execute", "元の作業", str(tmp_path))
        current = manager.sessions[start["session_id"]]
        preferred = ("codex", "gpt-6.2-sol", "high")
        current.launch_preference = {
            "preferred": dict(zip(("engine", "model", "effort"), preferred, strict=True)),
            "reason": "usage_limit",
        }
        if evidence:
            current.preferred_codex_quota = {"provider": "openai"}
        check = AsyncMock(return_value=recovered)
        previous_backend = manager._backend  # noqa: SLF001
        monkeypatch.setattr(manager, "_resolve_start_candidates", AsyncMock(return_value=([preferred], {}, preferred)))
        monkeypatch.setattr(
            manager,
            "_backend",
            lambda engine: SimpleNamespace(recovered_quota=check) if engine == "codex" else previous_backend(engine),
        )
        assert (await manager.send_message(current.session_id, "稼働中の訂正"))["delivery"] == "steered"
        check.assert_not_awaited()
        _complete(current)
        reply = await manager.send_message(current.session_id, "次の仕事")
        assert check.await_count == int(evidence)
        if recovered:
            assert reply["delivery"] == "reply_handoff_required" and backend.send_calls == 1
            assert reply["handoff_reason"] == "preferred_recovered"
        else:
            assert reply["delivery"] == "reply_started" and backend.send_calls == 2


@pytest.mark.asyncio
async def test_new_assignment_handoff_leaves_predecessor_input_and_result_untouched(monkeypatch, tmp_path):
    path = tmp_path / "handoff.md"
    path.write_text("候補を保存済み。次は検証。", encoding="utf-8")
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kw: [("claude", "sonnet", "medium")])
    async with _manager_with_fake("claude") as (manager, backend):
        start = await manager.start("execute", f"元の作業\n引き継ぎ記録先: {path}", str(tmp_path))
        predecessor = manager.sessions[start["session_id"]]
        _complete(predecessor, message="前回の応答")
        response = await manager.send_message(predecessor.session_id, "未配送の新しい仕事", new_assignment=True)
        assert response["delivery"] == "reply_handoff_required"
        assert response["handoff_reason"] == "cache_elapsed_or_unknown"
        assert predecessor.followup_prompts == ()
        assert predecessor.result_available and not predecessor.result_delivered
        assert backend.send_calls == 0

        recorded: list[str] = []

        async def record(response):
            recorded.append(response["session_id"])

        with manager_start.HANDOFF_FINISH.set(record):
            successor = await manager.start_handoff(response["handoff_from"], record_only=response["handoff_record_only"])
        assert recorded == [successor["session_id"]]
        assert successor["session_id"] != predecessor.session_id
        assert backend.release_calls == [predecessor.session_id]
        assert str(path) in backend.prompts[-1]
        assert "前回の応答" not in backend.prompts[-1] and "未配送の新しい仕事" not in backend.prompts[-1]
        assert (await manager.send_message(successor["session_id"], "未配送の新しい仕事"))["delivery"] in {
            "steered",
            "reply_started",
        }


def test_record_only_handoff_keeps_original_and_references_without_accumulating_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path
) -> None:
    handoff = tmp_path / "handoff.md"
    handoff.write_text("作業完了済み。残りは独立文脈レビュー。", encoding="utf-8")
    original = f"原依頼と認可\n引き継ぎ記録先: {handoff}（新規）"
    session = state.SessionState(
        "codex-first",
        str(tmp_path),
        engine="codex",
        model_type="execute",
        status="failed",
        prompt=original,
        followup_prompts=("長い指示" * 10_000, "最新の追送と認可"),
        final_responses=((1, "長い返却" * 10_000),),
    )
    monkeypatch.setattr(session_handoff.process_tree, "run_with_timeout", Mock(side_effect=AssertionError("全会話の抽出")))
    first = session_handoff.prepare_prompt(session, record_only=True)
    followups = pathlib.Path(first.rsplit(": ", 1)[1])
    assert json.loads(followups.read_text(encoding="utf-8")) == list(session.followup_prompts)
    assert "原依頼と認可" in first
    assert f"引き継ぎ記録先: {handoff}（継続）" in first
    assert str(record_extractor) in first and "collect_handoff" in first
    assert all(text not in first for text in ("長い指示", "最新の追送と認可", "長い返却"))
    session.session_id = "codex-second"
    session.prompt = first
    session.followup_prompts = ()
    second = session_handoff.prepare_prompt(session, record_only=True)
    assert "codex-first" not in second and str(followups) not in second
    assert "前任session: codex-second" in second
    assert second.count("## 前任からの引き継ぎ") == 1
    assert len(second) < len(first)


@pytest.fixture(name="record_extractor")
def _record_extractor(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    record = tmp_path / "record.jsonl"
    record.write_text("記録本文", encoding="utf-8")

    def find_record(identifier: str, **_kwargs: Any) -> record_paths.SessionRecord:
        return record_paths.SessionRecord(identifier.split("-", 1)[0], (record,))

    def extract(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--work-dir" in command:
            directory = pathlib.Path(command[command.index("--work-dir") + 1])
            (directory / "conversation.md").write_text("完了した操作と残工程の会話", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "会話本文", "")

    monkeypatch.setattr(record_paths, "find_session_record", find_record)
    monkeypatch.setattr(session_handoff.process_tree, "run_with_timeout", extract)
    return record


@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
@pytest.mark.parametrize("quota", [False, True])
@pytest.mark.asyncio
async def test_start_handoff_restores_route_and_excludes_predecessor_after_record_expiry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_extractor: pathlib.Path,
    launch_kind: state.LaunchKind,
    quota: bool,
) -> None:
    """公開start1回から、期限切れの除外記録を参照せず後続候補へ条件と全文を渡す。"""
    del record_extractor
    requested: list[str] = []
    stage = "execute" if launch_kind == "delegate" else "chores_fast"

    def candidates(model_type: str, **_kwargs: Any) -> list[state.ModelCandidate]:
        requested.append(model_type)
        return [("codex", "first", "medium"), ("claude", "second", "medium")]

    monkeypatch.setattr(config, "parse_unresolved_model_candidates", candidates)
    async with _manager_with_fake("codex") as (manager, first):
        second = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "claude", second)
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start(
            stage,
            "元の作業",
            str(tmp_path),
            launch_kind=launch_kind,
            label="担当",
        )
        predecessor = manager.sessions[started["session_id"]]
        _complete(predecessor, message="第1turnの最終応答")
        await manager.send_message(predecessor.session_id, "追送全文")
        error = {"codexErrorInfo": "usageLimitExceeded"} if quota else _codex_model_rejected_error()
        _complete(predecessor, message="中断までの進捗", error=error)
        # 候補除外記録のない状態と、結果回収後を同時に用意する。
        predecessor.result_delivered = True
        await asyncio.gather(*manager._candidate_tasks)
        if quota:
            # 利用上限の記録は解除まで次の起動の1回目から外すため、期限切れを消して再現する。  pyfltr: allow-comment
            now = datetime.datetime.now(datetime.UTC)
            codex = ("codex", "first", "medium")
            assert codex in unavailable_candidates.load_unavailable_candidates(stage, launch_kind, now=now)
            unavailable_candidates.clear_unavailable_candidate(stage, launch_kind, codex, now=now)
        response = await mcp_tools.start(handoff_from=predecessor.session_id)
        successor = manager.sessions[response["session_id"]]
        assert response["session_id"] != predecessor.session_id
        assert response["cwd"] == str(tmp_path)
        assert response["label"] == "担当"
        assert successor.engine == ("codex" if quota else "claude")
        assert successor.launch_kind == launch_kind
        assert successor.model_type == predecessor.model_type == stage
        assert requested == [stage] * 2
        assert not any(item["scope"] == "model-override" for item in response.get("warnings", []))
        assert len(first.start_calls) == (2 if quota else 1)
        assert len(second.start_calls) == (0 if quota else 1)
        assert "追送全文" in successor.prompt
        assert "第1turnの最終応答" in successor.prompt
        assert "中断までの進捗" in successor.prompt
        assert (("codex", "first", "medium") in successor.excluded_candidates) is not quota


@pytest.mark.parametrize("extra", [{"mode": "task"}, {"label": "別名"}, {"prompt": "変更", "command": "ls"}])
@pytest.mark.asyncio
async def test_public_start_rejects_mixed_handoff_inputs(extra: dict[str, str]) -> None:
    with pytest.raises(ToolError, match="handoff_from"):
        await mcp_tools.mcp.call_tool("start", {"handoff_from": "codex-session", **extra})


@pytest.mark.parametrize("launch_kind", ["delegate", "shell"])
@pytest.mark.asyncio
async def test_handoff_instruction_reaches_successor_first_turn_after_restored_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_extractor: pathlib.Path,
    launch_kind: state.LaunchKind,
) -> None:
    del record_extractor
    async with _manager_with_fake("codex") as (manager, backend):
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        stage = "execute" if launch_kind == "delegate" else "chores_fast"
        started = await manager.start(stage, "元の作業", str(tmp_path), launch_kind=launch_kind, label="担当")
        predecessor = manager.sessions[started["session_id"]]
        _complete(predecessor, message="残工程は無い")
        predecessor.result_delivered = True
        instruction = "レビュー指摘2件を直す"
        if launch_kind == "shell":
            with pytest.raises(ActionableError, match="追加の指示を渡せません"):
                await mcp_tools.start(handoff_from=predecessor.session_id, prompt=instruction)
            assert len(backend.start_calls) == 1
            return
        response = await mcp_tools.start(handoff_from=predecessor.session_id, prompt=instruction)
        received = manager.sessions[response["session_id"]].prompt
    restored, heading, tail = received.partition(launch_requests.HANDOFF_INSTRUCTION_HEADING)
    assert heading
    assert "元の作業" in restored and "残工程は無い" in restored
    assert instruction in tail and instruction not in restored
    assert "処理せずに完了を返さない" in tail


@pytest.mark.parametrize("engine", ["claude", "codex", "agy", "opencode"])
@pytest.mark.asyncio
async def test_public_handoff_selects_explicit_model_and_keeps_full_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path, engine: str
) -> None:
    del record_extractor
    before = f"{engine}:provider/before@medium" if engine == "opencode" else f"{engine}:before/medium"
    after = f"{engine}:provider/after@medium" if engine == "opencode" else f"{engine}:after/medium"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", before)
    async with _manager_with_fake(engine) as (manager, _backend):
        if engine == "opencode":
            install_backend(manager, engine, FakeBackend(manager.sessions, engine))
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start("execute", "起動の全要件", str(tmp_path))
        previous = manager.sessions[started["session_id"]]
        _complete(previous, message="最初の応答全文")
        await manager.send_message(previous.session_id, "訂正の全要件")
        _complete(previous, message="確定済み成果と残工程")
        response = await mcp_tools.start(
            handoff_from=previous.session_id,
            model_type=after,
            model_override="user_instruction",
        )
        successor = manager.sessions[response["session_id"]]
        assert successor.model == ("provider/after" if engine == "opencode" else "after") and successor.engine == engine
        assert successor.session_id != previous.session_id
        assert successor.model_type == after
        assert "起動の全要件" in successor.prompt
        assert "訂正の全要件" in successor.prompt
        assert "最初の応答全文" in successor.prompt
        assert "確定済み成果と残工程" in successor.prompt


@pytest.mark.parametrize("override", [None, "chores"])
@pytest.mark.asyncio
async def test_handoff_direct_candidate_warning_and_return_to_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path, override: str | None
) -> None:
    del record_extractor
    before = "codex:before/medium"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:configured/low")
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start(before, "元の依頼", str(tmp_path))
        previous = manager.sessions[started["session_id"]]
        _complete(previous, message="残工程")
        if override is None:
            with pytest.raises(ActionableError, match="model_override"):
                await mcp_tools.start(handoff_from=previous.session_id, model_type=override)
            return
        response = await mcp_tools.start(handoff_from=previous.session_id, model_type=override)
        successor = manager.sessions[response["session_id"]]
        warnings = [item for item in response.get("warnings", []) if item["scope"] == "model-override"]
        assert not warnings
        assert successor.model_type == override
        assert successor.model == "configured"


@pytest.mark.asyncio
async def test_legacy_codex_disconnect_result_starts_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path
) -> None:
    del record_extractor
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("codex", "first", "medium")])
    async with _manager_with_fake("codex") as (manager, _backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start("execute", "未完了の検証を続ける", str(tmp_path))
        predecessor = manager.sessions[started["session_id"]]
        predecessor.label = "CI の失敗を調査"
        _complete(
            predecessor,
            message="編集済みの進捗全文",
            error={"message": "Codex App Server stopped: connection lost"},
        )
        result = await manager.wait()
        assert "handoff_from" in result["next_action"]
        response = await mcp_tools.start(handoff_from=predecessor.session_id)
        successor = manager.sessions[response["session_id"]]
        assert response["label"] == successor.label == predecessor.label
        assert "編集済みの進捗全文" in successor.prompt
        assert successor.model_type == predecessor.model_type
        assert not successor.excluded_candidates


@pytest.mark.asyncio
async def test_start_handoff_rejects_running_predecessor_before_extracting_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """実行中の前任へは終了待機・killを案内し、後任を生成しない。"""
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("codex", "first", "medium")])
    async with _manager_with_fake("codex") as (manager, backend):
        started = await manager.start("execute", "作業", str(tmp_path))
        with pytest.raises(ActionableError, match="前任は実行中") as raised:
            await manager.start_handoff(started["session_id"])
        assert "kill" in raised.value.next_action
        assert "atk agents wait" in raised.value.next_action
        assert len(backend.start_calls) == 1


@pytest.mark.asyncio
async def test_task_handoff_keeps_delivered_role_prompt_and_continues_handoff_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_extractor: pathlib.Path,
) -> None:
    del record_extractor
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("codex", "first", "medium")])
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        params = _observed_input_params("exec.subagent.md", tmp_path)
        started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path="exec",
            extra_params=params,
            model_type="execute",
        )
        predecessor = manager.sessions[started["session_id"]]
        _complete(predecessor, message="計画に基づく進捗全文")
        response = await mcp_tools.start(handoff_from=predecessor.session_id)
        successor = manager.sessions[response["session_id"]]
        document = launch_requests.resolve_task_document_path("exec")
        assert str(document) in successor.prompt
        original, _notice = delegated_session.split_own_contract_notice(predecessor.prompt)
        assert (
            original.replace(
                f"引き継ぎ記録先: {params['引き継ぎ記録先']}",
                f"引き継ぎ記録先: {params['引き継ぎ記録先']}（継続）",
            )
            in successor.prompt
        )
        assert successor.model_type == predecessor.model_type == "execute"
        assert successor.launch_kind == predecessor.launch_kind
        assert successor.label == predecessor.label
        assert "（継続）" in successor.prompt
        assert "計画に基づく進捗全文" in successor.prompt


@pytest.mark.parametrize("engine", ["codex", "claude", "agy"])
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
def test_prompt_delivers_full_history_and_record_paths(
    tmp_path: pathlib.Path,
    engine: str,
    launch_kind: state.LaunchKind,
) -> None:
    handoff = tmp_path / "handoff.md"
    predecessor = state.SessionState(
        "predecessor",
        str(tmp_path),
        engine=engine,
        launch_kind=launch_kind,
        prompt=f"元の起動本文\n引き継ぎ記録先: {handoff}（新規）",
        model_type="execute",
        status="failed",
        error={"message": "終了理由"},
        turn_seq=2,
        followup_prompts=("追送全文" * 2000,),
        final_responses=((1, "第1turn全文" * 2000),),
        agent_message="第2turn全文" * 2000,
    )
    conversation = tmp_path / "conversation.md"
    records = (tmp_path / "record.jsonl",)
    prompt = session_handoff.compose_prompt(predecessor, conversation, records)
    for expected in (
        predecessor.prompt.replace("（新規）", "（継続）"),
        f"引き継ぎ記録先: {handoff}（継続）",
        str(conversation),
        str(records[0]),
        predecessor.followup_prompts[0],
        predecessor.final_responses[0][1],
        predecessor.agent_message,
        "前任へ配送した原文",
        "引き継ぎ節を現在の開始条件として扱い",
        "既存の記録を読む",
        "会話の流れ・追送・各turnの最終応答を読み",
        "その記述とも比べ",
        "現在の確定事項と残工程を復元する",
        "完了済みの操作と作成済みの成果物を現物で確かめ",
        "最新の指示で中止された範囲",
        "既に完了・続行済みの範囲は再実行せず",
        "残る認可内の工程だけを続ける",
    ):
        assert expected in prompt
    if engine != "agy":
        assert f"--{'codex-thread' if engine == 'codex' else 'claude-session'}-id predecessor --detail" in prompt


@pytest.mark.parametrize(
    ("observed", "expected"),
    [
        ("file", "この引き継ぎ記録を最初に読み"),
        ("missing", "この引き継ぎ記録は存在しないため、以下の資料から復元する"),
        ("directory", "前任が書いた値を失った可能性があるため"),
        ("unreadable", "前任が書いた値を失った可能性があるため"),
    ],
    ids=["file", "missing", "directory", "unreadable"],
)
def test_prompt_instruction_follows_observed_handoff_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, observed: str, expected: str
) -> None:
    handoff = tmp_path / "handoff.md"
    if observed in {"file", "unreadable"}:
        handoff.write_text("稼働中のプロセス: なし\n", encoding="utf-8")
    elif observed == "directory":
        handoff.mkdir()
    if observed == "unreadable":
        # 通常ファイルと確かめられても本文を開けない場合（読取権限が無い場合など）を、OSとroot実行に依らず再現する。
        original_open = pathlib.Path.open

        def deny(self: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
            if self == handoff:
                raise PermissionError(13, "Permission denied", str(self))
            return original_open(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "open", deny)
    predecessor = state.SessionState(
        "predecessor",
        str(tmp_path),
        engine="codex",
        prompt=f"元の起動本文\n引き継ぎ記録先: {handoff}（新規）",
        model_type="execute",
        status="failed",
    )
    prompt = session_handoff.compose_prompt(predecessor, tmp_path / "conversation.md", ())
    assert f"引き継ぎ記録先: {handoff}（継続）" in prompt
    assert expected in prompt
    assert ("この引き継ぎ記録を最初に読み" in prompt) is (observed == "file")
    # 記録を読めない場合の指示と、記録の記述との比較の指示が同時に配送されないよう、比較は読めた場合に限る。
    assert "引き継ぎ記録を読めた場合はその記述とも比べ" in prompt
    assert "引き継ぎ記録がある場合" not in prompt


@pytest.mark.asyncio
async def test_turn_history_survives_collection_release_and_registry_restart(tmp_path: pathlib.Path) -> None:
    predecessor = state.SessionState(
        "predecessor",
        str(tmp_path),
        engine="codex",
        model="model",
        effort="high",
        model_type="execute",
        prompt="元の起動本文",
        followup_prompts=("追送全文",),
        launch_preference={
            "preferred": {"engine": "codex", "model": "model", "effort": "high"},
            "reason": "preferred",
        },
        turn_seq=1,
    )
    predecessor.status = "completed"
    predecessor.record_turn_completed()
    predecessor.agent_message = "第1turnの応答全文"
    resume_waits.begin_auto_resume_wait(
        predecessor,
        {
            "status": "completed",
            "agent_message": predecessor.agent_message,
            "error": None,
        },
    )
    predecessor.touch()
    state.begin_reply(predecessor)
    predecessor.status = "failed"
    predecessor.record_turn_completed()
    predecessor.agent_message = "第2turnの応答全文"
    predecessor.error = {"codexErrorInfo": "usageLimitExceeded"}
    predecessor.touch()
    session_registry.publish(
        predecessor.session_id,
        state=session_registry.PublicationState.RESULT_FAILED,
        engine=predecessor.engine,
        cwd=predecessor.cwd,
        model=predecessor.model,
        effort=predecessor.effort,
        model_type=predecessor.model_type,
        turn_seq=predecessor.turn_seq,
        launch_info=session_registry.LaunchInfo.of(predecessor),
        state_root=tmp_path,
    )
    session_registry.release(predecessor.session_id, reason="stopped", state_root=tmp_path)
    resolution = session_registry.resolve(predecessor.session_id, state_root=tmp_path)
    assert resolution.state is session_registry.Resolution.RELEASED
    assert resolution.resume_info is not None
    restored = resolution.handoff_info
    assert restored is not None
    assert restored.launch_info == session_registry.LaunchInfo.of(predecessor)
    assert restored.launch_info.final_responses == ((1, "第1turnの応答全文"), (2, "第2turnの応答全文"))
    assert restored.launch_info.launch_preference == predecessor.launch_preference
    assert restored.launch_info.last_model_response_at is not None
    assert json.loads(restored.launch_info.terminal_error or "null") == predecessor.error


def test_legacy_registry_optional_history_keeps_default_values() -> None:
    restored = session_registry.LaunchInfo.from_record(
        {"label": "old", "prompt": "元の依頼", "usage": "review", "followup_prompts": 3}
    )
    assert restored.label == "old"
    assert restored.prompt == "元の依頼"
    assert "usage" not in restored.as_kwargs()
    assert not restored.followup_prompts
    assert not restored.final_responses


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_handoff_prepares_conversation_through_registered_script(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    engine: str,
) -> None:
    identifier = "019900aa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
    # session_review_prepare_test.pyの既存Claude transcriptとCodex rolloutの記録形を使う。
    if engine == "claude":
        root = tmp_path / "claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
        record = root / "projects" / "repo" / f"{identifier}.jsonl"
        entries = [{"type": "user", "message": {"role": "user", "content": "確定事項と残工程"}}]
    else:
        root = tmp_path / "codex"
        monkeypatch.setenv("CODEX_HOME", str(root))
        record = root / "sessions" / "2026" / "09" / "06" / f"rollout-test-{identifier}.jsonl"
        entries = [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "確定事項と残工程"}],
                },
            }
        ]
    record.parent.mkdir(parents=True)
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    predecessor = state.SessionState(
        identifier,
        str(tmp_path),
        engine=engine,
        model_type="execute",
        status="interrupted",
        prompt="元の依頼",
    )
    prompt = session_handoff.prepare_prompt(predecessor)
    conversation_line = next(line for line in prompt.splitlines() if line.startswith("会話の流れ: "))
    conversation = pathlib.Path(conversation_line.removeprefix("会話の流れ: "))
    assert "確定事項と残工程" in conversation.read_text(encoding="utf-8")
    assert str(record) in prompt

    assert sorted(path.name for path in conversation.parent.iterdir() if path.name.startswith("prepare.")) == []


@pytest.mark.parametrize("failure", ["exit", "missing", "timeout"])
def test_handoff_failure_redacts_saved_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path, failure: str
) -> None:
    """抽出失敗だけを診断として秘匿し、抽出の成否判定を保つ。"""
    del record_extractor
    directory = tmp_path / "diagnostics"
    directory.mkdir()
    monkeypatch.setattr(session_handoff.managed_temp, "create_output_temp", lambda *_args: directory)

    def extract(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 270, output=b"api_key=fake-output", stderr=b"password=fake-error")
        return subprocess.CompletedProcess(command, 1 if failure == "exit" else 0, "api_key=fake-output", "password=fake-error")

    monkeypatch.setattr(session_handoff.process_tree, "run_with_timeout", extract)
    session = state.SessionState("codex-session", str(tmp_path), engine="codex", prompt="本文", model_type="execute")
    with pytest.raises(ActionableError):
        session_handoff.prepare_prompt(session)
    for name in ("prepare.stdout", "prepare.stderr"):
        saved = (directory / name).read_text(encoding="utf-8")
        assert "fake-output" not in saved and "fake-error" not in saved


@pytest.mark.asyncio
async def test_handoff_guidance_after_direct_model_availability_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record_extractor: pathlib.Path
) -> None:
    del record_extractor
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:after/medium")
    async with _manager_with_fake("codex") as (manager, _):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start("codex:luna/medium", "調査", str(tmp_path), launch_kind="explore")
        predecessor = manager.sessions[started["session_id"]]
        error = {"codexErrorInfo": "usageLimitExceeded"}
        _complete(predecessor, message="残作業", error=error)
        action = handoff_next_action.result_next_action(
            {"session_id": predecessor.session_id, "engine": "codex", "status": "failed", "error": error}
        )
        assert action is not None
        assert json.dumps({"handoff_from": predecessor.session_id}, ensure_ascii=False) in action
        assert all(key in action for key in ("工程名", "model_type", "model_override"))
        with pytest.raises(ActionableError, match="model_override"):
            await mcp_tools.start(handoff_from=predecessor.session_id)
        with pytest.raises(ActionableError, match="model_override"):
            await mcp_tools.start(handoff_from=predecessor.session_id, model_override="user_instruction")
        response = await mcp_tools.start(handoff_from=predecessor.session_id, model_type="chores")
        assert manager.sessions[response["session_id"]].model == "after"


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("role", [True, False])
async def test_handoff_uses_current_write_without_model_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path, explicit: bool, role: bool
) -> None:
    del record_extractor
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WRITE_MODEL", "codex:drafting/medium")
    document = task_documents.role_document_directory(tmp_path) / "draft.subagent.md"
    if role:
        manifest = tmp_path / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir()
        manifest.write_text('{"name": "agent-toolkit"}', encoding="utf-8")
        document.parent.mkdir(parents=True)
        document.write_text(
            "---\nmode: write\nmodel_type: write\nusage: chores\n"
            "required_inputs: []\nwrites_worktree: false\n---\n\n# 文案を起草する\n",
            encoding="utf-8",
        )
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        original = (
            await mcp_tools.start(str(tmp_path), mode="task", subagent_md_path=str(document))
            if role
            else await mcp_tools.start(str(tmp_path), mode="write", prompt="見出しの文案を作る")
        )
        session_id = original["session_id"]
        _complete(manager.sessions[session_id], message="文案の進捗")
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WRITE_MODEL", "codex:revised-drafting/high")
        if role:
            with pytest.raises(ToolError, match="追送は配送していない") as rejected:
                await mcp_tools.mcp.call_tool("send_message", {"session_id": session_id, "prompt": "残りを起草する"})
            diagnostic = str(rejected.value)
            assert "handoff_from" in diagnostic and "ユーザー" in diagnostic
            assert "配送区分: rejected" in diagnostic
            assert "根拠" not in diagnostic and "model_override" not in diagnostic
            assert backend.send_calls == 0
        inputs = {"handoff_from": session_id, **({"model_type": "write"} if explicit else {})}
        response = await mcp_tools.mcp.call_tool("start", inputs)
        assert isinstance(response, CallToolResult)
        assert response.structured_content is not None
        assert response.structured_content["model_type"] == "write"
        assert "warnings" not in response.structured_content
        assert backend.start_calls == [("drafting", "medium", "write"), ("revised-drafting", "high", "write")]


@pytest.mark.asyncio
async def test_missing_session_cwd_is_reported_for_send_message_and_handoff_uses_new_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path
) -> None:
    del record_extractor
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:before/medium")
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    async with _manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start("execute", "起動の全要件", str(old))
        previous = manager.sessions[started["session_id"]]
        _complete(previous, message="確定済み成果と残工程")
        sends = backend.send_calls
        old.rmdir()
        with pytest.raises(ActionableError, match="作業ディレクトリが存在しない") as sent:
            await manager.send_message(previous.session_id, "再依頼")
        assert "handoff_from" in sent.value.next_action and "cwd" in sent.value.next_action
        assert backend.send_calls == sends
        with pytest.raises(ActionableError, match="作業ディレクトリが存在しない") as handoff:
            await mcp_tools.start(handoff_from=previous.session_id)
        assert "cwd" in handoff.value.next_action
        with pytest.raises(ActionableError, match="cwd is not an existing directory"):
            await mcp_tools.start(handoff_from=previous.session_id, cwd=str(old))
        response = await mcp_tools.start(handoff_from=previous.session_id, cwd=str(new))
        successor = manager.sessions[response["session_id"]]
        assert response["cwd"] == successor.cwd == str(new)
        assert "起動の全要件" in successor.prompt and "確定済み成果と残工程" in successor.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["claude", "agy", "excluded", "none"])
async def test_orchestrator_returns_from_codex_only_after_an_available_response(monkeypatch, tmp_path, recovery):
    opus = ("claude", "opus", "medium")
    agy = ("agy", "gemini-4-neon", "medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "claude:opus/medium,codex:sol/high,agy:gemini-4-neon/medium")
    async with _manager_with_fake("codex") as (manager, _):
        for engine in ("claude", "agy"):
            _install_backend(manager, engine, FakeBackend(manager.sessions, engine))
        excluded = {opus: "unavailable", agy: "unavailable"}
        start = await manager.start("orchestrate", "進行", str(tmp_path), excluded_candidates=excluded)
        current = manager.sessions[start["session_id"]]
        assert current.engine == "codex"
        _complete(current)
        if recovery != "none":
            peer = await manager.start(
                "orchestrate", "回復", str(tmp_path), excluded_candidates={} if recovery == "claude" else {opus: "unavailable"}
            )
            observed = manager.sessions[peer["session_id"]]
            assert observed.engine == ("claude" if recovery == "claude" else "agy")
            observed.model_output_observed = True
            observed.last_model_response_at = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=1)).isoformat()
            _complete(observed)
        if recovery in ("agy", "excluded"):
            recorded = excluded if recovery == "excluded" else {opus: "unavailable"}
            monkeypatch.setattr(unavailable_candidates, "load_unavailable_candidates", lambda *_args, **_kwargs: recorded)
        reply = await manager.send_message(current.session_id, "続行")
        if recovery in ("claude", "agy"):
            assert reply["handoff_reason"] == "preferred_recovered"
        else:
            assert reply["delivery"] == "reply_started"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["quota_expired", "quota_active", "non_quota"])
async def test_start_handoff_recovers_agy_after_quota_reset_and_still_excludes_non_quota_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_extractor: pathlib.Path,
    case: str,
) -> None:
    del record_extractor
    agy = ("agy", "gemini-4-neon", "medium")
    claude = ("claude", "sonnet", "medium")
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [agy, claude])
    async with _manager_with_fake("agy") as (manager, agy_backend):
        claude_backend = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "claude", claude_backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await manager.start("execute", "元の作業", str(tmp_path), label="担当")
        predecessor = manager.sessions[started["session_id"]]
        now = datetime.datetime.now(datetime.UTC)
        reset_at = (now + datetime.timedelta(minutes=20)).isoformat()
        error = (
            {"message": "Individual quota reached.", "usageLimit": {"resetsAt": reset_at}}
            if case.startswith("quota_")
            else {"message": "Requested model not found", "code": -32602}
        )
        _complete(predecessor, message="中断までの進捗", error=error)
        predecessor.result_delivered = True
        await asyncio.gather(*manager._candidate_tasks)
        if case.startswith("quota_"):
            assert agy in unavailable_candidates.load_unavailable_candidates("execute", "delegate", now=now)
        if case == "quota_expired":
            # リセット時刻の経過は、記録の時刻を21分戻して表す。前任の失敗理由はそのまま残す。  # pyfltr: allow-comment
            path = unavailable_candidates.unavailable_candidates_path()
            payload = json.loads(path.read_text(encoding="utf-8"))
            for entry in payload["entries"]:
                for key in ("excluded_at", "retain_until"):
                    shifted = datetime.datetime.fromisoformat(entry[key]) - datetime.timedelta(minutes=21)
                    entry[key] = shifted.isoformat()
            path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
            assert agy not in unavailable_candidates.load_unavailable_candidates("execute", "delegate", now=now)
        elif case == "non_quota":
            # 上限以外の失敗は、除外記録がなくても前任の失敗理由で除外されることを確かめる。  # pyfltr: allow-comment
            unavailable_candidates.clear_unavailable_candidate("execute", "delegate", agy, now=now)
        response = await mcp_tools.start(handoff_from=predecessor.session_id)
        successor = manager.sessions[response["session_id"]]
        expected_engine = "agy" if case == "quota_expired" else "claude"
        assert successor.engine == expected_engine
        assert len(agy_backend.start_calls) == (2 if case == "quota_expired" else 1)
        assert len(claude_backend.start_calls) == (0 if case == "quota_expired" else 1)


def test_prepare_and_compose_prompt_include_collected_wait_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path
) -> None:
    """前任がagents-waitで回収済みの子の結果の所在を、record_onlyと通常handoffの両本文へ載せる。  pyfltr: allow-comment"""
    del record_extractor
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    handoff = tmp_path / "handoff.md"
    handoff.write_text("進捗と残工程", encoding="utf-8")
    session = state.SessionState(
        "codex-parent",
        str(tmp_path),
        engine="codex",
        model_type="execute",
        status="completed",
        prompt=f"原依頼\n引き継ぎ記録先: {handoff}",
    )

    empty_record = session_handoff.prepare_prompt(session, record_only=True)
    assert "前任が回収済みの子の結果" not in empty_record

    wait_dir = session_handoff.managed_temp.resolve_session_temp(session.session_id) / "agents-wait"
    wait_dir.mkdir(parents=True, exist_ok=True)
    first_child = wait_dir / "child-alpha.md"
    second_child = wait_dir / "child-alpha-2.md"
    other_child = wait_dir / "child-beta.md"
    ignored = wait_dir / "notes.txt"
    first_child.write_text("レビュー1", encoding="utf-8")
    second_child.write_text("レビュー2", encoding="utf-8")
    other_child.write_text("レビュー3", encoding="utf-8")
    ignored.write_text("対象外", encoding="utf-8")

    record_prompt = session_handoff.prepare_prompt(session, record_only=True)
    full_prompt = session_handoff.prepare_prompt(session, record_only=False)
    for body in (record_prompt, full_prompt):
        assert "前任が回収済みの子の結果（`agents-wait`）:" in body
        assert f"- child-alpha: {first_child.resolve()}" in body
        assert f"- child-alpha: {second_child.resolve()}" in body
        assert f"- child-beta: {other_child.resolve()}" in body
        assert "notes.txt" not in body
