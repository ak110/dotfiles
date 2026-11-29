import datetime
import json
import os
import pathlib
import shlex
import subprocess
import time
from typing import Any

import pyfltr_precommit
import pytest
from _pyfltr_precommit_test_support import _install_pyfltr, _iso, _repository
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import paths, sweep
from agent_toolkit._testing.git_repository import commit_all, run_git


@pytest.fixture(name="verification_fixtures")
def _verification_fixtures(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(paths, "temp_root_path", lambda: tmp_path / "managed-temp")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "verification")
    return managed_temp.create_output_temp("pytest-verification") / "fixtures"


@pytest.mark.parametrize(
    "case", ["valid", "shared", "other-session", "link", "nonempty", "duplicate", "missing", "override", "narrowed"]
)
def test_checks_planned_dedicated_basetemp(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, verification_fixtures: pathlib.Path, case: str
) -> None:
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    basetemp = verification_fixtures
    if case == "shared":
        basetemp = tmp_path / "fixtures"
    elif case == "other-session":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other-session")
    elif case == "link":
        if os.name == "nt":
            pytest.skip("Windows runnerのリンク作成権限を前提にしない")
        basetemp.symlink_to(tmp_path, target_is_directory=True)
    elif case == "nonempty":
        (basetemp.parent / "existing.txt").touch()
    options = ["--basetemp", str(basetemp)]
    if case == "duplicate":
        options += [f"--basetemp={basetemp}"]
    if case == "missing":
        options.pop()
    if case == "narrowed":
        options += ["-k", "one"]
    argv = ["run", "--no-fix", "--pytest-args", shlex.join(options)]
    if case == "override":
        argv += ["--pytest-args=-n 2"]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv)]) == int(case != "valid")
    assert not (verification_fixtures.parent / sweep.OWNER_FILE).exists()


@pytest.mark.parametrize(
    "case",
    ["valid", "different-path", "no-actual-basetemp", "narrowed-actual", "unclaimed", "stale", "failed-run", "missing-tests"],
)
def test_reuses_only_the_archived_dedicated_pytest_execution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, verification_fixtures: pathlib.Path, case: str
) -> None:
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    tests = ["src/consumer_test.py", "src/other_test.py"]
    (repository / tests[0]).write_text("import a\n", encoding="utf-8")
    (repository / tests[1]).touch()
    commit_all(repository, "consumer")
    basetemp = verification_fixtures
    basetemp.mkdir()
    if case != "unclaimed":
        marker = basetemp.parent / sweep.OWNER_FILE
        marker.write_text(sweep.owner_token(), encoding="ascii")
        recorded = time.time_ns() + (20 if case == "stale" else 70) * 1_000_000_000
        os.utime(marker, ns=(recorded, recorded))
        monkeypatch.setattr(sweep, "owner_alive", lambda _token: False)
    options = ["--basetemp", str(basetemp), "-n", "2", "--tb=short"]
    if case == "different-path":
        options[1] = str(managed_temp.create_output_temp("pytest-verification") / "fixtures")
    if case == "no-actual-basetemp":
        del options[:2]
    if case == "narrowed-actual":
        options[:0] = ["-k", "one"]
    calls = _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=_iso(60),
        argv=["run", "--pytest-args", shlex.join(["--basetemp", str(basetemp), "-n", "2"]), "src/a.py", *tests],
        pytest_options=options,
        exit_code=int(case == "failed-run"),
        effective={"pytest": tests[1:] if case == "missing-tests" else tests},
    )
    assert pyfltr_precommit.main(["--verify-run", "01RUN"]) == int(case != "valid")
    assert sum(command[-1] == "--commands=pytest" for command in calls) == int(case != "failed-run")
    if case == "valid":
        assert pyfltr_precommit.find_reusable_run(repository, "pyfltr").run_id == "01RUN"
    cross = pyfltr_precommit.find_reusable_run(repository, "pyfltr", cross_required={"pytest": set(tests)})
    assert (cross.run_id == "01RUN") == (case == "valid")


