"""rules_contextの契約テスト。"""

from __future__ import annotations

import json
import pathlib
import re
import shlex
import time

import pytest

from agent_toolkit._atk import usage_control
from agent_toolkit._atk.loop import periodic, supervisor_lines
from agent_toolkit._common import plugin_environment, usage_allocation, usage_observation
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._hooks import notice_render, notice_text, rules_context, rules_context_codex
from agent_toolkit._testing.hook_input_contract import build_hook_input
from agent_toolkit._testing.rules_context_support import _disable_review_model_start as _disable_review_model_start
from agent_toolkit._testing.rules_context_support import _output


@pytest.mark.parametrize("source", ("startup", "resume", "clear", "compact", "fork"))
@pytest.mark.parametrize("temp_failure", (False, True))
def test_session_start_delivers_current_conversation_identity(
    source: str,
    temp_failure: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)

    def make_temp(*_args: object, **_kwargs: object) -> pathlib.Path:
        if temp_failure:
            raise OSError("一時領域を作成できません")
        return tmp_path

    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", make_temp)
    for session in ("conversation-a", "conversation-b"):
        transcript = str(tmp_path / f"{session}.jsonl")
        rules_context.main(
            json.dumps(
                build_hook_input(
                    "SessionStart",
                    source=source,
                    session_id=session,
                    transcript_path=transcript,
                )
            )
        )
        output = _output(capsys)
        assert f"--transcript {shlex.quote(transcript)}" in output
        if source != "compact":
            assert output.count(f"--transcript {shlex.quote(transcript)}") == 1
        else:
            assert "このセッションの原文が必要な場合" not in output
        other = "conversation-b" if session == "conversation-a" else "conversation-a"
        assert str(tmp_path / (other + ".jsonl")) not in output
        assert not any(line.startswith(("この会話のセッションID:", "この会話のtranscript:")) for line in output.splitlines())


