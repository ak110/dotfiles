import contextlib
import json
import pathlib
import shutil
import subprocess
import sys
import types
from typing import Any

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_process  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_PREPARE_AGENT_TOOLKIT_ENVIRONMENT,
        _fake_popen,
        _fake_run,
        _FakePopen,
        _TimeoutPopen,
    )
    from update_dotfiles_test_helpers import _isolate_update_reports as _isolate_update_reports  # noqa: E402
    from update_dotfiles_test_helpers import _logs_environment as _logs_environment  # noqa: E402
    from update_dotfiles_test_helpers import _no_codex_processes as _no_codex_processes  # noqa: E402
    from update_dotfiles_test_helpers import _own_git_process_scan as _own_git_process_scan  # noqa: E402
    from update_dotfiles_test_helpers import _real_stash_runtime as _real_stash_runtime  # noqa: E402
    from update_dotfiles_test_helpers import _separate_git_recovery as _separate_git_recovery  # noqa: E402
    from update_dotfiles_test_helpers import _skip_agent_toolkit_prepare as _skip_agent_toolkit_prepare  # noqa: E402


@pytest.mark.parametrize("extension", [".md", ".md.tmpl"])
@pytest.mark.parametrize("plugin", ["agent-toolkit", "agent-basics"])
def test_update_warns_only_for_missing_skills_among_mcp_references(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    extension: str,
    plugin: str,
) -> None:
    defined = tmp_path / plugin / "skills" / "known" / "SKILL.md"
    defined.parent.mkdir(parents=True)
    defined.touch()
    document = tmp_path / "plugins" / "local" / ".chezmoi-source" / f"references{extension}"
    document.parent.mkdir(parents=True)
    document.write_text(
        f"`/mcp reconnect plugin:{plugin}:agents_server`、`{plugin}:missing`、`{plugin}:known`\n"
        f"サーバー別名 `plugin:{plugin}:other_server`\n"
        f"ツール `mcp__plugin_{plugin}_agents_server__start`\n"
        f"ツール `mcp__plugin:{plugin}:other_server__start`\n"
        f"文脈:{plugin}:another_missing\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))

    assert update_dotfiles.main([]) == 0
    diagnostics = capsys.readouterr().err.splitlines()
    assert diagnostics == [
        f"{str(document)!r}:{line}: スキル {plugin}:{skill} は配布元に無い。ローカルプラグインの文書の参照を確かめてください。"
        for line, skill in ((1, "missing"), (5, "another_missing"))
    ]


def test_plugin_pulls_precede_chezmoi(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    for name in ("20-last", "10-first", "plain"):
        plugin = tmp_path / "plugins" / name
        plugin.mkdir(parents=True)
        if name != "plain":
            (plugin / ".git").write_text("gitdir: fixture", encoding="utf-8")
    calls: list[list[str]] = []
    timeouts: list[int | None] = []
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setenv("UPDATE_DOTFILES_GIT_TIMEOUT_SEC", "17")
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls, communicate_timeouts=timeouts))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_process, "_rebase_plugin", lambda *_args: 0)

    assert update_dotfiles.main() == 0
    assert calls[0][:2] == ["chezmoi", "git"]
    assert calls[1:3] == [
        ["git", "-C", str(tmp_path / "plugins" / name), "-c", "submodule.recurse=false", "fetch"]
        for name in ("10-first", "20-last")
    ]
    assert calls[3][:2] == ["chezmoi", "init"]
    assert timeouts[0] == 17
    assert len(timeouts) == 3
    assert all(budget is not None and 0 < budget <= 17 for budget in timeouts)