def test_reuses_successful_pytest_on_unchanged_tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path)
    _install_pyfltr(
        monkeypatch, repository, pytest_started_at=_iso(60), argv=["run", "--output-format", "jsonl", "--commands=pytest"]
    )

    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr") == pyfltr_precommit.Reuse("01RUN", "")


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["run", "--pytest-args=-n 2 --maxfail=10"], id="integration-values"),
        pytest.param(["run", "--pytest-args", "--numprocesses=auto"], id="separate-value"),
    ],
)
def test_reuses_run_with_parallelism_and_maxfail_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    repository = _repository(tmp_path)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=argv)

    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr") == pyfltr_precommit.Reuse("01RUN", "")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"pytest_started_at": _iso(-3600)}, id="changed-after-pytest-start"),
        pytest.param({"pytest_status": "failed"}, id="pytest-failed"),
        pytest.param({"version": "3.29.0"}, id="other-version"),
        pytest.param({"argv": ["run", "--pytest-args=-k one"]}, id="narrowed-pytest"),
        pytest.param({"argv": ["run", "--pytest-args=-n 2 -k one"]}, id="narrowed-with-parallelism"),
        pytest.param({"argv": ["run", "--pytest-args=--maxfail=auto"]}, id="non-numeric-maxfail"),
        pytest.param({"argv": ["run", "--only-failed"]}, id="only-failed"),
        pytest.param({"argv": ["run", "--commands"]}, id="option-without-value"),
        pytest.param({"argv": ["grep", "x"]}, id="other-subcommand"),
        pytest.param({"cwd_other": True}, id="other-worktree"),
        pytest.param({"cwd": ""}, id="empty-cwd"),
        pytest.param({"list_returncode": 1}, id="query-failed"),
    ],
)
def test_runs_pytest_unless_every_condition_holds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    """条件のどれかを満たさない実行や、照会の失敗では再利用しない。"""
    repository = _repository(tmp_path)
    options: dict[str, Any] = {"pytest_started_at": _iso(60)}
    if overrides.pop("cwd_other", False):
        options["cwd"] = tmp_path
    options.update(overrides)
    _install_pyfltr(monkeypatch, repository, **options)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert reuse.run_id is None
    assert reuse.reason


@pytest.mark.parametrize(
    "change",
    [
        pytest.param("modify", id="unstaged-modification"),
        pytest.param("delete", id="unstaged-deletion"),
    ],
)
def test_worktree_differing_from_index_is_not_reused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repository = _repository(tmp_path)
    target = repository / "src" / "a.py"
    if change == "modify":
        target.write_text("x = 2\n", encoding="utf-8")
    else:
        target.unlink()
    calls = _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60))

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert reuse.run_id is None
    assert not calls


@pytest.mark.parametrize(
    ("reuse", "expected_extra"),
    [
        (pyfltr_precommit.Reuse("01RUN", ""), ["--disable", "pytest"]),
        (pyfltr_precommit.Reuse(None, "理由"), []),
    ],
)
def test_main_disables_only_pytest_when_reusing(
    monkeypatch: pytest.MonkeyPatch, reuse: pyfltr_precommit.Reuse, expected_extra: list[str]
) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        return reuse

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 3)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 3
    assert launched == [["/bin/pyfltr", "fast", *expected_extra, "src/a.py"]]


@pytest.mark.parametrize(("add_untracked", "reused"), [(False, True), (True, False)], ids=["unchanged", "untracked-added"])
def test_untracked_file_added_after_pytest_start_is_not_reused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, add_untracked: bool, reused: bool
) -> None:
    repository = _repository(tmp_path)
    # 作成した作業ツリーの更新時刻より後、追加するファイルの更新時刻より前にpytestが始まった実行を表す。
    # 秒未満を記録しないファイルシステムでも作業ツリーの作成と区別できるよう、次の秒に入ってから開始とする。
    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = _iso(0)
    time.sleep(0.05)
    if add_untracked:
        (repository / "src" / "b.py").write_text("y = 1\n", encoding="utf-8")
    _install_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert (reuse.run_id == "01RUN") is reused


