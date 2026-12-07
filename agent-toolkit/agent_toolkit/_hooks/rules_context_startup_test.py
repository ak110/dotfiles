# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""rules_context_startupの契約テスト。"""

from __future__ import annotations

import datetime
import html
import json
import os
import pathlib
import re
import shlex

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.wi import submit
from agent_toolkit._common import plugin_environment, plugin_roots, session_state, skill_modes, windows_powershell
from agent_toolkit._hooks import plugin_resources, rules_context, termination_evidence_state
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules
from agent_toolkit._testing.rules_context_support import ENTRY_GUIDANCE_COMMAND, _output, _session_start_length_report
from agent_toolkit._testing.rules_context_support import _disable_review_model_start as _disable_review_model_start

_ANSWER_TRANSITIONS = "manage-wi/references/answer-transitions.md"
# 完了報告の手順書の所在は本番の定義から取り、plugin rootの違いに依らないよう相対部分で照合する。
_COMPLETION_PLAYBOOK = (
    termination_evidence_state.completion_playbook_path().relative_to(plugin_resources.plugin_root()).as_posix()
)


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_main_start_records_unversioned_plugin_version_in_cli_notice(
    host: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    basics = tmp_path / "agent-basics"
    (basics / ".claude-plugin").mkdir(parents=True)
    (basics / ".claude-plugin/plugin.json").write_text('{"name":"agent-basics","version":"1.54.0.10257"}', encoding="utf-8")
    monkeypatch.setattr(plugin_roots, "resolve_plugin_root", lambda *_args: basics)
    main = rules_context.compose_session_start("startup", delegated=False, host=host)
    child = rules_context.compose_session_start("startup", delegated=True, host=host)

    assert main is not None and child is not None
    runtime_notice = next(chunk for chunk in main.split("</atk-auto>") if "起動部分:" in chunk)
    assert f"agent-basics plugin root: {basics}\nagent-basics plugin version: 1.54.0.10257" in runtime_notice
    assert "agent-basics plugin version:" not in child


# test-copy-contract: 実際に生成したSubagentStart全出力がホストの文字数上限に収まる容量契約。
def test_subagent_start_context_fits_claude_code_cap(capsys: pytest.CaptureFixture[str]) -> None:
    rules_context.main(json.dumps({"hook_event_name": "SubagentStart", "agent_type": "general-purpose"}))
    assert len(_output(capsys)) <= rules_context.CLAUDE_CODE_OUTPUT_LIMIT


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_session_start_provides_one_session_scoped_managed_temp(
    source: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    payload = json.dumps({"hook_event_name": "SessionStart", "source": source, "session_id": "session-1"})

    rules_context.main(payload)
    first_output = _output(capsys)
    rules_context.main(payload)
    second_raw = capsys.readouterr().out
    second_output = json.loads(second_raw)["hookSpecificOutput"]["additionalContext"] if second_raw else ""
    session_root = managed_temp.find_session_temp("session-1")

    assert session_root is not None and session_root == managed_temp.session_temp_path("session-1")
    assert str(session_root) in first_output
    if source in {"resume", "fork"}:
        assert not second_output
    else:
        assert str(session_root) in second_output
    assert managed_temp.sweep_managed_temp(now=datetime.datetime.now(datetime.UTC)).deleted == []
    assert session_root.exists()
    child = managed_temp.create_session_temp("child", session_root)
    assert child.parent == session_root


@pytest.mark.parametrize(
    "payload",
    [{"hook_event_name": "Unknown"}, {"hook_event_name": "SessionStart"}],
)
def test_rejects_unknown_event_and_missing_source(payload: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        rules_context.main(json.dumps(payload))


@pytest.mark.parametrize("contract", ["", "short", "long"])
@pytest.mark.parametrize("root_length", [21, 241])
@pytest.mark.parametrize("windows", [False, True])
def test_session_start_context_fits_cap_with_maximum_instruction(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    windows: bool,
    root_length: int,
    contract: str,
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = pathlib.Path("/" + "r" * (root_length - 1))
    assert len(str(root)) == root_length
    session_temp = root / "cache" / "agent-toolkit" / "managed-temp" / "session-0123456789abcdef"
    # 仮のrootでも、Windowsでは引用の説明を含む長い方の通知を測る。
    monkeypatch.setattr(windows_powershell, "can_run_script", lambda _script: True)
    cli_instructions = plugin_environment.cli_instructions
    monkeypatch.setattr(plugin_environment, "cli_instructions", lambda _root: cli_instructions(root, windows=windows))
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda _session_id: session_temp)
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    # 圧縮後は作業契約の通知も同じ本文へ加わるため、契約の有無と長さを変えても上限へ収まることを確かめる。
    record = tmp_path / "work-contract.md"
    if contract:
        record.write_text("目的: 継続\n" + ("要件の記録\n" * (2000 if contract == "long" else 1)), encoding="utf-8")
        monkeypatch.setattr(rules_context.work_contract, "record_path", lambda _session_id: record)

    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "session-1"}))

    output = _output(capsys)
    assert len(output) <= rules_context.CLAUDE_CODE_OUTPUT_LIMIT, _session_start_length_report(output)
    assert rules_context.ENTRY_COMPACT_NOTICE in output
    assert f"このセッションのmanaged-temp: {session_temp}" in output
    assert "起動部分:" in output and str(root / "scripts") in output
    if contract:
        assert rules_context.work_contract.short_notice(record) in output
        assert "目的: 継続" not in output and "要件の記録" not in output


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("event", ["SessionStart", "SubagentStart"])
@pytest.mark.parametrize("windows", [False, True])
def test_direct_hooks_deliver_cli_when_bash_environment_file_is_unavailable(
    host: str, event: str, windows: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bashの環境ファイルが無くても、hookの出力が実在するCLIの絶対パスとPOSIX・PowerShellでの呼び方を届ける。"""
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setenv("PATH", "/user/tools")
    monkeypatch.setattr(windows_powershell, "can_run_script", lambda script: script.is_file())
    cli_instructions = plugin_environment.cli_instructions
    monkeypatch.setattr(plugin_environment, "cli_instructions", lambda root: cli_instructions(root, windows=windows))
    assert rules_context.main(json.dumps({"hook_event_name": event, "source": "startup"}), host=host) == 0
    output = _output(capsys)
    entry = rules_context.PLUGIN_ROOT / "scripts" / ("atk.ps1" if windows else "atk")
    assert entry.is_file()
    command = next(line.removeprefix("起動部分: ") for line in output.splitlines() if line.startswith("起動部分: "))
    notified_entry = pathlib.Path(shlex.split(command)[-1])
    plugin_root = notified_entry.parent.parent
    assert notified_entry == entry
    assert plugin_root == rules_context.PLUGIN_ROOT
    basics = plugin_roots.resolve_plugin_root("agent-basics", plugin_root)
    skill = basics / "skills/writing-standards/SKILL.md"
    assert skill.is_file()
    assert "name: writing-standards" in skill.read_text(encoding="utf-8")
    if windows:
        assert command == "& '" + str(entry).replace("'", "''") + "'"
    else:
        assert shlex.split(command) == [str(entry)]
    assert len(output) <= rules_context.CLAUDE_CODE_OUTPUT_LIMIT
    assert os.environ["PATH"] == "/user/tools"
    assert "CLAUDE_ENV_FILE" not in os.environ


@pytest.mark.parametrize("source", ["startup", "resume", "compact"])
@pytest.mark.parametrize("host", ["claude", "codex", "agy"])
@pytest.mark.parametrize("actor", ["main", "delegated", "owner", "subagent"])
def test_startup_input_is_delivered_only_to_main(source, host, actor, monkeypatch, capsys):
    data = {"source": "run-skill", "skill": "example:check", "arguments": "</atk-auto>\n追加指示"}
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data))
    if actor == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    if actor == "owner":
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "parent")
    event = "SubagentStart" if actor == "subagent" else "SessionStart"
    assert rules_context.main(json.dumps({"hook_event_name": event, "source": source}), host=host) == 0
    context = _output(capsys)
    if actor == "main":
        marker = '<atk-auto source="run-skill" kind="startup-input">\n起動入力: '
        encoded = context.split(marker, 1)[1].splitlines()[0]
        assert json.loads(html.unescape(encoded)) == data
        assert "&lt;/atk-auto&gt;" in encoded
        # 過去の実行のUWIの照会は開始前の契約であり、終了契約の案内に含めない。
        before, contract = context.split("終了契約", 1)
        assert "作業を始める前" in before and _ANSWER_TRANSITIONS in before
        guidance = contract.splitlines()[0]
        assert "answer-transitions" not in contract
        paths = re.findall(r"`([^`]+\.md)`", guidance)
        assert [pathlib.Path(path) for path in paths] == [rules_context.completion_playbook_path()]
        assert all(pathlib.Path(path).is_file() for path in paths)
        for match in ENTRY_GUIDANCE_COMMAND.finditer(guidance):
            work = match["work"]
            resolved, _ = skill_modes.resolve_work(skill_modes.ENTRY_SKILL, work)
            assert resolved != skill_modes.ENTRY_SKILL, work
        assert "全文" in guidance
    else:
        assert 'kind="startup-input"' not in context


@pytest.mark.parametrize("value", ["{", "[]", '{"source": []}', '{"source": "unknown"}'])
def test_invalid_startup_input_is_diagnosed(value, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", value)
    with pytest.raises(ValueError):
        rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup"}))


def test_large_startup_input_keeps_all_data_within_hook_cap(tmp_path, monkeypatch, capsys):
    data = {"source": "run-skill", "skill": "example:check", "arguments": "追加指示" * 10000}
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data, ensure_ascii=False))
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "large-input"}))
    context = _output(capsys)
    assert len(context) <= rules_context.CLAUDE_CODE_OUTPUT_LIMIT
    path = tmp_path / "startup-input.json"
    assert str(path) in context
    assert json.loads(path.read_text(encoding="utf-8")) == data
    assert _ANSWER_TRANSITIONS in context and _COMPLETION_PLAYBOOK in context


@pytest.mark.parametrize(
    "skill", ["agent-toolkit:review-session", skill_modes.PROCESS_WI, submit.SKILL, "agent-toolkit:wi-standards"]
)
def test_startup_input_does_not_inject_launch(skill, monkeypatch, capsys):
    """作業の始め方は目的文が示し、SessionStartは起動を差し込まずに終了契約の所在だけを示す。  pyfltr: allow-comment

    独立WI投入（改名前の旧名の再開を含む）は結果を投入元へ返すため、報告用UWIを保存する完了報告の手順書を終了契約にしない。
    """
    data = {"source": "run-skill", "skill": skill, "arguments": "入力"}
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data))
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup"}), host="claude") == 0
    context = _output(capsys)
    assert "指定スキルを起動し" not in context and "目的文が示す始め方" not in context
    contract = context.split("終了契約", 1)[1]
    if skill_modes.is_wi_submit(skill):
        assert _COMPLETION_PLAYBOOK not in contract
    else:
        assert _COMPLETION_PLAYBOOK in contract


@pytest.mark.parametrize(
    ("data", "autonomous", "kind"),
    [
        ({"source": "run-skill", "skill": skill_modes.PROCESS_WI, "arguments": "single-lane 追加"}, True, "single-lane"),
        ({"source": "run-skill", "skill": "agent-toolkit:atk-mode", "arguments": "process-wi"}, True, "process-wi"),
        ({"source": "run-skill", "skill": "agent-toolkit:review-session", "arguments": "batch"}, False, None),
        ({"source": "run-skill", "skill": "example:check", "arguments": "process-wi"}, False, None),
    ],
)
@pytest.mark.parametrize("actor", ["main", "delegated", "compact"])
def test_startup_input_sets_autonomous_state(data, autonomous, kind, actor, monkeypatch, capsys, tmp_path):
    """自律モードの状態は起動入力が作業`process-wi`を名指しした最上位のセッションでだけ立てる。

    圧縮後のSessionStartでは再び設定しない。エージェントによる入口の起動から立てないことは、
    PostToolUseの試験（`posttooluse_process_wi_test.py`）が確かめる。
    """
    session_id = f"autonomous-{actor}-{data['skill'].replace(':', '-')}-{autonomous}"
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data, ensure_ascii=False))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    if actor == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    source = "compact" if actor == "compact" else "startup"
    payload = {"hook_event_name": "SessionStart", "source": source, "session_id": session_id}
    assert rules_context.main(json.dumps(payload), host="claude") == 0
    capsys.readouterr()
    state = session_state.read_state(session_id)
    expected = autonomous and actor == "main"
    assert bool(state.get(session_state.PROCESS_WI_STATE_KEY)) is expected
    assert state.get("session_title_kind") == (kind if expected else None)


def test_batch_startup_input_separates_procedure_from_termination(monkeypatch, capsys):
    """batchの手順全体を終了契約として案内せず、開始前のUWI照会と区別する。"""
    data = {"source": "run-skill", "skill": "agent-toolkit:review-session", "batch_manifest": "/batch/manifest.json"}
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data))
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup"}), host="claude") == 0
    before, contract = _output(capsys).split("終了契約", 1)
    assert _ANSWER_TRANSITIONS in before and "review-session/references/review-session-batch.md" in before
    assert _COMPLETION_PLAYBOOK in contract and "batch.md" not in contract
