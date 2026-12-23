import json
import pathlib
from types import SimpleNamespace
from typing import Any

# SDK入出力からManagerの状態通知までを通すため、内部の同期点を共有する。
import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import (
    claude,
    launch_prompts,
    launch_requests,
    launch_requests_materials,
    manager,
    result_contract,
    state,
)
from agent_toolkit._atk import config
from agent_toolkit._common import delegated_session, task_documents
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    QueueClaudeClient,
    ResultMessage,
    SystemMessage,
    install_backend,
)


def _reader_request(tmp_path):
    paths = [str(tmp_path / name) for name in ("first.md", "second.md")]
    for path in paths:
        pathlib.Path(path).write_text("# 対象\n本文\n", encoding="utf-8")
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "reader-fit-review")
    _, prompt, kind, _ = launch_requests.task_document_request(
        str(role),
        {
            "成果物": json.dumps(paths),
            "種別": "エージェント向け文書",
            "読者像": "実行担当",
            "修正範囲": "新規の全文",
            "比較資料": json.dumps([{"比較元本文": "新規", "今回差分": "全文", "現行本文": path} for path in paths]),
        },
    )
    blocks = [
        f"- 成果物: {path}\n  完了状態: completed\n  比較資料: 新規・全文\n  判定: 指摘なし\n  根拠: 本文と呼出先を照合済み"
        for path in paths
    ]
    return paths, prompt, kind, blocks


@pytest.mark.parametrize(
    "case",
    ["valid", "hard-break", "missing", "duplicate", "collection", "unknown", "no-state", "blocked", "blocked-overall"],
)
@pytest.mark.asyncio
async def test_reader_fit_requires_individual_completion(tmp_path, case):
    paths, prompt, kind, blocks = _reader_request(tmp_path)
    session = state.SessionState("reader-fit", str(tmp_path), prompt=prompt, launch_kind=kind)
    if case == "blocked":
        session.result_contract_recovery_consumed = True
    if case == "missing":
        blocks.pop()
    elif case == "duplicate":
        blocks.append(blocks[0])
    elif case == "collection":
        blocks = ["- 成果物: " + json.dumps(paths) + "\n  完了状態: completed\n  判定: 全件確認済み"]
    elif case == "unknown":
        blocks[1] = blocks[1].replace(paths[1], str(tmp_path / "outside.md"))
    elif case == "no-state":
        blocks[1] = blocks[1].replace("  完了状態: completed\n", "")
    elif case.startswith("blocked"):
        blocks[1] = (
            blocks[1]
            .replace("完了状態: completed", "完了状態: blocked")
            .replace(
                "  判定: 指摘なし",
                "  続行できない区分: inaccessible_input\n  続行できない理由: 比較資料の提供元へ再取得を求める",
            )
        )
    overall = "" if case == "blocked" else "状態: completed\n"
    message = overall + "未解決の指摘数: 0\n対象別の判定と証拠:\n" + "\n".join(blocks) + "\n新しい要件: なし"
    if case == "hard-break":
        message = "\n".join(line + "  " for line in message.splitlines())
    result: dict[str, Any] = {"status": "completed", "agent_message": message, "error": None}
    valid = case in {"valid", "hard-break", "blocked"}
    assert result_contract.hold_invalid_result(session, result) is not valid
    if valid:
        assert session.pending_result is None
    else:
        assert session.pending_result == result
        assert session.result_contract_recovery_reason
        session.result_contract_recovery_consumed = True
        session.clear_hold()
        assert not result_contract.hold_invalid_result(session, result)
        assert result["status"] == "failed"
        assert result["agent_message"] == message
        error = result["error"]
        assert isinstance(error, dict)

        assert "resultContract" in error


@pytest.mark.parametrize("supplement", [None, "補足にある欄名は入力にしない。\n成果物: 対象外"])
@pytest.mark.parametrize("returned", ["updated", "previous"])
def test_reader_fit_retarget_continuation_updates_target_set(tmp_path, returned, supplement):
    paths, prompt, kind, blocks = _reader_request(tmp_path)
    added = tmp_path / "third.md"
    added.write_text("# 追加対象\n本文\n", encoding="utf-8")
    updated = [paths[1], str(added)]
    followup = launch_requests.continuation_prompt(
        prompt,
        (),
        instruction="対象を更新して再レビューせよ",
        extra_params={"成果物": json.dumps(updated), "レビュー種別": "再レビュー"},
        supplement=supplement,
    )
    # 担当のプロセスは、組み立て済みの本文をもう一度同じ検査に通す。  pyfltr: allow-comment
    assert launch_requests.continuation_prompt(prompt, (), prompt=followup) == followup
    session = state.SessionState("reader-fit", str(tmp_path), prompt=prompt, launch_kind=kind, followup_prompts=(followup,))
    if returned == "updated":
        blocks = [blocks[1], blocks[1].replace(paths[1], str(added))]
    message = "状態: completed\n未解決の指摘数: 0\n対象別の判定と証拠:\n" + "\n".join(blocks) + "\n新しい要件: なし"
    result: dict[str, Any] = {"status": "completed", "agent_message": message, "error": None}
    assert result_contract.hold_invalid_result(session, result) is (returned == "previous")