def _set_second_precision_times(repository: pathlib.Path, second: int) -> None:
    index = pathlib.Path(
        subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "--path-format=absolute", "--git-path", "index"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    for path in [index, *(p for p in repository.rglob("*") if p.is_file() and ".git" not in p.parts)]:
        os.utime(path, ns=(second * 1_000_000_000, second * 1_000_000_000))


@pytest.mark.parametrize("run_id", [None, "01RUN"])
@pytest.mark.parametrize(
    ("boundary", "edit_after", "reused"),
    [
        pytest.param(False, False, False, id="legacy-run-same-second-is-conservative"),
        pytest.param(True, False, True, id="formatted-same-second-is-accepted"),
        pytest.param(True, True, False, id="edit-after-boundary-is-rejected"),
    ],
)
def test_launch_boundary_accepts_same_second_formatting_only(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str | None,
    boundary: bool,
    edit_after: bool,
    reused: bool,
) -> None:
    repository = _repository(tmp_path)
    if edit_after:
        (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        commit_all(repository, "edit")

    time.sleep(1.05 - time.time() % 1)
    formatted_second = int(time.time())
    epoch = datetime.datetime.fromtimestamp(formatted_second, tz=datetime.UTC)
    _set_second_precision_times(repository, formatted_second)
    if edit_after:
        time.sleep(formatted_second + 1.05 - time.time())
        edited = (formatted_second + 1) * 1_000_000_000
        os.utime(repository / "src" / "a.py", ns=(edited, edited))
    started = epoch + datetime.timedelta(seconds=1.012 if boundary else 0.012)
    _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=started.isoformat(),
        launch_boundary_at=(epoch + datetime.timedelta(seconds=1)).isoformat() if boundary else None,
    )

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is reused


@pytest.mark.parametrize("change", ["ignored-create", "ignored-delete", "modify", "delete", "rename"])
@pytest.mark.parametrize("run_id", [None, "01RUN"])
def test_reuse_tracks_commit_inputs_not_ignored_directory_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str, run_id: str | None
) -> None:
    repository = _repository(tmp_path)
    (repository / ".gitignore").write_text("src/*.log\n", encoding="utf-8")
    commit_all(repository, "ignore logs")
    ignored = repository / "src" / "output.log"
    if change == "ignored-delete":
        ignored.write_text("before", encoding="utf-8")

    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = _iso(0)
    time.sleep(0.05)
    target = repository / "src" / "a.py"
    if change == "ignored-create":
        ignored.write_text("after", encoding="utf-8")
    elif change == "ignored-delete":
        ignored.unlink()
    elif change == "modify":
        target.write_text("x = 2\n", encoding="utf-8")
    elif change == "delete":
        target.unlink()
    else:
        target.rename(repository / "src" / "renamed.py")
    if not change.startswith("ignored-"):
        subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is change.startswith("ignored-")


def test_main_runs_pytest_when_query_output_is_unexpected(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        raise KeyError("run_id")

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "master")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 0
    assert launched == [["/bin/pyfltr", "fast", "src/a.py"]]


@pytest.mark.parametrize(
    ("branch", "expected_extra", "queried"),
    [
        pytest.param("process-wi-lane-01", ["--disable", "pytest"], False, id="lane-branch"),
        pytest.param("develop", [], True, id="develop"),
        pytest.param("master", [], True, id="master"),
        pytest.param("main", [], True, id="main"),
        pytest.param(None, [], True, id="detached-head"),
    ],
)
def test_main_skips_pytest_only_outside_integration_branches(
    monkeypatch: pytest.MonkeyPatch, branch: str | None, expected_extra: list[str], queried: bool
) -> None:
    launched: list[list[str]] = []
    finds: list[pathlib.Path] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del pyfltr
        finds.append(directory)
        return pyfltr_precommit.Reuse(None, "理由")

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: branch)
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 0
    assert launched == [["/bin/pyfltr", "fast", *expected_extra, "src/a.py"]]
    assert bool(finds) is queried


@pytest.mark.parametrize(
    ("script", "candidate"),
    [
        ("#!/usr/bin/env bash\nset -euo pipefail\nproducer | grep -qxF token\n", "grep"),
        ("set -o pipefail; producer | grep -m 1 token", "grep"),
        ("set -o pipefail; producer | head -n 10", "head"),
        ("set -o pipefail; producer | grep -F token", None),
        ("set -o pipefail; producer | grep -- -q", None),
        ("set -o pipefail; producer | grep -e -q", None),
        ("set -o pipefail; printf '%s\n' 'producer | head'", None),
        ("set -o pipefail; set +o pipefail; producer | head", None),
    ],
)
def test_main_observes_early_pipe_read_without_changing_exit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str,
    candidate: str | None,
) -> None:
    """候補を実行の失敗とみなさず、pyfltrの終了値をそのまま返す。"""
    monkeypatch.chdir(tmp_path)
    pathlib.Path("script.sh").write_text(script, encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "lane")
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 7))

    assert pyfltr_precommit.main(["script.sh"]) == 7
    diagnostic = capsys.readouterr().err
    assert ("早期終了が重なる候補" in diagnostic) is (candidate is not None)
    if candidate is not None:
        assert f"後段{candidate}" in diagnostic


