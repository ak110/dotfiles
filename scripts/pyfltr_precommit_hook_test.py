import json
import os
import pathlib
import shlex
import subprocess
import sys
import time

import pyfltr_precommit
import pytest
import yaml
from _pyfltr_precommit_test_support import _repository
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


def test_precommit_reuses_only_the_same_static_scope_and_preserves_pytest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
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


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("remaining", [[], ["fixture: child remains"]])
def test_static_confirmation_reclaims_same_children_before_returning_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: bool,
    remaining: list[str],
) -> None:
    monkeypatch.chdir(_repository(tmp_path))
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
