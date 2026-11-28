import datetime
import json
import os
import pathlib
import shlex
import subprocess
import sys
import time
from typing import Any

import pyfltr_precommit
import pytest
import yaml
from _scripts_test_helpers import install_precommit_pyfltr, precommit_iso, precommit_repository
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


def test_reuses_successful_pytest_on_unchanged_tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = precommit_repository(tmp_path)
    install_precommit_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=precommit_iso(60),
        argv=["run", "--output-format", "jsonl", "--commands=pytest"],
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
    repository = precommit_repository(tmp_path)
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60), argv=argv)

    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr") == pyfltr_precommit.Reuse("01RUN", "")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"pytest_started_at": precommit_iso(-3600)}, id="changed-after-pytest-start"),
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
    repository = precommit_repository(tmp_path)
    options: dict[str, Any] = {"pytest_started_at": precommit_iso(60)}
    if overrides.pop("cwd_other", False):
        options["cwd"] = tmp_path
    options.update(overrides)
    install_precommit_pyfltr(monkeypatch, repository, **options)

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
    repository = precommit_repository(tmp_path)
    target = repository / "src" / "a.py"
    if change == "modify":
        target.write_text("x = 2\n", encoding="utf-8")
    else:
        target.unlink()
    calls = install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60))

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
    repository = precommit_repository(tmp_path)
    # 作成した作業ツリーの更新時刻より後、追加するファイルの更新時刻より前にpytestが始まった実行を表す。
    # 秒未満を記録しないファイルシステムでも作業ツリーの作成と区別できるよう、次の秒に入ってから開始とする。
    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = precommit_iso(0)
    time.sleep(0.05)
    if add_untracked:
        (repository / "src" / "b.py").write_text("y = 1\n", encoding="utf-8")
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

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
    repository = precommit_repository(tmp_path)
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
    install_precommit_pyfltr(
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
    repository = precommit_repository(tmp_path)
    (repository / ".gitignore").write_text("src/*.log\n", encoding="utf-8")
    commit_all(repository, "ignore logs")
    ignored = repository / "src" / "output.log"
    if change == "ignored-delete":
        ignored.write_text("before", encoding="utf-8")

    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = precommit_iso(0)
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
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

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


def test_precommit_reuses_only_the_same_static_scope_and_preserves_pytest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = precommit_repository(tmp_path)
    monkeypatch.chdir(repo)
    tool = pathlib.Path(sys.executable).resolve()
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    commit_all(repo, "検査環境")
    child = repo / ".venv" / "lint"
    child.parent.mkdir()
    child.write_text("success", encoding="utf-8")
    clock = time.time_ns
    monkeypatch.setattr(pyfltr_precommit.run_command.time, "time_ns", lambda: clock() + 2_000_000_000)
    settings = b'{"values": {}}'
    launched = []

    def run(cmd, **_kwargs):
        if cmd[0] == str(tool):
            if cmd[1] == "config":
                return subprocess.CompletedProcess(cmd, 0, settings)
            launched.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0)
        return subprocess_run(cmd, check=_kwargs.pop("check", False), **_kwargs)

    subprocess_run = subprocess.run
    which = pyfltr_precommit.shutil.which
    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kwargs: str(tool) if name == "pyfltr" else which(name, **kwargs)
    )
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", lambda *a: pyfltr_precommit.Reuse(None, "pytest未実施"))
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    monkeypatch.setattr(pyfltr_precommit.process_tree, "run_with_timeout", run)

    target = "src/a.py"
    (repo / target).write_text("x = 2\n", encoding="utf-8")
    run_git(repo, "add", target)
    record = tmp_path / "static.json"
    assert pyfltr_precommit.main(["--static-record", str(record), target]) == 0
    assert record.is_file()
    monkeypatch.setenv("DOTFILES_PRECOMMIT_STATIC_RECORD", str(record))
    assert pyfltr_precommit.main([target]) == 0
    settings = b'{"values": {"changed": true}}'
    assert pyfltr_precommit.main([target]) == 0
    settings = b'{"values": {}}'
    replacement = child.with_suffix(".new")
    replacement.write_text("failure", encoding="utf-8")
    replacement.replace(child)
    assert pyfltr_precommit.main([target]) == 0
    (repo / target).write_text("x = 3\n", encoding="utf-8")
    run_git(repo, "add", target)
    assert pyfltr_precommit.main([target]) == 0
    assert launched == [
        ["fast", "--disable", "pytest", target],
        ["fast", "--commands=pytest", target],
        ["fast", target],
        ["fast", target],
        ["fast", target],
    ]