@pytest.mark.parametrize("timeout", [False, True])
def test_plugin_pull_failure_continues_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    sync_report_path: pathlib.Path,
    timeout: bool,
) -> None:
    for name in ("10-fail", "20-next"):
        (tmp_path / "plugins" / name / ".git").mkdir(parents=True)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    calls: list[list[str]] = []

    def popen(argv: list[str], **kwargs: Any) -> _FakePopen:
        if argv[0] == "chezmoi" or "rev-parse" in argv:
            return _FakePopen(argv, calls, **kwargs)
        if timeout:
            return _TimeoutPopen(argv, calls, error_text="partial plugin error")
        return _FakePopen(argv, calls, returncode=7, output_text="plugin stdout", error_text="plugin stderr", **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_process, "kill_process_tree", lambda _process, **_kwargs: None)
    assert update_dotfiles.main() == 1
    assert [call[:2] for call in calls if call[0] == "chezmoi"] == [
        ["chezmoi", "git"],
        ["chezmoi", "init"],
        ["chezmoi", "status"],
        ["chezmoi", "diff"],
        ["chezmoi", "apply"],
    ]
    assert any("20-next" in " ".join(call) for call in calls)
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert "10-fail" in report["failed_stage"]
    assert "20-next" in report["failed_stage"]
    assert "10-fail" in report["stderr_tail"]
    assert ("partial plugin error" if timeout else "plugin stderr") in report["stderr_tail"]
    if not timeout:
        assert "plugin stdout" in report["stderr_tail"]


@pytest.mark.parametrize("mode", ["full", "minimal"])
def test_public_mode_argument_persists_and_reaches_every_update_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, mode: str
) -> None:
    configuration = tmp_path / "config.json"
    configuration.write_text(
        json.dumps({"dotfiles_mode": "minimal" if mode == "full" else "full", "other": 42}), encoding="utf-8"
    )
    monkeypatch.setattr(update_dotfiles.dotfiles_mode, "configuration_path", lambda: configuration)
    monkeypatch.setenv(update_dotfiles.dotfiles_mode.MODE_ENV, "full")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    calls: list[list[str]] = []
    environments: list[dict[str, str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls, environments=environments))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls, environments=environments))
    assert update_dotfiles.main(["--mode", mode]) == 0
    expected = {"other": 42} if mode == update_dotfiles.dotfiles_mode.DEFAULT_MODE else {"dotfiles_mode": mode, "other": 42}
    assert json.loads(configuration.read_text(encoding="utf-8")) == expected
    assert environments
    assert all(environment[update_dotfiles.dotfiles_mode.MODE_ENV] == mode for environment in environments)
    assert [call[:2] for call in calls if call[0] == "chezmoi"] == [
        ["chezmoi", "git"],
        ["chezmoi", "init"],
        ["chezmoi", "status"],
        ["chezmoi", "diff"],
        ["chezmoi", "apply"],
    ]


@pytest.mark.parametrize("prepare_code", [0, 1])
def test_agent_toolkit_environment_is_prepared_right_after_git_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], prepare_code: int
) -> None:
    monkeypatch.setattr(update_dotfiles, "_prepare_agent_toolkit_environment", _REAL_PREPARE_AGENT_TOOLKIT_ENVIRONMENT)
    monkeypatch.setenv(update_dotfiles.dotfiles_mode.MODE_ENV, "full")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    plugin = tmp_path / "plugins" / "extra"
    (plugin / ".git").mkdir(parents=True)
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({"uv": prepare_code}, calls, stderr_by_command={"uv": "準備失敗の診断"}))
    monkeypatch.setattr(update_dotfiles_process, "_rebase_plugin", lambda *_args: 0)
    assert update_dotfiles.main([]) == prepare_code
    launcher = str(tmp_path / "agent-toolkit" / "scripts" / "launch.py")
    prepare = [index for index, call in enumerate(calls) if launcher in call]
    assert len(prepare) == 1
    assert calls[prepare[0]][-2:] == ["--prepare", "agent_toolkit/atk.py"]
    stage_index = {tuple(call[:2]): index for index, call in enumerate(calls) if call[0] == "chezmoi"}
    plugin_pull = [index for index, call in enumerate(calls) if call[:3] == ["git", "-C", str(plugin)] and "fetch" in call[3:]]
    assert len(plugin_pull) == 1
    assert stage_index["chezmoi", "git"] < prepare[0] < plugin_pull[0] < stage_index["chezmoi", "init"]
    assert stage_index["chezmoi", "init"] < stage_index["chezmoi", "apply"]
    if prepare_code:
        assert "agent-toolkitの共有依存環境の準備" in capsys.readouterr().err


