import json
import pathlib
import subprocess
from typing import Any

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_git  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        UPDATE_FIXTURES,
        _create_git_pair,
        _fake_commands,
        _fake_popen,
        _fake_run,
        _FakePopen,
        _patch_real_pull,
    )

globals().update(UPDATE_FIXTURES)


class TestStepFailureStopsExecution:
    def test_step2_failure_skips_step3_and_4(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sync_report_path: pathlib.Path,
    ) -> None:
        calls = _fake_commands(monkeypatch, {"init": 3}, stderr_by_command={"init": "chezmoi: template evaluation failed\n"})

        assert update_dotfiles.main() == 3
        assert len(calls) == 3
        assert calls[1][:2] == ["chezmoi", "init"]
        assert calls[2][:2] == ["chezmoi", "init"]
        report = json.loads(sync_report_path.read_text(encoding="utf-8"))
        assert "template evaluation failed" in report["stderr_tail"]

    def test_dotfiles_pull_failure_stops_before_init(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _fake_commands(monkeypatch, {"git": 4})

        assert update_dotfiles.main() == 4
        assert [call[1] for call in calls] == ["git"]

    @pytest.mark.parametrize(("failed_command", "exit_code"), [("status", 2), ("diff", 7)])
    def test_display_stage_failure_continues_to_apply(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        failed_command: str,
        exit_code: int,
    ) -> None:
        calls = _fake_commands(monkeypatch, {failed_command: exit_code})
        ready = tmp_path / "prune-ready"
        monkeypatch.setenv(update_dotfiles_runtime.PRUNE_READY_ENV, str(ready))

        assert update_dotfiles.main() == 1

        assert ready.exists()
        assert [call[1] for call in calls] == ["git", "init", "status", "diff", "apply"]
        err = capsys.readouterr().err
        assert "失敗しても後続の段を続けた段:" in err
        assert f"chezmoi {failed_command}" in err

    def test_continued_failures_are_all_listed_before_one_guidance(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        sync_report_path: pathlib.Path,
    ) -> None:
        _fake_commands(monkeypatch, {"status": 2, "diff": 7})

        assert update_dotfiles.main() == 1
        err = capsys.readouterr().err
        assert err.count("次の操作:") == 1
        assert err.count("永続ログ:") == 1
        assert err.count("診断の詳細は update-dotfiles logs") == 1
        assert err.index("失敗しても後続の段を続けた段:") < err.index("次の操作:") < err.index("永続ログ:")
        assert "chezmoi status" in err and "chezmoi diff" in err
        report = json.loads(sync_report_path.read_text(encoding="utf-8"))
        assert "chezmoi status" in report["failed_stage"] and "chezmoi diff" in report["failed_stage"]

    def test_forwarded_apply_failure_does_not_claim_to_have_saved_child_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _fake_commands(monkeypatch, {"apply": 1})

        assert update_dotfiles.main() == 1
        err = capsys.readouterr().err
        assert err.count("次の操作:") == 1
        assert "chezmoi apply (post-apply実行)（exit=1）" in err
        assert "永続ログ:" not in err

    def test_apply_failure_after_continued_failure_keeps_apply_exit_code(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _fake_commands(monkeypatch, {"status": 2, "apply": 5})
        ready = tmp_path / "prune-ready"
        monkeypatch.setenv(update_dotfiles_runtime.PRUNE_READY_ENV, str(ready))

        assert update_dotfiles.main() == 5
        assert not ready.exists()
        assert "chezmoi status" in capsys.readouterr().err

    @pytest.mark.cpu_limit(
        1.5,
        reason=(
            "実Gitのベアリポジトリの上流・クローン・pull --rebaseと回復処理で多数のgitを起動し、"
            "差分破棄の失敗後もプルへ進むことを確かめる"
            "（単独実行の所有CPUは約0.15秒）。"
        ),
    )
    @pytest.mark.parametrize(
        ("discard", "target"),
        [("_discard_mise_lock_changes", "mise.lock"), ("_discard_generated_manifest_changes", "派生JSON")],
    )
    def test_discard_failure_continues_update(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        discard: str,
        target: str,
    ) -> None:
        local, _seed, _remote = _create_git_pair(tmp_path)
        monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
        monkeypatch.setattr(update_dotfiles_git, "update_git_with_recovery", _REAL_UPDATE_GIT_WITH_RECOVERY)
        monkeypatch.setattr(update_dotfiles_git, discard, lambda: False)
        _patch_real_pull(monkeypatch, local)
        chezmoi_calls: list[list[str]] = []
        monkeypatch.setattr(subprocess, "run", _fake_run({}, chezmoi_calls))

        assert update_dotfiles.main() == 1
        assert [call[1] for call in chezmoi_calls if call[0] == "chezmoi"] == ["init", "status", "diff", "apply"]
        err = capsys.readouterr().err
        assert f"{target}の差分を破棄できませんでしたが、更新を続けます" in err
        assert f"{target}の差分の破棄" in err


class TestSyncReport:
    def test_successful_run_is_recorded_as_succeeded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sync_report_path: pathlib.Path,
    ) -> None:
        _fake_commands(monkeypatch)

        assert update_dotfiles.main() == 0

        report = json.loads(sync_report_path.read_text(encoding="utf-8"))
        assert report["status"] == "succeeded"
        assert report["exit_code"] == 0
        assert report["failed_stage"] is None
        assert report["stderr_tail"] is None
        assert report["run_id"]
        assert report["started_at"] and report["finished_at"]

    def test_failed_stage_and_stderr_are_recorded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sync_report_path: pathlib.Path,
    ) -> None:
        _fake_commands(monkeypatch, {"apply": 5}, stderr_by_command={"apply": "対象ツールの導入に失敗しました\n"})

        assert update_dotfiles.main() == 5

        report = json.loads(sync_report_path.read_text(encoding="utf-8"))
        assert report["status"] == "failed"
        assert report["exit_code"] == 5
        assert "chezmoi apply" in report["failed_stage"]
        assert report["stderr_tail"] is None

    @pytest.mark.parametrize(
        ("failed_command", "log_stage", "stage_title"),
        [
            ("git", "1/5", "git pull"),
            ("init", "2/5", "chezmoi init (テンプレート再展開)"),
            ("status", "3/5", "chezmoi status (apply予定のファイル)"),
            ("diff", "4/5", "chezmoi diff (上書き前の差分)"),
            ("apply", "5/5", "chezmoi apply (post-apply実行)"),
        ],
    )
    def test_launch_failure_keeps_log_stage_and_report_title(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sync_report_path: pathlib.Path,
        failed_command: str,
        log_stage: str,
        stage_title: str,
    ) -> None:
        calls: list[list[str]] = []
        successful_popen = _fake_popen({}, calls)

        def popen(argv: list[str], **kwargs: object) -> _FakePopen:
            if failed_command == "git":
                raise OSError("起動不能")
            return successful_popen(argv, **kwargs)

        successful_run = _fake_run({}, calls)

        def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[Any]:
            if argv[1] == failed_command:
                raise OSError("起動不能")
            return successful_run(argv, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", popen)
        monkeypatch.setattr(subprocess, "run", run)

        assert update_dotfiles.main() == 1
        log_text = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")  # noqa: SLF001
        assert f"stage起動失敗: {log_stage} {stage_title}" in log_text
        report = json.loads(sync_report_path.read_text(encoding="utf-8"))
        assert report["failed_stage"] == stage_title


class TestCapturedStderr:
    def test_successful_git_output_is_forwarded_to_stdout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _fake_commands(
            monkeypatch, stdout_by_command={"git": "git stdout\n"}, stderr_by_command={"git": "remote: Enumerating objects\n"}
        )

        assert update_dotfiles.main() == 0
        captured = capsys.readouterr()
        assert "git stdout\n" in captured.out
        assert "remote: Enumerating objects\n" in captured.out
        assert not captured.err

    def test_failed_git_stderr_remains_stderr(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls = _fake_commands(monkeypatch, {"git": 2}, stderr_by_command={"git": "fatal: pull failed\n"})

        assert update_dotfiles.main() == 2
        captured = capsys.readouterr()
        assert "fatal: pull failed" not in captured.out
        assert captured.err == (
            "fatal: pull failed\n次の操作: 失敗理由を確認し、update-dotfilesを再実行してください。\n"
            f"更新の永続ログ: {update_dotfiles_runtime.LOG_PATH}\n"  # noqa: SLF001
            "診断の詳細は update-dotfiles logs で直近1回の実行ログを表示して確認できる。\n"
        )
        assert len(calls) == 1

    @pytest.mark.parametrize("command", ["status", "diff"])
    def test_successful_chezmoi_query_stderr_is_forwarded(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        command: str,
    ) -> None:
        _fake_commands(monkeypatch, stderr_by_command={command: f"chezmoi {command} warning\n"})

        assert update_dotfiles.main() == 0
        assert capsys.readouterr().err == f"chezmoi {command} warning\n"


def test_interrupted_apply_reports_stage_and_exits_130(monkeypatch, capsys, sync_report_path):
    monkeypatch.setattr(update_dotfiles_runtime, "chezmoi_executable", lambda: "chezmoi")
    reported = []
    monkeypatch.setattr(
        update_dotfiles_runtime.update_dotfiles_report, "report", lambda failures, *_: reported.append(failures)
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen({}, calls))
    run = _fake_run({}, calls)

    def interrupt_apply(argv, *args, **kwargs):
        if argv[1:2] == ["apply"]:
            raise KeyboardInterrupt
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", interrupt_apply)
    assert update_dotfiles.main() == 130
    diagnostic = capsys.readouterr().err
    assert "chezmoi apply" in diagnostic and "中断しました" in diagnostic and "未完了" in diagnostic
    assert diagnostic.count("update-dotfilesを再実行してください") == 1
    assert reported == [[]]
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))
    assert "中断しました" in report["stderr_tail"]