@pytest.mark.parametrize("host,delegated", (("claude", True), ("codex", False), ("codex", True)))
def test_conversation_identity_notice_is_limited_to_claude_main(
    host: str,
    delegated: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Claude委譲先とCodexへメイン自身の記録取得の通知を配送しない。"""
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args, **_kwargs: tmp_path)
    rules_context.main(
        json.dumps(
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "session_id": "conversation-a",
                "transcript_path": str(tmp_path / "conversation-a.jsonl"),
            }
        ),
        host=host,
    )
    raw = capsys.readouterr().out
    output = json.loads(raw)["hookSpecificOutput"]["additionalContext"] if raw else ""
    assert "この会話のセッションID:" not in output
    assert "この会話のtranscript:" not in output


def _document_references(output: str) -> set[str]:
    return set(re.findall(r"[^\s`「」（）]+\.md", output))


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_session_start_carries_no_rule_bodies_and_only_expected_document_references(
    source: str, host: str, delegated: bool, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": source}), host=host)
    output = _output(capsys)
    assert 'kind="rules-' not in output
    assert _document_references(output) <= {
        "agent-toolkit:run-commands/SKILL.md",
        "agent-toolkit:confirm-with-user/SKILL.md",
        "agent-toolkit:confirm-with-user/references/presentation.md",
        "agent-toolkit:host-codex/SKILL.md",
        str(rules_context.SUBAGENT_PLAYBOOK_PATH),
    }
    announced = plugin_environment.cli_instructions(rules_context.PLUGIN_ROOT) in output
    assert announced is not (delegated and host == "claude")


_DELEGATED_ENVIRONMENTS = [None, ("AGENT_TOOLKIT_DELEGATED_SESSION", "1"), ("AGENT_TOOLKIT_OWNER_SESSION", "owner")]


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("run_skill", [False, True])
@pytest.mark.parametrize("entrypoint", [None, "cli", "sdk-cli"])
@pytest.mark.parametrize("agent_id", [None, "builtin-child"])
@pytest.mark.parametrize("environment", _DELEGATED_ENVIRONMENTS)
@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_session_start_delegated_requests_reread_only_after_compaction(
    environment: tuple[str, str] | None,
    source: str,
    agent_id: str | None,
    host: str,
    run_skill: bool,
    entrypoint: str | None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """委譲先へは圧縮の後だけ、起動の本文の原本と役割文書の読み直しを1行で求める。メインへは渡さない。

    委譲先は`agents_server`の環境変数か、組み込みの委譲機能の子が入力に持つ`agent_id`で判定する。
    委譲先の起動時は起動の本文かSubagentStartが入口を届けるため、案内を重ねない。
    """
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_RUN_SKILL_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    if run_skill:
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run")
    if entrypoint is not None:
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    if environment is not None:
        monkeypatch.setenv(*environment)
    payload = {"hook_event_name": "SessionStart", "source": source} | ({"agent_id": agent_id} if agent_id else {})
    handler = rules_context.main if host == "claude" else rules_context_codex.main
    handler(json.dumps(payload))
    output = _output(capsys)
    delegated = environment is not None or agent_id is not None
    without_screen = run_skill or entrypoint == "sdk-cli"
    interactive = host == "claude" and not delegated and not without_screen
    assert ("send_to_user" in output) == interactive
    assert ("「確認要否の判定」だけで決め" in output) == interactive
    assert (re.search(r"操作の承認[^。]*AskUserQuestion", output) is not None) == interactive
    assert ("ユーザー向けの本文は最終応答に書いてください" in output) == (host == "claude" and not delegated and without_screen)
    assert output.count(notice_text.DELEGATED_COMPACT_NOTICE) == (1 if delegated and source == "compact" else 0)
    # 組み込みの子はシステムプロンプトで受け取らないため、SessionStartで届ける。  # pyfltr: allow-comment
    in_system_prompt = host == "claude" and environment is not None and agent_id is None
    assert ("起動部分: " in output) is not in_system_prompt
    if delegated:
        assert rules_context.ENTRY_START_NOTICE not in output
        assert rules_context.ENTRY_COMPACT_NOTICE not in output
    notice = rules_context.delegated_compact_notice(None).body
    assert "\n" not in notice
    assert str(rules_context.SUBAGENT_PLAYBOOK_PATH) in notice
    assert rules_context.SUBAGENT_PLAYBOOK_PATH.is_file()


def test_builtin_child_compaction_keeps_main_records_and_points_to_its_own_temp(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args, **_kwargs: tmp_path)

    def unexpected(*_args, **_kwargs):
        pytest.fail("子の圧縮でメインの会話の要約を作った")

    monkeypatch.setattr(rules_context, "_compaction_notice", unexpected)
    session_id = "builtin-child-compact"
    main_notice, child_notice = "pretooluse|main|notice", "pretooluse|child-1|notice"
    update_state(
        session_id,
        lambda _state: {
            "notice_fingerprints": {main_notice: ["main"], child_notice: ["child"]},
        },
    )
    transcript = tmp_path / "main-transcript.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    payload = {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": session_id,
        "agent_id": "child-1",
        "transcript_path": str(transcript),
    }
    assert rules_context.main(json.dumps(payload)) == 0
    output = _output(capsys)
    state = read_state(session_id)
    assert state["notice_fingerprints"][main_notice] == ["main"]
    assert child_notice not in state["notice_fingerprints"]
    assert f"このサブエージェント専用の一時領域: {tmp_path / 'agent-child-1'}" in output
    assert "--conversation-digest" not in output
    assert not (tmp_path / "compaction-digest").exists()
    assert notice_text.DELEGATED_COMPACT_NOTICE in output


# test-copy-contract: 主体種別・委譲環境・ホストを変えても、サブエージェントへは入口の所在の1行だけを配送する契約。
@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "general-purpose", "plan-reviewer"])
@pytest.mark.parametrize("environment", [None, "delegated", "owner"])
@pytest.mark.parametrize("host", ["claude", "codex"])
def test_subagent_start_points_to_subagent_entry_without_rule_bodies(
    agent_type: str,
    environment: str | None,
    host: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    if environment == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    elif environment == "owner":
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner")
    handler = rules_context.main if host == "claude" else rules_context_codex.main
    handler(json.dumps({"hook_event_name": "SubagentStart", "agent_type": agent_type}))
    output = _output(capsys)
    entry = notice_render.subagent_entry(playbook=str(rules_context.SUBAGENT_PLAYBOOK_PATH)).body
    assert _notice_lines(output, entry) == [entry]
    assert str(rules_context.SUBAGENT_PLAYBOOK_PATH) in entry
    assert rules_context.SUBAGENT_PLAYBOOK_PATH.is_file()
    assert 'kind="rules-' not in output
    assert _document_references(output) == {"agent-toolkit:run-commands/SKILL.md", str(rules_context.SUBAGENT_PLAYBOOK_PATH)}
    assert rules_context.ENTRY_START_NOTICE not in output


def _notice_lines(output: str, notice: str) -> list[str]:
    block = next(block for block in output.split("<atk-auto ")[1:] if notice in block)
    return block.split(">\n", 1)[1].split("\n</atk-auto>", 1)[0].split("\n")


@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("source", ["startup", "clear", "compact", "resume", "fork"])
def test_session_start_guides_main_to_entry_with_one_line(
    host: str, source: str, delegated: bool, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": source}), host=host)
    output = _output(capsys)
    expected = (
        None
        if delegated
        else {
            "startup": rules_context.ENTRY_START_NOTICE,
            "clear": rules_context.ENTRY_START_NOTICE,
            "compact": rules_context.ENTRY_COMPACT_NOTICE,
        }.get(source)
    )
    for notice in (rules_context.ENTRY_START_NOTICE, rules_context.ENTRY_COMPACT_NOTICE):
        assert output.count(notice) == (1 if notice == expected else 0)
    reading_guidance = ("範囲を分けて別のセルで読み", "上限に収まる範囲でまとめて", "「出力の上限と省略時の取り直し」")
    for requirement in reading_guidance:
        assert (requirement in output) is (expected is not None and host == "codex")
    if expected is None:
        return
    assert "\n" not in expected and "agent-toolkit:atk-mode" in expected

    one_line_notices = {rules_context.ENTRY_START_NOTICE, rules_context.ENTRY_COMPACT_NOTICE}
    assert set(_notice_lines(output, expected)) <= one_line_notices
    entry = (rules_context.PLUGIN_ROOT / "skills" / "atk-mode" / "SKILL.md").read_text(encoding="utf-8")
    headings = [line for line in entry.split("\n---\n", 1)[1].splitlines() if line.startswith("#")]
    assert headings and not any(f"\n{heading}\n" in output for heading in headings)


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("agent_id", [None, "builtin-child"])
def test_delegated_compaction_points_to_its_own_records(
    agent_id: str | None,
    host: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_toolkit._hooks import work_contract

    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    session_id = f"own-contract-{host}-{agent_id}"
    record = tmp_path / "work-contract.md"
    request = tmp_path / "startup-request.md"
    request.write_text("目的X を達成する\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: record)
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": session_id} | (
        {"agent_id": agent_id} if agent_id else {}
    )
    (rules_context.main if host == "claude" else rules_context_codex.main)(json.dumps(payload))
    output = _output(capsys)
    assert (str(request) in output) == (agent_id is None)
    assert str(record) not in output, "作っていない作業契約を案内する"


@pytest.mark.parametrize("mode", ("false", "true"))
def test_session_start_aligns_user_settings_code_mode_once(
    mode: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CODE_MODE", mode)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args, **_kwargs: tmp_path)
    expected = "0" if mode == "false" else "1"
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1" if expected == "0" else "0", "OTHER": "x"}}),
        encoding="utf-8",
    )
    outputs = []
    for session in ("conversation-a", "conversation-b"):
        rules_context.main(
            json.dumps(
                {
                    "hook_event_name": "SessionStart",
                    "source": "startup",
                    "session_id": session,
                    "transcript_path": str(tmp_path / f"{session}.jsonl"),
                }
            )
        )
        outputs.append(_output(capsys))
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": expected, "OTHER": "x"}
    }
    assert f'`"{expected}"`へ書き換えた。素の`claude`では次の起動から反映される。' in outputs[0]
    assert "claude_code_mode" not in outputs[1]


def test_stopped_only_until_observation_changes(monkeypatch):
    now = [time.time()]
    store = usage_allocation.Store(usage_observation.state_dir(), "fixture", clock=lambda: now[0])
    monkeypatch.setattr(usage_control, "local_store", lambda: store)

    def check(stopped):
        for message in (
            rules_context.compose_session_start("startup", delegated=False, host="codex"),
            supervisor_lines.periodic_line(periodic.Job("queue", periodic.Scope.PLACE), None),
        ):
            assert message and "allocation claim" not in message
            assert ("直すAWIを起こす" in message) is stopped

    def begin():
        snapshot = store.snapshot()
        return store.begin_review(usage_control.review_inputs(snapshot), "process", lambda _: True, snapshot)

    check(False)
    for index in range(3):
        assert begin()
        store.finish_review("process", usage_control.review_inputs(store.snapshot()), "保存なし")
        now[0] += 1799
        assert not begin()
        now[0] += 1
        check(index == 2)
    assert not begin()
    assert usage_control.projection()["automatic_review"]["failure_reason"] == "保存なし"
    observation = usage_allocation.Observation(engine="codex", account="test", observed_at=now[0], windows=())
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(observation,))
    check(False)
    assert begin()