def test_minimal_does_not_prepare_agent_toolkit_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(update_dotfiles, "_prepare_agent_toolkit_environment", _REAL_PREPARE_AGENT_TOOLKIT_ENVIRONMENT)
    monkeypatch.setenv(update_dotfiles.dotfiles_mode.MODE_ENV, "minimal")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    assert update_dotfiles.main([]) == 0
    launcher = str(tmp_path / "agent-toolkit" / "scripts" / "launch.py")
    assert not [call for call in calls if launcher in call]
    assert ["chezmoi", "apply"] in [call[:2] for call in calls]


@pytest.mark.real_host
@pytest.mark.skipif(shutil.which("chezmoi") is None, reason="chezmoiで配布先を確認する")
@pytest.mark.parametrize("custom", [True, False])
def test_claude_distribution(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, custom: bool) -> None:
    source = tmp_path / ".chezmoi-source"
    original = pathlib.Path(".chezmoi-source")
    shutil.copytree(original / "dot_claude", source / "dot_claude")
    shutil.copyfile(original / ".chezmoiignore", source / ".chezmoiignore")
    default = pathlib.Path.home() / ".claude"
    default.mkdir(exist_ok=True, parents=True)
    (default / "keybindings.json").write_bytes(b"keep")
    target = tmp_path / "custom" if custom else default
    if custom:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    else:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    calls: list[list[str]] = []
    with monkeypatch.context() as faked:
        faked.setattr(subprocess, "Popen", _fake_popen({}, calls))
        faked.setattr(subprocess, "run", _fake_run({}, calls))
        faked.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
        faked.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")
        assert update_dotfiles.main([]) == 0
    for call in calls:
        if call[:2] == ["chezmoi", "apply"]:
            if call[-1] == "--force":
                call.extend([f"--source={source}", f"--destination={default.parent}"])
            subprocess.run(call, check=True)
    for relative in ("keybindings.json", "docs/session-review-dotfiles.md"):
        assert (target / relative).read_bytes() == (original / "dot_claude" / relative).read_bytes()
    if custom:
        assert (default / "keybindings.json").read_bytes() == b"keep"


