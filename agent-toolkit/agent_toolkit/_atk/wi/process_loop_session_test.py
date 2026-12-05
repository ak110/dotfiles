# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import argparse
import io
import os
import pathlib
import shutil
import subprocess
import time
from typing import Any

import pytest

from agent_toolkit._atk.wi import process_loop as _process_loop
from agent_toolkit._atk.wi import (
    process_loop_checks,
    process_loop_cli_monitor,
    process_loop_log,
    process_loop_observe,
    process_loop_session_argv,
)
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_session as _pl_session
from agent_toolkit._common import context_policy, process_loop_session
from agent_toolkit._common import inherited_venv as _inherited_venv
from agent_toolkit._testing.process_loop_session_support import _isolate_process_loop_commands as _isolate_process_loop_commands


@pytest.mark.parametrize("once", [True, False])
def test_single_run_instruction_survives_usage_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, once: bool
) -> None:
    prompts = []

    def run(args, _cwd, prompt, _env, **_kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            raise _pl_session.ClaudeUsageLimit("retained-session")
        assert args.resume == "retained-session"
        return True

    monkeypatch.setattr(_pl_session, "_run_selected_process_session", run)
    monkeypatch.setattr(
        _pl_session, "select_available_orchestrator", lambda *_args, **_kwargs: ("claude", "test", "low", None, None)
    )
    monkeypatch.setattr(process_loop_log, "append", lambda *_args, **_kwargs: None)

    assert _pl_session.run_process_session(
        argparse.Namespace(once=once),
        tmp_path,
        "巡回",
        {},
        orchestrator="claude",
        model="test",
        effort="low",
        resume_pending=False,
    )
    assert len(prompts) == 2
    assert all(("処理可能な候補が無い" in prompt) is once for prompt in prompts)


class TestProcessLoopPromptAndEnv:
    """process-loopサブコマンド: claudeへ渡す最初のプロンプトと環境変数、正常終了時の反復継続を検証する。"""

    def test_empty_path_entries_are_preserved(self) -> None:
        """`PATH`の空要素を除去対象に含めないこと。

        POSIXの`PATH`では空要素がカレントディレクトリを表すため、除去すると解決順序が宣言外に変わる。
        """
        venv_root = "/tmp/venv"
        env = {
            "VIRTUAL_ENV": venv_root,
            "PATH": os.pathsep.join((f"{venv_root}/bin", "", "/usr/bin", "")),
        }
        _inherited_venv.strip_inherited_venv(env)
        assert env["PATH"] == os.pathsep.join(("", "/usr/bin", ""))

    @pytest.mark.parametrize("orchestrator", ["claude", "codex", "agy"])
    @pytest.mark.parametrize("resume", [None, "saved-session"])
    @pytest.mark.parametrize("once", [False, True])
    def test_process_loop_prompt_uses_host_specific_argv(
        self, tmp_path: pathlib.Path, orchestrator: str, resume: str | None, once: bool
    ) -> None:
        prompt = _pl_session.build_process_loop_prompt()
        argv, _, _ = process_loop_session_argv.build_session_argv(  # pylint: disable=protected-access  # noqa: SLF001
            argparse.Namespace(resume=resume, supports_rotation=True, once=once),
            prompt,
            dict(os.environ),
            orchestrator=orchestrator,
            model="test-model",
            effort="medium",
            resume_pending=resume is not None,
            cwd=tmp_path,
        )
        assert argv[-1].startswith('<atk-auto source="process-loop" kind="goal">')
        assert "作業`process-loop`" in argv[-1]
        assert "/goal" not in argv[-1]
        limit = str(context_policy.HOST_FALLBACK_TOKENS)
        claude_override = "--autocompact"
        codex_override = f"model_auto_compact_token_limit={limit}"
        if orchestrator == "claude" and not once:
            assert argv[argv.index(claude_override) + 1] == limit
        else:
            assert claude_override not in argv
        assert (codex_override in argv) == (orchestrator == "codex" and not once)
        assert ("--no-daemon" in argv) == (orchestrator == "codex")

    def test_prompt_does_not_inject_publish_destination(self) -> None:
        prompt = _pl_session.build_process_loop_prompt()  # pylint: disable=protected-access  # noqa: SLF001

        assert "refs/remotes/origin/master" not in prompt
        assert "公開先" not in prompt
        assert "git push" not in prompt
        assert "commit" not in prompt
        assert "レビュー" not in prompt

    @pytest.mark.parametrize("claude_starts", [True, False])
    def test_unstartable_candidate_falls_back_to_next_engine_or_exits_abnormally(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        claude_starts: bool,
    ) -> None:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", "codex:gpt-6-luna/medium,claude:haiku/medium")
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[0] == "codex" or not claude_starts:
                raise FileNotFoundError(cmd[0])
            return subprocess.CompletedProcess(cmd, 0, "OK\n", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        candidates = [("codex", "gpt-5.6-sol", "medium"), ("claude", "sonnet", "high")]

        if claude_starts:
            selected = _pl_session.select_available_orchestrator(candidates, {}, tmp_path)
            assert selected[:4] == ("claude", "sonnet", "high", None)
            assert selected[4] is not None and selected[4].kind == "inherit"
        else:
            with pytest.raises(SystemExit) as exc_info:
                _pl_session.select_available_orchestrator(candidates, {}, tmp_path)
            assert exc_info.value.code == 1
        assert [call[0] for call in calls] == ["codex", "claude"]


class TestCodexWindowsSessionConfiguration:
    """Windows Codexだけに適用するプロセスグループとhook互換PATHを検証する。"""

    def test_windows_codex_uses_new_process_group(self) -> None:
        """Windows Codexだけが親と別のコンソール制御グループで起動すること。"""
        assert _pl_env.session_creation_flags("codex", platform="nt") == 0x00000200  # pylint: disable=protected-access  # noqa: SLF001
        assert _pl_env.session_creation_flags("claude", platform="nt") == 0  # pylint: disable=protected-access  # noqa: SLF001
        assert _pl_env.session_creation_flags("codex", platform="posix") == 0  # pylint: disable=protected-access  # noqa: SLF001

    def test_windows_codex_alone_prepends_bash_shim(self) -> None:
        """共通環境を変更せず、Windows Codex用コピーだけへshimを追加すること。"""
        inherited = {"PATH": os.pathsep.join(("first", "second")), "KEEP": "value"}

        codex_env = _pl_env.session_env(inherited, "codex", platform="nt")  # pylint: disable=protected-access  # noqa: SLF001
        claude_env = _pl_env.session_env(inherited, "claude", platform="nt")  # pylint: disable=protected-access  # noqa: SLF001
        posix_env = _pl_env.session_env(inherited, "codex", platform="posix")  # pylint: disable=protected-access  # noqa: SLF001

        shim_dir = pathlib.Path(_process_loop.__file__).resolve().parents[2] / "windows-shims"
        assert pathlib.Path(codex_env["PATH"].split(os.pathsep, maxsplit=1)[0]) == shim_dir
        assert claude_env["CLAUDE_CODE_RETRY_WATCHDOG"] == "1"
        assert "CLAUDE_CODE_RETRY_WATCHDOG" not in codex_env
        assert "CLAUDE_CODE_RETRY_WATCHDOG" not in posix_env
        assert claude_env["KEEP"] == inherited["KEEP"]
        assert posix_env == inherited
        assert inherited["PATH"] == os.pathsep.join(("first", "second"))

    @pytest.mark.skipif(os.name != "nt", reason="Windows用cmd shimの実機検証")
    def test_bash_shim_converts_windows_script_path_and_preserves_stdin_and_exit_code(
        self,
        tmp_path: pathlib.Path,
    ) -> None:
        """Git BashへWindowsパスを渡し、hookの入出力契約を保持すること。"""
        script = tmp_path / "hook.sh"
        script.write_text(
            "read -r value || exit 31\n"
            '[ "$value" = "ok" ] || exit 32\n'
            '[ "$#" -eq 12 ] || exit 33\n'
            '[ "${10}" = "ten value" ] || exit 34\n'
            "exit 23\n",
            encoding="utf-8",
        )
        shim = pathlib.Path(_process_loop.__file__).resolve().parent / "windows-shims" / "bash.cmd"
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join((str(shim.parent), env.get("PATH", "")))

        result = subprocess.run(
            [
                "cmd.exe",
                "/d",
                "/c",
                "bash",
                str(script),
                "one",
                "two",
                "three",
                "four",
                "five",
                "six",
                "seven",
                "eight",
                "nine",
                "ten value",
                "eleven",
                "twelve",
            ],
            input=b"ok\n",
            text=False,
            check=False,
            env=env,
        )

        assert result.returncode == 23


class TestProcessLoopReturncode:
    @pytest.mark.parametrize(
        ("orchestrator", "platform", "returncode", "expected"),
        [
            ("claude", "posix", 0, True),
            ("claude", "posix", -15, True),
            ("claude", "posix", 15, True),
            ("claude", "posix", 143, True),
            ("codex", "posix", 0, True),
            ("codex", "posix", -15, True),
            ("codex", "nt", 0, True),
            ("codex", "posix", 15, False),
            ("codex", "posix", 143, False),
            ("codex", "nt", 15, False),
            ("codex", "nt", 143, False),
            ("claude", "posix", 42, False),
            ("codex", "posix", 42, False),
            ("codex", "nt", 42, False),
        ],
    )
    def test_normal_exit_codes_follow_orchestrator_and_platform(
        self,
        orchestrator: str,
        platform: str,
        returncode: int,
        expected: bool,
    ) -> None:
        assert (
            _pl_session._is_normal_session_exit(  # pylint: disable=protected-access  # noqa: SLF001
                orchestrator,
                returncode,
                platform=platform,
            )
            is expected
        )


class TestConsoleTitleReset:
    @pytest.mark.parametrize(
        ("platform", "tty_result", "reset_path", "expected"),
        [
            ("posix", True, "/usr/bin/reset", [["/usr/bin/reset"]]),
            ("nt", True, "/usr/bin/reset", []),
            ("posix", False, "/usr/bin/reset", []),
            ("posix", True, None, []),
            ("posix", AttributeError, "/usr/bin/reset", []),
            ("posix", ValueError, "/usr/bin/reset", []),
        ],
    )
    def test_reset_console_runs_only_on_posix_tty_with_reset_available(
        self,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
        tty_result: bool | type[Exception],
        reset_path: str | None,
        expected: list[list[str]],
    ) -> None:
        """POSIXのTTYでresetを解決できる場合だけコンソールを初期化する。"""
        calls: list[list[str]] = []

        class TestStream(io.StringIO):
            def isatty(self) -> bool:
                if isinstance(tty_result, type) and issubclass(tty_result, Exception):
                    raise tty_result
                assert isinstance(tty_result, bool)
                return tty_result

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            assert kwargs == {"check": False}
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(shutil, "which", lambda command: reset_path if command == "reset" else None)
        monkeypatch.setattr(subprocess, "run", fake_run)

        _pl_env.reset_console(  # pylint: disable=protected-access  # noqa: SLF001
            platform=platform,
            stream=TestStream(),
        )

        assert calls == expected


@pytest.mark.parametrize("orchestrator", ["claude", "codex", "agy"])
@pytest.mark.parametrize("resume", [None, "saved-session"])
@pytest.mark.parametrize("once", [False, True])
def test_session_env_lets_coordinator_be_identified_by_id(
    tmp_path: pathlib.Path, orchestrator: str, resume: str | None, once: bool
) -> None:
    env = {**os.environ, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM": "previous-launch"}
    process_loop_session_argv.build_session_argv(  # pylint: disable=protected-access  # noqa: SLF001
        argparse.Namespace(resume=resume, once=once),
        _pl_session.build_process_loop_prompt(),
        env,
        orchestrator=orchestrator,
        model="test-model",
        effort="medium",
        resume_pending=resume is not None,
        cwd=tmp_path,
    )
    assert env["AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM"] not in {"", "previous-launch"}
    assert (env[process_loop_session.ONCE_ENV] == "1") is once
    if resume is not None:
        assert env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] == resume
    elif orchestrator == "claude":
        assert env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV]
    else:
        assert _pl_env.PROCESS_LOOP_SESSION_ID_ENV not in env


@pytest.mark.parametrize("once", [False, True])
def test_monitor_refreshes_schedule_and_launches_inspection_while_orchestrator_runs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, once: bool
) -> None:
    """常駐の監視は判定を周期で行い、点検を周期で起動する。--onceの会話では行わない。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import process_loop_schedule  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    refreshed: list[float] = []
    inspections: list[pathlib.Path] = []
    monkeypatch.setattr(process_loop_schedule, "EVALUATE_INTERVAL_SECONDS", 0.2)
    monkeypatch.setattr(process_loop_observe, "INSPECTION_INTERVAL_SECONDS", 1.5)
    monkeypatch.setattr(process_loop_schedule, "segment_started_at", lambda: 1.0)

    def refresh(now: float, *, expected_segment: float, orchestrator: str | None) -> None:
        del orchestrator
        assert expected_segment == 1.0
        refreshed.append(now)

    monkeypatch.setattr(process_loop_schedule, "refresh", refresh)
    monkeypatch.setattr(process_loop_checks, "launch_inspection", inspections.append)
    alert_checks: list[float] = []

    def launch_alert_checks() -> int:
        alert_checks.append(time.monotonic())
        return 0

    monkeypatch.setattr(process_loop_checks, "launch_alert_checks", launch_alert_checks)
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_TOOLKIT_PROCESS_LOOP")}
    env[process_loop_session.ONCE_ENV] = "1" if once else "0"
    import sys  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    # 子は合図のファイルが現れるまで終了しない。  # pyfltr: allow-comment
    # 試験は点検の期限より後に始まった監視周期を観測してから合図を書く。  # pyfltr: allow-comment
    release = tmp_path / "release-orchestrator"
    started: list[float] = []
    past_deadline: list[float] = []
    last_record_update = process_loop_cli_monitor._last_record_update  # pylint: disable=protected-access  # noqa: SLF001

    def observe_cycle(*args: Any, **kwargs: Any) -> float:
        now = time.monotonic()
        if started and now >= started[0] + process_loop_observe.INSPECTION_INTERVAL_SECONDS:
            if past_deadline:
                release.touch()
            past_deadline.append(now)
        return last_record_update(*args, **kwargs)

    monkeypatch.setattr(process_loop_cli_monitor, "_last_record_update", observe_cycle)
    child = (
        "import sys, time, pathlib\n"
        "deadline = time.monotonic() + 60\n"
        "while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
        "sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)"
    )
    result = process_loop_cli_monitor.run_cli_session(  # pylint: disable=protected-access
        [sys.executable, "-c", child, str(release)],
        env,
        tmp_path,
        orchestrator="claude",
        on_process_started=lambda _identity: started.append(time.monotonic()),
    )
    assert result.returncode == 0
    assert len(past_deadline) >= 2
    if once:
        assert not refreshed and not inspections and not alert_checks
        return
    assert refreshed
    assert inspections and set(inspections) == {tmp_path} and len(inspections) <= 2
    # CI失敗の定期確認は最初の判定で起動し、点検の周期より前に重ねて起動しない。  # pyfltr: allow-comment
    assert 1 <= len(alert_checks) <= 3
    assert len(alert_checks) == 1 or alert_checks[1] - alert_checks[0] >= 1.5