@pytest.mark.parametrize(
    "change", ("rename", "delete", "unchanged", "uncommitted", "invalid-base", "config-error", "launch-error")
)
def test_review_static_uses_only_existing_committed_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo = _repository(tmp_path)
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    old = repo / "src" / "a.py"
    renamed = old.with_name("renamed file.py")
    if change in {"rename", "config-error", "launch-error"}:
        old.rename(renamed)
        commit_all(repo, "改名")
    elif change == "delete":
        old.unlink()
        commit_all(repo, "削除")
    elif change == "uncommitted":
        old.write_text("x = 2\n", encoding="utf-8")
    elif change == "invalid-base":
        base = "unknown-review-base"
    monkeypatch.chdir(repo)
    launched: list[list[str]] = []
    actual_run = subprocess.run
    actual_which = pyfltr_precommit.shutil.which

    def broken_config(*, config_dir: pathlib.Path) -> None:
        raise ValueError(f"{config_dir}: 設定を読めない")

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] == "test-pyfltr":
            if change == "launch-error":
                raise FileNotFoundError("pyfltrを起動できない")
            launched.append(args)
            return subprocess.CompletedProcess(args, 41)
        return actual_run(args, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    if change == "config-error":
        monkeypatch.setattr(pyfltr_precommit, "load_config", broken_config)

    result = pyfltr_precommit.main(["--review-static", base])

    if change == "rename":
        assert result == 41
        assert len(launched) == 1
        argv = launched[0]
        assert argv[1:3] == ["ci", "--disable"]
        excluded = set(argv[3].split(","))
        assert {"pytest", "ruff-format"} <= excluded
        assert {"pyright", "ruff-check"}.isdisjoint(excluded)
        assert argv[-1:] == [str(renamed)]
    else:
        failed = change not in {"delete", "unchanged"}
        assert result == (2 if failed else 0)
        assert not launched
        if failed:
            assert "次の操作:" in capsys.readouterr().err


def test_current_branch_reads_branch_and_detached_head(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "work"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "work"
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "--detach"], check=True)
    assert pyfltr_precommit.current_branch(repository) is None


def test_current_branch_is_not_confused_by_same_named_tag(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "develop"], check=True)
    subprocess.run(["git", "-C", str(repository), "tag", "develop"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "develop"


@pytest.mark.parametrize("staged_change", [False, True], ids=["head-content", "index-differs-from-head"])
def test_verify_run_requires_head_content(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, staged_change: bool) -> None:
    repository = _repository(tmp_path)
    if staged_change:
        (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repository), "add", "src/a.py"], check=True)
    calls = _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60))

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN")

    assert (reuse.run_id == "01RUN") is not staged_change

    assert all(call[0] != "list-runs" for call in calls)


@pytest.mark.parametrize(
    ("reuse", "expected"), [(pyfltr_precommit.Reuse("01RUN", ""), 0), (pyfltr_precommit.Reuse(None, "理由"), 1)]
)
def test_main_verify_run_returns_result_without_commit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reuse: pyfltr_precommit.Reuse,
    expected: int,
) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str, *, run_id: str | None = None) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        assert run_id == "01RUN"
        return reuse

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", lambda cmd, **kwargs: launched.append(cmd))

    assert pyfltr_precommit.main(["--verify-run", "01RUN"]) == expected
    assert not launched
    if expected == 1:
        captured = capsys.readouterr()
        assert reuse.reason in captured.err
        assert "次の操作:" in captured.err
        assert "--verify-run" in captured.err


@pytest.mark.parametrize("verify", [False, True])
def test_git_failure_reports_context_independent_index_inspection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, verify: bool
) -> None:
    """index照会に失敗した検収では、Gitの診断と対象を調べる公開コマンドを示す。"""
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    original = pyfltr_precommit.git_command.run
    original_subprocess = subprocess.run
    launched: list[list[str]] = []

    def fail_index(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if "--git-path" in command:
            return subprocess.CompletedProcess(command, 128, "", "index lookup failed")
        return original(command, **kwargs)

    monkeypatch.setattr(pyfltr_precommit.git_command, "run", fail_index)

    def run_command(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[0] == "/bin/pyfltr":
            launched.append(command)
            return subprocess.CompletedProcess(command, 0)
        return original_subprocess(command, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run_command)

    assert pyfltr_precommit.main(["--verify-run", "01RUN"] if verify else []) == (1 if verify else 0)
    error = capsys.readouterr().err
    assert "index lookup failed" in error
    assert "git rev-parse --git-path index" in error
    if not verify:
        assert "--verify-run" not in error
    assert launched == ([] if verify else [["/bin/pyfltr", "fast"]])


@pytest.mark.parametrize(("run_id", "reused"), [("01RUN", True), (None, False)], ids=["specified-run", "automatic"])
def test_index_rewritten_after_boundary_by_stat_refresh(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, run_id: str | None, reused: bool
) -> None:
    repository = _repository(tmp_path)
    time.sleep(1.05 - time.time() % 1)
    formatted_second = int(time.time())
    _set_second_precision_times(repository, formatted_second)
    epoch = datetime.datetime.fromtimestamp(formatted_second, tz=datetime.UTC)
    time.sleep(formatted_second + 1.05 - time.time())

    subprocess.run(["git", "-C", str(repository), "update-index", "--really-refresh"], check=False, capture_output=True)
    index = repository / ".git" / "index"
    os.utime(index)
    _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=(epoch + datetime.timedelta(seconds=1.012)).isoformat(),
        launch_boundary_at=(epoch + datetime.timedelta(seconds=1)).isoformat(),
    )

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is reused