class TestFiveStepsInOrder:
    def test_all_steps_succeed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
        monkeypatch.setattr(
            subprocess,
            "run",
            _fake_run(
                {},
                calls,
                stdout_by_command={
                    "status": " M private-status-value\n",
                    "diff": "private-diff-value\n",
                },
            ),
        )
        monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

        assert update_dotfiles.main() == 0
        assert calls[0][:2] == ["chezmoi", "git"]
        assert calls[1][:2] == ["chezmoi", "init"]
        assert calls[2][:2] == ["chezmoi", "status"]
        assert calls[3][:2] == ["chezmoi", "diff"]
        assert calls[4][:2] == ["chezmoi", "apply"]
        assert "--quiet" in calls[0]
        assert "--force" in calls[4]
        log_text = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")  # noqa: SLF001
        assert "update-dotfiles開始" in log_text
        expected_stages = [
            "1/5 git pull",
            "2/5 chezmoi init (テンプレート再展開)",
            "3/5 chezmoi status (apply予定のファイル)",
            "4/5 chezmoi diff (上書き前の差分)",
            "5/5 chezmoi apply (post-apply実行)",
        ]
        assert [line.partition("stage開始: ")[2] for line in log_text.splitlines() if "stage開始: " in line] == expected_stages
        assert [
            line.partition("stage終了: ")[2].partition(" exit=")[0] for line in log_text.splitlines() if "stage終了: " in line
        ] == expected_stages
        assert "update-dotfiles終了: exit=0" in log_text
        assert "private-status-value" not in log_text
        assert "private-diff-value" in log_text
        output = capsys.readouterr().out
        assert "=== [4/4] chezmoi apply" in output
        assert "=== [4/4] chezmoi diff" not in output

    @pytest.mark.real_host
    @pytest.mark.skipif(shutil.which("chezmoi") is None, reason="本物のchezmoiで引数を確かめる")
    def test_installed_chezmoi_accepts_every_argument(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls: list[list[str]] = []
        with monkeypatch.context() as faked:
            faked.setattr(subprocess, "Popen", _fake_popen({}, calls))
            faked.setattr(subprocess, "run", _fake_run({}, calls))
            faked.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")
            assert update_dotfiles.main() == 0
        # `chezmoi git`の引数はgitへ渡り、chezmoiは解釈しない。 pyfltr: allow-comment(外部制約)
        checked = [call for call in calls if call[0] == "chezmoi" and call[1] != "git"]
        assert {call[1] for call in checked} == {"init", "status", "diff", "apply"}
        for call in checked:
            command = [shutil.which("chezmoi") or "", *call[1:], "--help"]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            assert result.returncode == 0, (call, result.stderr)

    def test_diff_precedes_forced_apply(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
        monkeypatch.setattr(
            subprocess,
            "run",
            _fake_run({}, calls, stdout_by_command={"diff": "diff output\n"}),
        )
        monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

        assert update_dotfiles.main() == 0
        assert [call[1] for call in calls] == ["git", "init", "status", "diff", "apply"]
        assert calls[3] == ["chezmoi", "diff", "--no-pager"]
        assert calls[4] == ["chezmoi", "apply", "--force"]
        captured = capsys.readouterr()
        assert "chezmoi diff" not in captured.out
        assert "diff output\n" not in captured.out
        assert "=== [4/4] chezmoi apply" in captured.out
        assert "diff output\n" in update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")  # noqa: SLF001
        assert not captured.err


def test_child_python_output_uses_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", "cp932")

    assert update_dotfiles_runtime.child_env()["PYTHONIOENCODING"] == "utf-8:replace"  # noqa: SLF001


@pytest.mark.parametrize("unknown_error", [False, True])
def test_missing_persistent_log_continues_updates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, sync_report_path: pathlib.Path, unknown_error: bool
) -> None:
    calls: list[list[str]] = []

    def configure(_run_id: str) -> contextlib.AbstractContextManager[None]:
        if unknown_error:
            raise RuntimeError("injected log error")
        return contextlib.nullcontext(None)

    monkeypatch.setattr(update_dotfiles_runtime, "configure_persistent_log", configure)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

    assert update_dotfiles.main() == 1
    assert [call[1] for call in calls] == ["git", "init", "status", "diff", "apply"]
    assert json.loads(sync_report_path.read_text(encoding="utf-8"))["failed_stage"] == "永続ログの開始"


@pytest.mark.parametrize(
    ("content", "count", "detail", "warn"),
    [
        ("2\n", "2", "", False),
        ("3\n", "3", "", True),
        ("9\nagents_server (python.exe, PID=53320)\n", "9", "agents_server (python.exe, PID=53320)", True),
        ("invalid\n", "invalid", "", False),
    ],
)
@pytest.mark.parametrize("failed", [False, True])
def test_deferred_python_does_not_mask_update_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    sync_report_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
    count: str,
    detail: str,
    warn: bool,
    failed: bool,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(update_dotfiles_runtime, "_WINDOWS", True)
    monkeypatch.setattr(update_dotfiles_runtime, "chezmoi_executable", lambda: "chezmoi")
    state = update_dotfiles_runtime.LOG_PATH.with_name("python-upgrade-deferred.txt")
    state.parent.mkdir(exist_ok=True)
    state.write_text(content, encoding="utf-8-sig")
    if failed:
        monkeypatch.setenv("UPDATE_DOTFILES_BOOTSTRAP_FAILURES", "uvの自己更新: exit=17\n")
    assert update_dotfiles.main([]) == int(failed)
    assert [call[1] for call in calls] == ["git", "init", "status", "diff", "apply"]
    result = json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert result["failed_stage"] == ("uvの自己更新" if failed else None)
    assert result["status"] == ("failed" if failed else "succeeded")
    stderr = capsys.readouterr().err
    if warn:
        (warning,) = result["warnings"]
        assert f"連続{count}回" in warning and "update-dotfilesを再実行" in warning
        if detail:
            assert f"使用中: {detail}" in warning
        else:
            assert "使用中:" not in warning
        assert warning in stderr
    else:
        assert "warnings" not in result
        assert "管理Python" not in stderr
    state.unlink()
    assert update_dotfiles.main([]) == 0
    assert "warnings" not in json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert "管理Python" not in capsys.readouterr().err


def test_bootstrap_failure_is_reported_after_successful_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, sync_report_path: pathlib.Path
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setenv("UPDATE_DOTFILES_BOOTSTRAP_FAILURES", "管理Pythonの更新: exit=17\n")
    assert update_dotfiles.main() == 1
    assert [call[1] for call in calls] == ["git", "init", "status", "diff", "apply"]
    assert json.loads(sync_report_path.read_text(encoding="utf-8"))["failed_stage"] == "管理Pythonの更新"


@pytest.mark.parametrize("argument", ["--force", "--unknown"])
def test_removed_or_unknown_argument_exits_2(argument: str) -> None:
    with pytest.raises(SystemExit) as exc_info:
        update_dotfiles.main([argument])
    assert exc_info.value.code == 2


@pytest.mark.parametrize("argument", ["--help", "-h"])
def test_job_help_describes_its_id(argument: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        update_dotfiles.main(["job", argument])
    assert exc_info.value.code == 0
    assert "job_id" in capsys.readouterr().out


def test_job_argument_never_starts_an_update(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(update_dotfiles.sync_report, "write_start", lambda *_args: pytest.fail("更新を始めた"))
    assert update_dotfiles.main(["job", "不正なID"]) == 1
    assert "更新ジョブを取得・開始できません" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_info:
        update_dotfiles.main(["logs", "余分"])
    assert exc_info.value.code == 2


class TestFilterApplyPending:
    def test_second_column_non_space_lines_are_kept(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        status_output = "\n".join(["  .chezmoiroot", "A  .gitignore", "RM bin/foo"])
        calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
        monkeypatch.setattr(
            subprocess,
            "run",
            _fake_run({}, calls, stdout_by_command={"status": status_output}),
        )
        monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

        assert update_dotfiles.main() == 0
        captured = capsys.readouterr()
        assert "RM bin/foo" in captured.out
        assert "  .chezmoiroot" not in captured.out
        assert "A  .gitignore" not in captured.out

    def test_short_lines_are_excluded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
        monkeypatch.setattr(
            subprocess,
            "run",
            _fake_run({}, calls, stdout_by_command={"status": "A"}),
        )
        monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "locks" / "update-dotfiles.lock")

        assert update_dotfiles.main() == 0
        assert "\nA\n" not in f"\n{capsys.readouterr().out}\n"


def test_stage_heading_precedes_child_output_when_stdout_is_not_a_terminal() -> None:
    libexec_dir = pathlib.Path(__file__).resolve().parent
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(libexec_dir)!r})\n"
        "import update_dotfiles\n"
        "update_dotfiles._run_step(1, 4, 'stage', [sys.executable, '-c', 'print(\"child\", flush=True)'])\n"
        "update_dotfiles._run_step(2, 4, 'next', [sys.executable, '-c', 'print(\"child2\", flush=True)'])\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, check=False, encoding="utf-8")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["=== [1/4] stage ===", "child", "=== [2/4] next ===", "child2"]


_STAGE_FAULT_OPERATIONS = {
    "永続ログの開始": "log",
    "gitのタイムアウト設定の検証": "validation",
    "更新ロックの取得": "lock",
    "dotfiles自身のGit更新": "git",
    "agent-toolkitの共有依存環境の準備": "prepare",
    "dotfilesプラグインのgit pull": "plugins",
    "chezmoi init (テンプレート再展開)": "init",
    "chezmoi status (apply予定のファイル)": "status",
    "chezmoi diff (上書き前の差分)": "diff",
    "chezmoi apply (post-apply実行)": "apply",
    "更新失敗の起票": "report",
}


@pytest.mark.parametrize("operation", _STAGE_FAULT_OPERATIONS.values())
@pytest.mark.parametrize("timed_out", [False, True])
def test_main_injected_production_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    timed_out: bool,
) -> None:
    calls: list[list[str]] = []
    attempts: list[str] = []
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    normal = _fake_run({}, calls, stdout_by_command={"diff": "changed"})

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        attempts.append(operation)
        if timed_out:
            raise subprocess.TimeoutExpired("injected", 1)
        raise RuntimeError("injected unknown failure")

    def run(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["chezmoi", operation]:
            return fail()
        return normal(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    if operation == "git":
        monkeypatch.setattr(subprocess, "Popen", fail)
    elif operation == "validation":
        monkeypatch.setattr(update_dotfiles_process, "git_timeout", fail)
    elif operation == "lock":
        monkeypatch.setattr(
            update_dotfiles, "filelock", types.SimpleNamespace(FileLock=fail, Timeout=update_dotfiles.filelock.Timeout)
        )
    elif operation == "prepare":
        monkeypatch.setattr(update_dotfiles, "_prepare_agent_toolkit_environment", fail)
    elif operation == "plugins":
        (tmp_path / "plugins").mkdir()
        original = pathlib.Path.iterdir

        def iterdir(path: pathlib.Path) -> Any:
            return fail() if path == tmp_path / "plugins" else original(path)

        monkeypatch.setattr(pathlib.Path, "iterdir", iterdir)
    elif operation == "log":
        monkeypatch.setattr(update_dotfiles_runtime, "configure_persistent_log", fail)
    elif operation == "report":
        monkeypatch.setattr(update_dotfiles_runtime.update_dotfiles_report, "report", fail)
    assert update_dotfiles.main([]) == (2 if operation == "validation" else 1)
    output = capsys.readouterr().err
    assert attempts
    if operation in {"init", "apply"}:
        assert len(attempts) == (1 if timed_out else 2)
        assert output.count("次の操作:") == 1
    elif operation in {"git", "validation", "lock"}:
        assert ["chezmoi", "apply", "--force"] not in calls
        assert output.count("次の操作:") == 1
    else:
        assert ["chezmoi", "apply", "--force"] in calls
        assert "失敗しても後続の段を続けた段:" in output


# test-copy-contract: 本体の宣言段追加時に本番境界注入の被覆漏れを検出する。
def test_production_injection_covers_non_bootstrap_declarations() -> None:
    declared = {stage.name for stage in update_dotfiles.update_dotfiles_stages.STAGES if stage.where != "bootstrap"}
    assert declared == set(_STAGE_FAULT_OPERATIONS)


@pytest.mark.parametrize(
    ("scope", "failure", "attempts", "exit_status", "continued"),
    [
        ("main", "transient", 3, 0, True),
        ("main", "auth", 1, 128, False),
        ("main", "timeout", 1, 1, False),
        ("main", "budget", 1, 128, False),
        ("plugin", "transient", 3, 0, True),
        ("plugin", "exhausted", 4, 1, True),
    ],
)
def test_update_git_network_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    scope: str,
    failure: str,
    attempts: int,
    exit_status: int,
    continued: bool,
) -> None:
    plugin = tmp_path / "plugins" / "sample"
    (plugin / ".git").mkdir(parents=True)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "LOCK_PATH", tmp_path / "update.lock")
    if failure == "budget":
        monkeypatch.setenv("UPDATE_DOTFILES_GIT_TIMEOUT_SEC", "5")
    calls: list[list[str]] = []
    delays: list[float] = []
    pull_count = 0

    def git_value(*argv: str, **_kwargs: object) -> str:
        if argv[0] == "rev-list":
            return "0"
        if argv[-1] == "HEAD":
            return "fixture-head"
        return str(tmp_path / argv[-1])

    def popen(argv: list[str], **kwargs: Any) -> _FakePopen:
        nonlocal pull_count
        pull_scope = "main" if argv[0] == "chezmoi" else "plugin"
        if "fetch" not in argv or pull_scope != scope:
            return _FakePopen(argv, calls, **kwargs)
        pull_count += 1
        diagnostic = "Connection reset by peer"
        if failure == "timeout":
            return _TimeoutPopen(argv, calls, error_text=diagnostic)
        if failure == "auth":
            diagnostic = "Permission denied (publickey)"
        if failure == "transient" and pull_count >= 3:
            return _FakePopen(argv, calls, **kwargs)
        return _FakePopen(argv, calls, returncode=128, error_text=diagnostic, **kwargs)

    monkeypatch.setattr(update_dotfiles_process, "git_value", git_value)
    monkeypatch.setattr(update_dotfiles_process.time, "sleep", delays.append)
    monkeypatch.setattr(update_dotfiles_process, "kill_process_tree", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", _fake_run({}, calls))

    assert update_dotfiles.main() == exit_status
    assert pull_count == attempts
    assert delays == [5, 10, 20][: attempts - 1]
    assert any(call[:2] == ["chezmoi", "apply"] for call in calls) == continued
    assert capsys.readouterr().err.count("Git取得を再試行します") == attempts - 1
    log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
    assert log.count("Git取得を再試行します") == attempts - 1
