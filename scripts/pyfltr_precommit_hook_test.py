import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator

import pyfltr_precommit
import pytest
import yaml
from _pyfltr_precommit_test_support import _repository
from agent_toolkit._atk import run_command
from agent_toolkit._common import commit_hook_environment, process_tree
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git
from agent_toolkit._testing.prek_tool import require_project_prek
from pyfltr.command import execution_slot


def test_precommit_reuses_only_the_same_static_scope(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repository(tmp_path)
    monkeypatch.chdir(repo)
    tool = pathlib.Path(sys.executable).resolve()
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    commit_all(repo, "検査環境")
    child = repo / ".venv" / "lint"
    child.parent.mkdir()
    child.write_text("success", encoding="utf-8")
    clock = time.time_ns
    monkeypatch.setattr(run_command.time, "time_ns", lambda: clock() + 2_000_000_000)
    settings = b'{"values": {}}'
    launched = []

    def run(cmd, **_kwargs):
        if cmd[0] == str(tool):
            if cmd[1] == "config":
                return subprocess.CompletedProcess(cmd, 0, settings)
            launched.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0)
        return subprocess_run(cmd, check=_kwargs.pop("check", False), **_kwargs)

    def fast(files, *, env=None):
        assert env is not None and env["PRE_COMMIT"] == "1"
        launched.append(files)
        return 0

    subprocess_run = subprocess.run
    which = pyfltr_precommit.shutil.which
    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kwargs: str(tool) if name == "pyfltr" else which(name, **kwargs)
    )
    monkeypatch.setattr(pyfltr_precommit, "_run_fast", fast)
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
    assert launched == [[target]] * 4


