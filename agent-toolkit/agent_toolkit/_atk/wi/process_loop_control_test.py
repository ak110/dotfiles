import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session, environment
from agent_toolkit._atk.wi import process_loop_control as _pl_control
from agent_toolkit._atk.wi import process_loop_log, process_loop_schedule
from agent_toolkit._common import delegated_session, process_loop_session, runtime_environment, state_paths
from agent_toolkit._testing.process_loop_support import isolate_process_loop_commands


@pytest.fixture(autouse=True)
def _isolate_process_loop_commands(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """外部コマンド・Claude設定・初期値のTTLをユーザー環境から分離する。"""
    isolate_process_loop_commands(monkeypatch, tmp_path)


_PROCESS_LOOP_INSTRUCTION_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_INSTRUCTION"


def test_migrated_coordinator_and_launcher_share_control_files(tmp_path: pathlib.Path) -> None:
    control = tmp_path / "old" / "agent-toolkit"
    launcher = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    launcher.update({"XDG_STATE_HOME": str(control.parent), "LOCALAPPDATA": str(control.parent)})
    migrated = {
        **launcher,
        "XDG_STATE_HOME": str(tmp_path / "new"),
        "LOCALAPPDATA": str(tmp_path / "new"),
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        process_loop_session.CONTROL_ROOT_ENV: str(control),
        process_loop_session.CLAIM_ENV: "migrated",
    }
    with runtime_environment.bind(runtime_environment.CallerContext(launcher, tmp_path)):
        _pl_control.cmd_process_loop_instruct("旧ランチャーからの指示")
    with runtime_environment.bind(runtime_environment.CallerContext(migrated, tmp_path)):
        assert state_paths.state_dir() != control
        assert [item.body for item in process_loop_log.read_instructions()] == ["旧ランチャーからの指示"]
        assert process_loop_schedule.state_path().parent == control
        process_loop_session.prepare_rotation_launch(migrated, "predecessor")
        process_loop_session.claim_process_loop_session("coordinator", migrated)
        process_loop_session.reserve_rotation("coordinator", tmp_path / "handoff.md", migrated)
        _pl_control.cmd_process_loop_abort()
    with runtime_environment.bind(runtime_environment.CallerContext(launcher, tmp_path)):
        assert process_loop_session.claimed_process_loop_session_id(migrated) == "coordinator"
        assert process_loop_session.rotation_handoff("coordinator", migrated) == tmp_path / "handoff.md"
        assert process_loop_log.abort_path().is_file()
        _pl_control.cmd_process_loop_abort_cancel()
    with runtime_environment.bind(runtime_environment.CallerContext(migrated, tmp_path)):
        assert not process_loop_log.abort_path().exists()
        assert process_loop_session.rotation_predecessors("coordinator", state_root=state_paths.state_dir()) == {"predecessor"}


@pytest.mark.parametrize("prelaunch", ["abort", "changed", "spawn-failed", "started"])
def test_migration_reservation_is_consumed_only_after_start(tmp_path: pathlib.Path, prelaunch: str) -> None:
    destination = str(tmp_path / "migrated")
    _pl_control.cmd_process_loop_resume("coordinator", migration_home=destination)
    request = _pl_control.read_resume_request()
    assert request is not None and request.migration_home == destination
    if prelaunch == "abort":
        _pl_control.cmd_process_loop_abort()
    if prelaunch == "changed":
        _pl_control.cmd_process_loop_resume("other", migration_home=destination)
    if prelaunch in {"abort", "changed"}:
        with pytest.raises(_pl_control.ResumeChanged), _pl_control.resume_launch(request.request_id):
            pytest.fail("失効した起動を受理した")
        preserved = _pl_control.read_resume_request()
        assert preserved is not None
        assert preserved.session_id == ("coordinator" if prelaunch == "abort" else "other")
    elif prelaunch == "spawn-failed":
        with pytest.raises(OSError), _pl_control.resume_launch(request.request_id) as claimed:
            assert claimed == request
            raise OSError("起動前の失敗")
        assert _pl_control.read_resume_request() == request
    else:
        with _pl_control.resume_launch(request.request_id) as claimed:
            assert claimed == request
        assert _pl_control.read_resume_request() is None


def test_instruction_append_rejects_duplicate_and_over_limit(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    assert process_loop_log.append_instruction("既存のテストコードを先に読む") == (
        True,
        "保持中の追加指示は1件である",
    )
    appended, summary = process_loop_log.append_instruction("既存のテストコードを先に読む")
    assert appended is False
    assert summary == "同じ本文と出所の追加指示が保持済みである"

    appended, summary = process_loop_log.append_instruction("あ" * process_loop_log.INSTRUCTION_MAX_CHARS)
    assert appended is False
    assert "上限" in summary
    assert process_loop_log.read_instructions() == [process_loop_log.Instruction("既存のテストコードを先に読む")]


def test_instruct_cli_keeps_same_text_from_distinct_sources(monkeypatch, tmp_path, capsys) -> None:
    for name in (*environment.AGENT_ENVIRONMENT_VARIABLES, *delegated_session.CURRENT_CONVERSATION_ENVS):
        monkeypatch.delenv(name, raising=False)
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_RUN_SKILL_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(environment, "is_human_terminal", lambda: True)
    body = "順序を見直す"
    path = process_loop_log.instruction_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")

    def cli(*argv: str) -> None:
        with pytest.raises(SystemExit) as exited:
            atk.main(["wi", "process-loop", *argv], home=tmp_path)
        assert exited.value.code == 0

    cli("instruct", "--from-user", body)
    monkeypatch.setenv("CODEX_THREAD_ID", "session-a")
    cli("instruct", "--from-agent", "agent-toolkit:add-awi-by-user", body)
    cli("instruct", "--from-agent", "agent-toolkit:add-awi-by-user", body)
    monkeypatch.setenv("CODEX_THREAD_ID", "session-b")
    cli("instruct", "--from-agent", "agent-toolkit:review-session", body)
    assert len(process_loop_log.read_instructions()) == 4
    capsys.readouterr()
    cli("status")
    status = capsys.readouterr().out
    assert all(text in status for text in ("出所: 不明", "ユーザーの手入力", "会話: session-a", "会話: session-b"))
    assert status.count(body) == 4

    with process_loop_log.launch_instructions() as delivered:
        assert delivered.count(body) == 4
        assert delivered.count('origin="user"') == 1
        assert delivered.count('origin="agent"') == 2
        assert delivered.count('origin="unknown"') == 1
        assert delivered.count("<forwarded-user-input ") == 1
        assert 'sender-session="session-a"' in delivered
        assert 'sender-action="agent-toolkit:review-session"' in delivered
    assert not path.exists()
    assert not process_loop_log.has_instructions()


def test_versioned_instructions_survive_legacy_append_and_consumption() -> None:
    legacy = process_loop_log.instruction_path()
    assert process_loop_log.append_instruction("新しい本文", origin="agent", session_id="sender")[0]
    assert not legacy.exists()
    legacy.write_text("旧版で追記", encoding="utf-8")
    assert legacy.read_text(encoding="utf-8") == "旧版で追記"
    legacy.unlink()
    assert process_loop_log.has_instructions()
    legacy.write_text("次の旧本文", encoding="utf-8")

    with pytest.raises(RuntimeError), process_loop_log.launch_instructions():
        raise RuntimeError("起動失敗")
    with process_loop_log.launch_instructions() as body:
        assert body.count("新しい本文") == body.count("次の旧本文") == 1
        assert 'sender-session="sender"' in body
        assert 'origin="unknown"' in body
    assert not process_loop_log.has_instructions()


@pytest.mark.parametrize(("legacy_present", "sourced_present"), [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize("operation", ["delivery", "cancel"])
def test_instruction_consumption_preserves_all_on_stage_failure(
    monkeypatch: pytest.MonkeyPatch, legacy_present: bool, sourced_present: bool, operation: str
) -> None:
    legacy = process_loop_log.instruction_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    if legacy_present:
        legacy.write_text("以前の本文", encoding="utf-8")
    if sourced_present:
        process_loop_log.append_instruction("新しい本文", origin="agent", session_id="sender")
    before = process_loop_log.read_instructions()
    original_replace = pathlib.Path.replace

    def consume() -> str | int:
        if operation == "cancel":
            return process_loop_log.discard_instructions()
        with process_loop_log.launch_instructions() as body:
            return body

    for fail_path in (legacy, process_loop_log.sourced_instruction_path()):
        if not fail_path.exists():
            continue

        def fail_replace(path: pathlib.Path, target: pathlib.Path, rejected: pathlib.Path = fail_path) -> pathlib.Path:
            if path == rejected:
                raise PermissionError("隔離した移動失敗")
            return original_replace(path, target)

        with monkeypatch.context() as patch:
            patch.setattr(pathlib.Path, "replace", fail_replace)
            with pytest.raises(PermissionError, match="隔離した移動失敗"):
                consume()
        assert process_loop_log.read_instructions() == before

    expected = len(before) if operation == "cancel" else "\n\n".join(item.render() for item in before)
    assert consume() == expected
    assert consume() == (0 if operation == "cancel" else "")


@pytest.mark.parametrize(
    ("legacy_present", "sourced_present", "exit_after"),
    [
        (True, False, 1),
        (False, True, 1),
        (True, True, 1),
        (True, True, 2),
        (True, True, 0),
    ],
)
def test_instruction_pending_batch_survives_launcher_exit_before_delivery(
    legacy_present: bool, sourced_present: bool, exit_after: int
) -> None:
    legacy = process_loop_log.instruction_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    if legacy_present:
        legacy.write_text("以前の本文", encoding="utf-8")
    if sourced_present:
        process_loop_log.append_instruction("新しい本文", origin="agent", session_id="sender")
    before = process_loop_log.read_instructions()
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
from agent_toolkit._atk.wi.process_loop_log import launch_instructions
original = Path.replace
remaining = int(sys.argv[1])
def replace(source, destination):
    global remaining
    original(source, destination)
    remaining -= 1
    if not remaining:
        os._exit(73)
Path.replace = replace
with launch_instructions():
    os._exit(73)
""",
            str(exit_after),
        ],
        env={**os.environ, "LOCALAPPDATA": str(legacy.parent.parent), "XDG_STATE_HOME": str(legacy.parent.parent)},
        check=False,
        timeout=10,
    )
    assert child.returncode == 73
    assert process_loop_log.read_instructions() == before
    with process_loop_log.launch_instructions() as body:
        assert body == "\n\n".join(item.render() for item in before)
    assert process_loop_log.read_instructions() == []


@pytest.mark.parametrize("starting_process", [False, True])
def test_instruction_commit_failure_distinguishes_delivered_process(
    monkeypatch: pytest.MonkeyPatch, starting_process: bool
) -> None:
    assert process_loop_log.append_instruction("次回に渡す")[0]
    original_replace = pathlib.Path.replace

    def fail_commit(path: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
        if path.suffix == ".pending":
            raise PermissionError("消費の確定に失敗")
        return original_replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "replace", fail_commit)
        if starting_process:
            with process_loop_log.launch_instructions(starting_process=True) as body:
                child = subprocess.check_output(
                    [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.argv[1].encode('utf-8'))", body],
                    timeout=10,
                )
                assert "次回に渡す" in child.decode()
            assert not process_loop_log.read_instructions()
        else:
            with pytest.raises(PermissionError), process_loop_log.launch_instructions():
                pass
            assert len(process_loop_log.read_instructions()) == 1

    assert process_loop_log.append_instruction("別の本文")[0]
    with process_loop_log.launch_instructions() as body:
        assert "別の本文" in body
        assert ("次回に渡す" in body) is not starting_process
    assert not process_loop_log.has_instructions()


def test_agent_with_conversation_id_cannot_mark_message_from_user(monkeypatch) -> None:
    monkeypatch.setattr(environment, "is_human_terminal", lambda: True)
    monkeypatch.setenv("CODEX_THREAD_ID", "session-test")
    with pytest.raises(ValueError, match="対話端末"):
        _pl_control.cmd_process_loop_instruct("本文", from_user=True)
    assert not process_loop_log.read_instructions()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("あ" * (process_loop_log.INSTRUCTION_MAX_CHARS + 1), "instruct-cancel"),
        ("   ", "本文を記入して再実行する"),
    ],
    ids=["over-limit", "blank"],
)
def test_instruct_rejection_reports_next_action(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    expected: str,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    with pytest.raises(SystemExit) as exc_info:
        _pl_control.cmd_process_loop_instruct(body)  # pylint: disable=protected-access

    assert exc_info.value.code == 1
    stderr = capsys.readouterr().err
    assert stderr.startswith("失敗: 追加指示を保持しなかった: ")
    assert expected in stderr.split("\n次の操作: ", 1)[1]


def test_instructions_are_consumed_once(monkeypatch, tmp_path) -> None:
    """起動失敗時は指示を保持し、成功した次の起動だけへ配送する。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    process_loop_log.append_instruction("1件目")
    process_loop_log.append_instruction("2件目")

    with pytest.raises(OSError), process_loop_log.launch_instructions():
        raise OSError("CLIを起動できない")
    assert [item.body for item in process_loop_log.read_instructions()] == ["1件目", "2件目"]
    with process_loop_log.launch_instructions() as consumed:
        assert consumed.count('origin="unknown"') == 2
        assert consumed.index("1件目") < consumed.index("2件目")
    assert not process_loop_log.read_instructions()
    with process_loop_log.launch_instructions() as consumed:
        assert not consumed


def test_discard_instructions_reports_count(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    process_loop_log.append_instruction("1件目")

    assert process_loop_log.discard_instructions() == 1
    assert process_loop_log.discard_instructions() == 0


@pytest.mark.parametrize("constraint", ["once", "abort", "nested", "delegate", "unsupported", "relative"])
def test_rotate_rejects_outside_an_eligible_continuous_coordinator(monkeypatch, tmp_path, constraint) -> None:
    handoff = tmp_path / "handoff.md"
    handoff.write_text("# 引き継ぎ", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "own")
    monkeypatch.setenv(process_loop_session.CLAIM_ENV, "rotation")
    monkeypatch.setattr(agents_exit_session, "identify_current_host", lambda: None if constraint == "unsupported" else object())
    if constraint == "abort":
        _pl_control.cmd_process_loop_abort()
    if constraint == "once":
        monkeypatch.setenv(process_loop_session.ONCE_ENV, "1")
    if constraint == "nested":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other")
    if constraint == "delegate":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    path = handoff.name if constraint == "relative" else str(handoff)
    with pytest.raises(SystemExit, match="1"):
        atk.main(["wi", "process-loop", "rotate", "--handoff-file", path], home=tmp_path)
    assert process_loop_session.rotation_handoff("own", os.environ) is None