@pytest.mark.parametrize("failure", ["comment", "sync", "none"])
def test_local_fast_gates_stop_before_expensive_hook(tmp_path: pathlib.Path, failure: str) -> None:
    configuration = yaml.safe_load(pathlib.Path(".pre-commit-config.yaml").read_text(encoding="utf-8"))
    critical = {"comment-check", "pyfltr"}
    hooks = [
        item
        for group in configuration["repos"]
        if group["repo"] == "local"
        for item in group["hooks"]
        if item["id"] in critical
    ]
    assert [hook["id"] for hook in hooks] == ["comment-check", "pyfltr"]
    assert "--check-generated" in hooks[1]["entry"]
    sync = tmp_path / "sync"
    generator = f"from pathlib import Path\nPath({str(sync)!r}).open('a').write('sync\\n')\n"
    if failure == "sync":
        generator += "Path('generated').write_text('new')\n"
    repo = init_repository(
        tmp_path / "repo",
        initial_branch="lane",
        files={
            "input.py": '"""未登録の説明。"""\nx = 1\n' if failure == "comment" else "x = 1\n",
            "generated": "old\n",
            "scripts/sync_generated_files.py": generator,
        },
        commit_message="基点",
    )
    mark = tmp_path / "run"
    tool = tmp_path / ("pyfltr.cmd" if os.name == "nt" else "pyfltr")
    text = f'@echo %*>>"{mark}"\n' if os.name == "nt" else f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(mark))}\n'
    tool.write_text(text, encoding="utf-8")
    tool.chmod(0o755)
    hooks[0]["entry"] = shlex.join([sys.executable, "-m", "pyfltr.comment_check"])
    hooks[1]["entry"] = shlex.join(
        [sys.executable, str(pathlib.Path(pyfltr_precommit.__file__).resolve()), "--check-generated"]
    )
    config = repo / "prek-test.json"
    config.write_text(json.dumps({"repos": [{"repo": "local", "hooks": hooks}]}), encoding="utf-8")
    result = subprocess.run(
        ["prek", "run", "--config", str(config), "--files", "input.py", "generated"],
        cwd=repo,
        env={**os.environ, "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert (result.returncode == 0) is (failure == "none"), result.stdout + result.stderr
    assert mark.exists() is (failure == "none")
    assert (sync.read_text(encoding="utf-8").splitlines() if sync.exists() else []) == (
        [] if failure == "comment" else ["sync"]
    )
    if failure == "none":
        (call,) = mark.read_text(encoding="utf-8").splitlines()
        args = call.split()
        assert args[:3] == ["fast", "--disable", "sync-generated-files,pytest"]
        assert sorted(args[3:]) == ["generated", "input.py"]
        sync.unlink()
        single = subprocess.run(
            ["prek", "run", "--config", str(config), "pyfltr", "--files", "input.py", "generated"],
            cwd=repo,
            env={**os.environ, "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert single.returncode == 0, single.stdout + single.stderr
        assert sync.read_text(encoding="utf-8").splitlines() == ["sync"]
    if failure != "none":
        rejected = "comment-check" if failure == "comment" else "pyfltr"
        assert rejected in result.stdout and "Failed" in result.stdout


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


def test_current_branch_reads_branch_and_detached_head(tmp_path: pathlib.Path) -> None:
    repository = precommit_repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "work"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "work"
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "--detach"], check=True)
    assert pyfltr_precommit.current_branch(repository) is None


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("remaining", [[], ["fixture: child remains"]])
def test_static_confirmation_reclaims_same_children_before_returning_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: bool,
    remaining: list[str],
) -> None:
    monkeypatch.chdir(precommit_repository(tmp_path))
    saved = tmp_path / "static-record.json"
    saved.write_text("{}", encoding="utf-8")
    error = pyfltr_precommit.process_tree.ReclaimError(["fixture: original"], [], context="global configuration")
    calls: list[pyfltr_precommit.process_tree.ReclaimError] = []
    run_with_timeout = pyfltr_precommit.process_tree.run_with_timeout
    run = subprocess.run

    def read_global_config(argv, *args, **kwargs):
        if argv == ["/bin/pyfltr", "config", "list", "--global", "--output-format", "json"]:
            raise error
        return run_with_timeout(argv, *args, **kwargs)

    def retry(failure):
        calls.append(failure)
        return remaining

    def unexpected_check(argv, *args, check=False, **kwargs):
        if argv[:2] == ["/bin/pyfltr", "fast"]:
            pytest.fail("子孫の回収を試みた事前検査は静的検証へ進まない")
        return run(argv, *args, check=check, **kwargs)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda _name: "/bin/pyfltr")
    monkeypatch.setattr(pyfltr_precommit.run_command, "verification_input_attributes", lambda *_args: {})
    monkeypatch.setattr(pyfltr_precommit.process_tree, "run_with_timeout", read_global_config)
    monkeypatch.setattr(pyfltr_precommit.process_tree.ReclaimError, "retry", retry)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", unexpected_check)
    args = ["src/a.py"]
    if record:
        args[:0] = ["--static-record", str(tmp_path / "new-record.json")]
    else:
        monkeypatch.setenv("DOTFILES_PRECOMMIT_STATIC_RECORD", str(saved))

    assert pyfltr_precommit.main(args) == 1
    assert calls == [error]
    assert not (tmp_path / "new-record.json").exists()
    diagnostic = capsys.readouterr().err
    assert "同じ操作を再実行" in diagnostic
    assert ("fixture: child remains" in diagnostic) is bool(remaining)


def test_current_branch_is_not_confused_by_same_named_tag(tmp_path: pathlib.Path) -> None:
    repository = precommit_repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "develop"], check=True)
    subprocess.run(["git", "-C", str(repository), "tag", "develop"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "develop"


@pytest.mark.parametrize(("run_id", "reused"), [("01RUN", True), (None, False)], ids=["specified-run", "automatic"])
def test_index_rewritten_after_boundary_by_stat_refresh(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, run_id: str | None, reused: bool
) -> None:
    repository = precommit_repository(tmp_path)
    time.sleep(1.05 - time.time() % 1)
    formatted_second = int(time.time())
    _set_second_precision_times(repository, formatted_second)
    epoch = datetime.datetime.fromtimestamp(formatted_second, tz=datetime.UTC)
    time.sleep(formatted_second + 1.05 - time.time())

    subprocess.run(["git", "-C", str(repository), "update-index", "--really-refresh"], check=False, capture_output=True)
    index = repository / ".git" / "index"
    os.utime(index)
    install_precommit_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=(epoch + datetime.timedelta(seconds=1.012)).isoformat(),
        launch_boundary_at=(epoch + datetime.timedelta(seconds=1)).isoformat(),
    )

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is reused