@pytest.mark.parametrize("failure", ["comment", "none", "excluded"])
def test_comment_check_runs_before_other_checks(tmp_path: pathlib.Path, failure: str) -> None:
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
    assert "--hook" in hooks[1]["entry"]
    repo = init_repository(
        tmp_path / "repo",
        initial_branch="lane",
        files={
            "input.py": '"""未登録の説明。"""\nx = 1\n' if failure == "comment" else "x = 1\n",
            "generated": "old\n",
            "vendor/code.py": '"""除外した説明。"""\n',
        },
        commit_message="基点",
    )
    mark = tmp_path / "run"
    write_targets = f"from pathlib import Path; import sys; Path({str(mark)!r}).write_text(chr(10).join(sys.argv[1:]))"
    (repo / "pyproject.toml").write_text(
        '[tool.pyfltr]\nextend-exclude = ["vendor/**"]\n'
        "[tool.pyfltr.custom-commands.marker]\n"
        'type = "linter"\nfast = true\ntargets = ["input.py", "generated"]\n'
        f"path = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(['-c', write_targets])}\n",
        encoding="utf-8",
    )
    assert hooks[0]["entry"].endswith("scripts/pyfltr_precommit.py --comment-check --")
    hooks[0]["entry"] = shlex.join(
        [sys.executable, str(pathlib.Path(pyfltr_precommit.__file__).resolve()), "--comment-check", "--"]
    )
    hooks[1]["entry"] = shlex.join([sys.executable, str(pathlib.Path(pyfltr_precommit.__file__).resolve()), "--hook"])
    hooks[1]["env"]["PATH"] = os.pathsep.join((str(pathlib.Path(sys.executable).parent), os.environ["PATH"]))
    config = repo / "prek-test.json"
    config.write_text(json.dumps({"repos": [{"repo": "local", "hooks": hooks}]}), encoding="utf-8")
    commit_all(repo, "検査設定")
    targets = ["vendor/code.py"]
    if failure != "excluded":
        targets.extend(["input.py", "generated"])
    result = subprocess.run(
        [str(require_project_prek()), "run", "--config", str(config), "--files", *targets],
        cwd=repo,
        env={**os.environ, "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert (result.returncode == 0) is (failure != "comment"), result.stdout + result.stderr
    assert mark.exists() is (failure == "none")
    if failure == "none":
        assert sorted(mark.read_text(encoding="utf-8").splitlines()) == ["generated", "input.py"]
    elif failure == "comment":
        assert "comment-check" in result.stdout and "Failed" in result.stdout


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
        if any(str(arg).endswith("pyfltr_precommit_fast.py") for arg in argv):
            pytest.fail("子孫の回収を試みた事前検査は静的検証へ進まない")
        return run(argv, *args, check=check, **kwargs)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda _name: "/bin/pyfltr")
    monkeypatch.setattr(run_command, "verification_input_attributes", lambda *_args: {})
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


@pytest.fixture(name="occupied_slots")
def _occupied_slots(tmp_path: pathlib.Path) -> Iterator[tuple[dict[str, str], Callable[[], None]]]:
    cache = tmp_path / "slots"
    env = dict(
        os.environ,
        PATH=os.pathsep.join((str(pathlib.Path(sys.executable).parent), os.environ["PATH"])),
        PYTHONDONTWRITEBYTECODE="1",
        PYFLTR_CACHE_DIR=str(cache),
        PYFLTR_EXECUTION_SLOTS="2",
        PYFLTR_GLOBAL_CONFIG=str(tmp_path / "no-global-config.toml"),
        PREK_HOME=str(tmp_path / "prek"),
    )
    code = (
        "import sys\nfrom pyfltr.command import execution_slot\n"
        "with execution_slot.hold(label='holder'):\n"
        "    sys.stdin.buffer.read()\n"
    )
    command = [sys.executable, "-c", code]
    with (
        process_tree.process_scope(command, env=env, stdin=subprocess.PIPE) as first,
        process_tree.process_scope(command, env=env, stdin=subprocess.PIPE) as second,
    ):
        deadline = time.monotonic() + 10
        while len(execution_slot.read_owners(cache / "locks")) != 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert {holder.pid for holder in execution_slot.read_owners(cache / "locks")} == {first.pid, second.pid}

        def release() -> None:
            for holder in (first, second):
                assert holder.stdin is not None
                holder.stdin.close()
                assert holder.wait(timeout=10) == 0

        yield env, release
        release()


def _slot_test_repository(tmp_path: pathlib.Path, env: dict[str, str]) -> tuple[pathlib.Path, pathlib.Path]:
    project = pathlib.Path(pyfltr_precommit.__file__).resolve().parent.parent
    config = yaml.safe_load((project / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    config["repos"] = [group for group in config["repos"] if group["repo"] == "local"]
    marker = tmp_path / "heavy-ran"
    short = tmp_path / "short-ran"
    mark_short = f"from pathlib import Path; Path({str(short)!r}).touch()"
    repo = init_repository(
        tmp_path / "repo",
        initial_branch="lane",
        files={
            ".gitignore": ".venv/\n",
            ".pre-commit-config.yaml": yaml.safe_dump(config),
            "input.py": "value = 1\n",
            "other.py": "other = 1\n",
            ".claude/skills/stale/SKILL.md": '---\nverifies: ["other.py"]\nverified-digest: stale\n---\n',
            "pyproject.toml": (
                '[project]\nname = "slot-test"\nversion = "0"\n'
                "[tool.pyfltr]\npython = true\ncomment-check = true\ncomment-check-fast = true\n"
                'pytest = true\npytest-fast-targets = ["*_test.py"]\npytest-always-targets = ["*_test.py"]\n'
                'pytest-args = ["-q", "-p", "no:cacheprovider"]\n'
                "[tool.pyfltr.custom-commands.dotfiles-test-copies]\n"
                'type = "linter"\nfast = true\ntargets = ["input.py"]\n'
                f"path = {json.dumps(sys.executable)}\nargs = {json.dumps(['-c', mark_short])}\n"
            ),
            "slot_test.py": f"from pathlib import Path\n\ndef test_slot():\n    Path({str(marker)!r}).touch()\n",
        },
        commit_message="基点",
    )
    (repo / ".venv").symlink_to(pathlib.Path(sys.executable).parent.parent, target_is_directory=True)
    (repo / "scripts").mkdir()
    for name in ("pyfltr_precommit.py", "pyfltr_precommit_fast.py"):
        shutil.copyfile(project / "scripts" / name, repo / "scripts" / name)
    commit_all(repo, "検証ランチャー")
    env.update(
        PYTHONPATH=os.pathsep.join((str(project), str(project / "agent-toolkit"), str(project / "scripts"))), UV_NO_SYNC="true"
    )
    subprocess.run([str(require_project_prek()), "install"], cwd=repo, env=env, check=True, timeout=15)
    return repo, marker


@pytest.mark.skipif(os.name != "posix", reason="期限付きcommitと仮想環境のシンボリックリンクを使用する")
@pytest.mark.timeout(60)
def test_short_static_checks_and_commits_finish_with_both_slots_occupied(
    tmp_path: pathlib.Path, occupied_slots: tuple[dict[str, str], Callable[[], None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    env, _ = occupied_slots
    repo, heavy = _slot_test_repository(tmp_path, env)
    python = pathlib.Path(sys.executable)
    stage = repo / "input.py"
    stage.write_text("value = 2\n", encoding="utf-8")
    run_git(repo, "add", stage.name)

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, cwd=repo, env=env, check=False, capture_output=True, text=True, timeout=40)

    comment = [str(python), "scripts/pyfltr_precommit.py", "--comment-check", "--", stage.name]
    assert run(comment).returncode == 0
    static = [str(python), "scripts/pyfltr_precommit.py", "--static-record", str(tmp_path / "static.json"), stage.name]
    result = run(static)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "static.json").is_file()
    result = run(["git", "commit", "-m", "通常のcommit"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "short-ran").is_file()

    stage.write_text('"""未登録の説明。"""\nvalue = 3\n', encoding="utf-8")
    run_git(repo, "add", stage.name)
    result = run(comment)
    assert result.returncode == 1 and f"{stage.name}:1" in result.stdout + result.stderr
    static[3] = str(tmp_path / "invalid.json")
    result = run(static)
    assert result.returncode != 0 and "comment-check" in result.stdout + result.stderr
    assert not (tmp_path / "invalid.json").exists()
    result = run(["git", "commit", "-m", "静的検査の失敗"])
    assert result.returncode != 0 and "comment-check" in result.stdout + result.stderr

    stage.write_text("value = 3\n", encoding="utf-8")
    run_git(repo, "add", stage.name)
    timed = [
        str(python),
        "-m",
        "agent_toolkit.atk",
        "run-script",
        "commit-with-timeout",
        "--",
        "-C",
        str(repo),
        "--timeout",
        "20",
        "--",
        "-m",
        "期限付きcommit",
    ]
    result = run(timed)
    assert result.returncode == 0, result.stdout + result.stderr

    forwarder = tmp_path / "forwarder"
    plugin = tmp_path / "plugin"
    launcher = plugin / "scripts/launch.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        f"import os, sys\nos.execv({str(python)!r}, [{str(python)!r}, '-m',"
        " 'agent_toolkit._hooks.git_commit_msg', *sys.argv[2:]])\n",
        encoding="utf-8",
    )
    target = plugin / "agent_toolkit/_hooks/git_commit_msg.py"
    target.parent.mkdir(parents=True)
    target.touch()
    forwarder.mkdir()
    with monkeypatch.context() as patch:
        patch.setenv("PATH", env["PATH"])
        commit_hook_environment.install(forwarder, plugin)
    for hook in forwarder.iterdir():
        if hook.name != "pre-commit":
            hook.unlink()
    env["GIT_CONFIG_PARAMETERS"] = commit_hook_environment.config_parameter(forwarder)
    stage.write_text("value = 4\n", encoding="utf-8")
    run_git(repo, "add", stage.name)
    result = run(timed)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git_output(repo, "show", "HEAD:input.py") == "value = 4"
    assert not heavy.exists()


@pytest.mark.skipif(os.name != "posix", reason="実Git hookと仮想環境のシンボリックリンクを使用する")
@pytest.mark.parametrize("branch", ["lane", "develop", "master", "main", None])
def test_commit_skips_pytest_and_preserves_unstaged_changes(
    tmp_path: pathlib.Path, occupied_slots: tuple[dict[str, str], Callable[[], None]], branch: str | None
) -> None:
    env, _ = occupied_slots
    repo, heavy = _slot_test_repository(tmp_path, env)
    if branch is None:
        run_git(repo, "checkout", "--detach", "HEAD")
    else:
        run_git(repo, "branch", "-M", branch)
    (repo / "input.py").write_text("value = 2\n", encoding="utf-8")
    run_git(repo, "add", "input.py")
    other = repo / "other.py"
    other.write_text("other = 2\n", encoding="utf-8")

    result = subprocess.run(
        ["git", "commit", "-m", "軽量検査"], cwd=repo, env=env, check=False, capture_output=True, text=True, timeout=15
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert git_output(repo, "show", "HEAD:input.py") == "value = 2"
    assert git_output(repo, "show", "HEAD:other.py") == "other = 1"
    assert other.read_text(encoding="utf-8") == "other = 2\n"
    assert not heavy.exists()


@pytest.mark.parametrize(
    ("staged", "blocked"),
    [
        pytest.param(["src/verified.py"], True, id="verified-code-without-record"),
        pytest.param([".claude/skills/stale/SKILL.md"], True, id="stale-skill-itself"),
        pytest.param(["src/other.py"], False, id="unrelated-to-stale-record"),
    ],
)
def test_commit_checks_only_verification_records_it_touches(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    staged: list[str],
    blocked: bool,
) -> None:
    skill = '---\nverifies: ["src/**/verified.py"]\nverified-digest: stale\n---\n本文\n'
    repo = init_repository(
        tmp_path / "repo",
        files={"src/verified.py": "x = 1\n", "src/other.py": "y = 1\n", ".claude/skills/stale/SKILL.md": skill},
        commit_message="基点",
    )
    monkeypatch.chdir(repo)
    for name in staged:
        (repo / name).write_text((repo / name).read_text(encoding="utf-8") + "\n", encoding="utf-8")
        run_git(repo, "add", name)

    assert pyfltr_precommit._check_verification_records(staged) == int(blocked)
    assert ("verification-sync: .claude/skills/stale/SKILL.md:" in capsys.readouterr().err) is blocked


def test_commit_passes_after_verification_record_follows_the_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = ".claude/skills/verified/SKILL.md"
    repo = init_repository(
        tmp_path / "repo",
        files={"src/verified.py": "x = 1\n", skill: '---\nverifies: ["src/verified.py"]\nverified-digest: none\n---\n'},
        commit_message="基点",
    )
    monkeypatch.chdir(repo)
    (repo / "src/verified.py").write_text("x = 2\n", encoding="utf-8")
    run_git(repo, "add", "src/verified.py")
    assert pyfltr_precommit._check_verification_records(["src/verified.py"]) == 1

    pyfltr_precommit.pyfltr.verification_sync.update(repo / skill)
    run_git(repo, "add", skill)
    assert pyfltr_precommit._check_verification_records(["src/verified.py", skill]) == 0


@pytest.mark.parametrize(("deleted", "blocked"), [("src/verified.py", True), ("src/other.py", False)])
def test_commit_checks_verification_records_for_deleted_files(tmp_path: pathlib.Path, deleted: str, blocked: bool) -> None:
    configuration = yaml.safe_load(pathlib.Path(".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hook = next(
        item
        for group in configuration["repos"]
        if group["repo"] == "local"
        for item in group["hooks"]
        if item["id"] == "verification-records"
    )
    assert hook["always_run"] and not hook["pass_filenames"]
    hook["entry"] = shlex.join(
        [sys.executable, str(pathlib.Path(pyfltr_precommit.__file__).resolve()), "--verification-records"]
    )
    skill = ".claude/skills/verified/SKILL.md"
    repo = init_repository(
        tmp_path / "repo",
        files={
            "src/verified.py": "x = 1\n",
            "src/other.py": "y = 1\n",
            "src/kept.py": "z = 1\n",
            skill: '---\nverifies: ["src/verified.py", "src/kept.py"]\nverified-digest: none\n---\n',
            "prek-test.json": json.dumps({"repos": [{"repo": "local", "hooks": [hook]}]}),
        },
        commit_message="基点",
    )
    subprocess.run([sys.executable, "-m", "pyfltr", "verification-sync", "--update", skill], cwd=repo, check=True, timeout=30)
    commit_all(repo, "記録")
    run_git(repo, "rm", "-q", deleted)
    result = subprocess.run(
        [str(require_project_prek()), "run", "--config", "prek-test.json"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert (result.returncode == 1) is blocked, result.stdout + result.stderr
    assert (f"verification-sync: {skill}:" in result.stdout + result.stderr) is blocked


@pytest.mark.parametrize(
    ("changed", "verified"),
    [("src/v.py", True), ("src/deep/v2.py", True), ("src/w.py", False), ("doc/a.md", True), ("doc/c.md", False)],
)
def test_commit_judges_verified_files_as_pyfltr_digest_does(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed: str, verified: bool
) -> None:
    skill = ".claude/skills/verified/SKILL.md"
    names = ["src/v.py", "src/deep/v2.py", "src/w.py", "doc/a.md", "doc/c.md"]
    repo = init_repository(
        tmp_path / "repo",
        files={
            **{name: "1\n" for name in names},
            skill: '---\nverifies: ["src/**/v*.py", "doc/[ab].md"]\nverified-digest: none\n---\n',
        },
        commit_message="基点",
    )
    monkeypatch.chdir(repo)
    pyfltr_precommit.pyfltr.verification_sync.update(repo / skill)
    commit_all(repo, "記録")
    (repo / changed).write_text("2\n", encoding="utf-8")
    run_git(repo, "add", changed)

    assert bool(pyfltr_precommit.pyfltr.verification_sync.check(repo, staged=True)) is verified
    assert pyfltr_precommit._check_verification_records([changed]) == int(verified)


def test_commit_checks_read_the_index_of_the_commit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`git commit -a`とパス指定のcommitは、標準と違うindexを`GIT_INDEX_FILE`でhookへ渡す。  pyfltr: allow-comment"""
    repo = init_repository(tmp_path / "repo", files={"tracked.py": ""}, commit_message="基準")
    (repo / "committed.py").touch()
    monkeypatch.chdir(repo)
    with monkeypatch.context() as scoped:
        scoped.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
        run_git(repo, "read-tree", "HEAD")
        run_git(repo, "add", "committed.py")
        assert pyfltr_precommit._staged_changes() == ["committed.py"]
    assert pyfltr_precommit._staged_changes() == []