@pytest.mark.parametrize("entry", ["start", "continuation"])
def test_newline_separated_targets_are_kept_as_a_set(tmp_path: pathlib.Path, entry: str) -> None:
    """改行で区切った`成果物`を、起動でも追送でも受け付け、返却の照合でも同じ集合として読む。  pyfltr: allow-comment"""
    paths = [str(tmp_path / name) for name in ("first file.md", "second.md")]
    for path in paths:
        pathlib.Path(path).write_text("# 対象\n本文\n", encoding="utf-8")
    lines = f"\n{paths[0]}\n\n{paths[1]}\n"
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "reader-fit-review")

    def launch(value: str) -> str:
        materials = [{"比較元本文": "新規", "今回差分": "全文", "現行本文": path} for path in paths]
        params = {"成果物": value, "種別": "文書", "読者像": "実行担当", "修正範囲": "新規の全文"}
        return launch_requests.task_document_request(
            str(role), {**params, "比較資料": json.dumps(materials, ensure_ascii=False)}
        )[1]

    def retarget(value: str) -> str:
        return launch_requests.continuation_prompt(
            launch(json.dumps(paths)),
            (),
            instruction="対象を更新して再レビューせよ",
            extra_params={"成果物": value, "レビュー種別": "再レビュー"},
        )

    send = launch if entry == "start" else retarget
    (line,) = [line for line in send(lines).splitlines() if line.startswith("成果物: ")]
    assert launch_requests_materials.reader_fit_targets(line.removeprefix("成果物: ")) == paths
    for rejected in (f"{paths[0]}\n{paths[0]}", f"{paths[0]}\n{tmp_path / 'missing.md'}"):
        with pytest.raises(result_contract.ActionableError):
            send(rejected)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("[]", "空でないパス配列ではありません"),
        ("[1]", "空でないパス配列ではありません"),
        ("duplicate", "重複があります"),
        ("[壊れたJSON", "JSONを読めません"),
    ],
)
def test_reader_fit_malformed_targets_name_relaunch_by_delegator(tmp_path, monkeypatch, value, reason):
    paths, prompt, kind, blocks = _reader_request(tmp_path)
    if value == "duplicate":
        value = json.dumps([paths[0], paths[0]])
        # pyfltr: allow-comment 継続の入力は重複を受け付けず、担当へ届く前に委譲元へ直し方を返す。
        with pytest.raises(result_contract.ActionableError) as raised:
            launch_requests.continuation_prompt(
                prompt, (), instruction="対象を更新して再レビューせよ", extra_params={"成果物": value}
            )
        assert "重複があります" in str(raised.value) and "重複の無い" in raised.value.next_action
    session = state.SessionState("reader-fit", str(tmp_path), prompt=prompt, launch_kind=kind)
    monkeypatch.setattr(result_contract, "_current_named_input", lambda *_args: value)
    message = "状態: completed\n未解決の指摘数: 0\n対象別の判定と証拠:\n" + "\n".join(blocks)
    returned = result_contract.invalid_result_reason(session, {"status": "completed", "agent_message": message, "error": None})
    assert returned is not None and reason in returned
    assert "委譲元が`成果物`を直して`start`で起動し直す" in returned


@pytest.mark.parametrize("idle_after_result", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
async def test_reader_fit_recovery_receives_complete_resubmission(tmp_path, monkeypatch, idle_after_result):
    _paths, prompt, kind, blocks = _reader_request(tmp_path)
    final = "状態: completed\n対象別の判定と証拠:\n" + "\n".join(blocks)
    incomplete = "状態: completed\n対象別の判定と証拠:\n" + blocks[0]
    client = QueueClaudeClient(
        [
            [SystemMessage("reader-parent"), AssistantMessage(incomplete), ResultMessage(incomplete)]
            + ([claude_agent_sdk.SystemMessage("session_state_changed", {"state": "idle"})] if idle_after_result else []),
            [AssistantMessage(final), ResultMessage(final)],
        ]
    )
    publications = []
    monkeypatch.setattr(state, "_TERMINAL_LISTENERS", {lambda session: publications.append(session.agent_message)})
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "model", "high")])
    # SDKの入出力だけを代用し、結果検査・形式回復・再提出の公開は実装を通す。
    async with (
        manager.AgentsServerManager(None) as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: client) as backend,
    ):
        monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
        install_backend(owner, "claude", backend)
        started = await owner.start("execute", prompt, str(tmp_path), launch_kind=kind)
        session = owner.sessions[started["session_id"]]
        async with owner._condition:
            await owner._condition.wait_for(lambda: session.result_available or session.result_contract_recovery_pending)
        result = await owner.wait()
        if result["status"] == "running":
            async with owner._condition:
                await owner._condition.wait_for(lambda: session.result_available)
            result = await owner.wait()
        assert result["status"] == "completed" and result["agent_message"] == final
        assert len(client.queries) == 2 and session.result_contract_recovery_consumed

        assert client.queries[1].count(delegated_session.FINAL_RESPONSE_NOTICE) == 1
        assert not session.pending_result and not session.result_contract_recovery_reason
        assert publications and all(message == final for message in publications)
    assert client.disconnected and client.readers == 0
