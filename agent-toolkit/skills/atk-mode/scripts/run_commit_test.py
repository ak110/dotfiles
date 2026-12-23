import argparse
import json
import os
import pathlib
import shlex
import signal
import sys
import time

import psutil
import pytest
import yaml
from agent_toolkit._atk import run_script
from agent_toolkit._common import commit_hook_environment, process_tree
from agent_toolkit._hooks.pretooluse import shell_checks
from agent_toolkit._testing import git_repository


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
def test_public_commit_forwards_git_exit_code(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"tracked": "base"}, commit_message="基点")
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "hook-ran"
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf rejected > {shlex.quote(str(marker))}\nexit 7\n", encoding="utf-8")
    hook.chmod(0o755)
    git_repository.run_git(repo, "config", "core.hooksPath", str(hooks))
    (repo / "tracked").write_text("changed", encoding="utf-8")
    git_repository.run_git(repo, "add", "tracked")
    monkeypatch.chdir(repo)
    result = run_script.dispatch(
        argparse.Namespace(
            script_name="commit-with-timeout", script_args=["-C", str(repo), "--timeout", "10", "--", "-m", "終了コードの確認"]
        )
    )

    assert result == 1
    assert marker.read_text(encoding="utf-8") == "rejected"
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    assert git_repository.git_output(repo, "show", ":tracked") == "changed"


def _holds_resources(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


@pytest.mark.skipif(os.name != "posix", reason="Git hookとSIGINTの公開操作はPOSIX専用")
def test_public_commit_finishes_hook_with_a_waiting_verification(tmp_path: pathlib.Path) -> None:
    """競合待機者がいてもhookを自己待機させず、commit終了後に次の検証へ枠を返す。"""
    environment = dict(os.environ)
    # 競合状態の故障注入を他の検証から分離し、このテストの子だけで同じ枠を共有する。
    environment.update(PYTHONPATH=str(run_script.PLUGIN_ROOT), PYFLTR_CACHE_DIR=str(tmp_path / "cache"))
    repo = git_repository.init_repository(tmp_path / "repo", files={"tracked": "base"}, commit_message="基点")
    ready, waiting, release, complete, acquired = [
        tmp_path / name for name in ("ready", "waiting", "release", "complete", "acquired")
    ]
    helper = tmp_path / "hook.py"
    helper.write_text(
        "import pathlib,sys,time\nfrom pyfltr.command import execution_slot as slot\n"
        f"ready=pathlib.Path({str(ready)!r}); waiting=pathlib.Path({str(waiting)!r})\n"
        f"release=pathlib.Path({str(release)!r}); complete=pathlib.Path({str(complete)!r})\n"
        f"acquired=pathlib.Path({str(acquired)!r})\n"
        "if sys.argv[1]=='hook':\n"
        " with slot.hold(label='hook'):\n"
        "  ready.touch(); deadline=time.monotonic()+10\n"
        "  while not release.exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
        "  assert release.exists()\n"
        "  complete.touch()\n"
        "else:\n"
        " def on_wait(_owner): waiting.touch()\n"
        " with slot.hold(label='waiter',on_wait=on_wait): acquired.touch()\n",
        encoding="utf-8",
    )
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(helper), "hook"]) + "\n", encoding="utf-8")
    hook.chmod(0o755)
    git_repository.run_git(repo, "config", "core.hooksPath", str(hooks))
    (repo / "tracked").write_text("changed", encoding="utf-8")
    git_repository.run_git(repo, "add", "tracked")
    command = [
        sys.executable,
        "-m",
        "agent_toolkit.atk",
        "run-script",
        "commit-with-timeout",
        "--",
        "-C",
        str(repo),
        "--timeout",
        "10",
        "--",
        "-m",
        "競合待機の確認",
    ]
    stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
    with (
        stdout.open("wb") as out,
        stderr.open("wb") as err,
        process_tree.process_scope(command, cwd=repo, env=environment, stdout=out, stderr=err) as commit,
    ):
        deadline = time.monotonic() + 10
        while not ready.exists() and commit.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), stderr.read_text(encoding="utf-8")
        with process_tree.process_scope(
            [sys.executable, str(helper), "waiter"], env=environment, stdout=out, stderr=err
        ) as waiter:
            deadline = time.monotonic() + 10
            while not waiting.exists() and waiter.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert waiting.exists(), stderr.read_text(encoding="utf-8")
            release.touch()
            assert commit.wait(timeout=15) == 0, stderr.read_text(encoding="utf-8")
            assert waiter.wait(timeout=15) == 0, stderr.read_text(encoding="utf-8")
    assert complete.exists() and acquired.exists()


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
@pytest.mark.parametrize("hook_kind", ["file", "forwarded", "configured"])
def test_public_commit_counts_slot_wait_in_timeout_and_does_not_start_commit(tmp_path: pathlib.Path, hook_kind: str) -> None:
    environment = dict(os.environ)
    environment.pop(commit_hook_environment.HOOKS_ENV, None)
    environment.pop("GIT_CONFIG_PARAMETERS", None)
    environment.update(PYTHONPATH=str(run_script.PLUGIN_ROOT), PYFLTR_CACHE_DIR=str(tmp_path / "cache"))
    repo = git_repository.init_repository(tmp_path / "repo", files={"tracked": "base"}, commit_message="基点")
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    (repo / "tracked").write_text("changed", encoding="utf-8")
    git_repository.run_git(repo, "add", "tracked")
    hooks = repo / ".git" / "hooks"
    hook = tmp_path / "configured-hook" if hook_kind == "configured" else hooks / "commit-msg"
    hook.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    hook.chmod(0o755)
    if hook_kind == "configured":
        git_repository.run_git(repo, "config", "hook.regression.event", "commit-msg")
        git_repository.run_git(repo, "config", "hook.regression.command", str(hook))
    if hook_kind == "forwarded":
        _install_test_forwarders(tmp_path, environment)
    held = tmp_path / "held"
    holder_code = (
        "import pathlib,sys,time\nfrom pyfltr.command import execution_slot as slot\n"
        "with slot.hold(label='holder'):\n pathlib.Path(sys.argv[1]).touch(); time.sleep(60)\n"
    )
    command = [sys.executable, "-m", "agent_toolkit.atk", "run-script", "commit-with-timeout", "--"]
    command += ["-C", str(repo), "--timeout", "2", "--", "-m", "枠待ちの上限の確認"]
    stderr = tmp_path / "stderr"
    with process_tree.process_scope([sys.executable, "-c", holder_code, str(held)], env=environment) as holder:
        deadline = time.monotonic() + 10
        while not held.exists() and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert held.exists()
        started = time.monotonic()
        with stderr.open("wb") as err, process_tree.process_scope(command, cwd=repo, env=environment, stderr=err) as commit:
            code = commit.wait(timeout=30)
        elapsed = time.monotonic() - started
        holder.kill()

    assert code == 124, stderr.read_text(encoding="utf-8")
    assert elapsed < 20
    message = stderr.read_text(encoding="utf-8")
    assert "commitは開始していない" in message
    assert message.count("その解放を待ってからcommitを開始する") == 1, message
    assert "label=holder" in message
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
    assert git_repository.git_output(repo, "diff", "--cached", "--name-only") == "tracked"


def _install_test_forwarders(tmp_path: pathlib.Path, environment: dict[str, str]) -> None:
    forwarders = tmp_path / "forwarders"
    plugin = tmp_path / "plugin"
    launcher = plugin / "scripts" / "launch.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        f"import os, sys\nos.execv({sys.executable!r}, [{sys.executable!r}, '-m',"
        " 'agent_toolkit._hooks.git_commit_msg', *sys.argv[2:]])\n",
        encoding="utf-8",
    )
    target = plugin / "agent_toolkit" / "_hooks" / "git_commit_msg.py"
    target.parent.mkdir(parents=True)
    target.touch()
    commit_hook_environment.install(forwarders, plugin)
    environment[commit_hook_environment.HOOKS_ENV] = str(forwarders)
    environment["GIT_CONFIG_PARAMETERS"] = commit_hook_environment.config_parameter(forwarders)


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
@pytest.mark.parametrize("forwarding", [False, True])
def test_public_commit_without_executable_checks_finishes_before_slot_is_released(
    tmp_path: pathlib.Path, forwarding: bool
) -> None:
    environment = dict(os.environ)
    environment.pop(commit_hook_environment.HOOKS_ENV, None)
    environment.pop("GIT_CONFIG_PARAMETERS", None)
    trace = tmp_path / "git-trace.jsonl"
    environment.update(
        PYTHONPATH=str(run_script.PLUGIN_ROOT), PYFLTR_CACHE_DIR=str(tmp_path / "cache"), GIT_TRACE2_EVENT=str(trace)
    )
    repo = git_repository.init_repository(tmp_path / "repo", files={"tracked": "base"}, commit_message="基点")
    if forwarding:
        _install_test_forwarders(tmp_path, environment)
    held = tmp_path / "held"
    holder_code = (
        "import pathlib,sys,time\nfrom pyfltr.command import execution_slot as slot\n"
        "with slot.hold(label='holder'):\n pathlib.Path(sys.argv[1]).touch(); time.sleep(60)\n"
    )
    command = [
        sys.executable,
        "-m",
        "agent_toolkit.atk",
        "run-script",
        "commit-with-timeout",
        "--",
        "-C",
        str(repo),
        "--timeout",
        "12",
        "--",
        "--allow-empty",
        "-m",
        "枠待ちなしの確認",
    ]
    with process_tree.process_scope([sys.executable, "-c", holder_code, str(held)], env=environment) as holder:
        deadline = time.monotonic() + 10
        while not held.exists() and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert held.exists()
        with process_tree.process_scope(command, cwd=repo, env=environment) as commit:
            assert commit.wait(timeout=15) == 0
        assert holder.poll() is None
        holder.kill()

    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert any(event.get("hook_name") == "pre-commit" for event in events) is forwarding
    assert git_repository.git_output(repo, "log", "-1", "--format=%s") == "枠待ちなしの確認"


@pytest.mark.skipif(os.name != "posix", reason="SIGINTとprekの退避復元の入口はPOSIX専用")
@pytest.mark.parametrize("termination", ["timeout", "interrupt"])
def test_public_commit_reclaims_detached_verifier_and_restores_unstaged_changes(
    tmp_path: pathlib.Path, termination: str
) -> None:
    environment = dict(os.environ)
    prek = pathlib.Path(sys.executable).absolute().with_name("prek")
    assert prek.is_file() and os.access(prek, os.X_OK), f"{prek} を実行できません。make sync を実行してください。"
    environment.update(PYTHONPATH=str(run_script.PLUGIN_ROOT), PREK_HOME=str(tmp_path / "prek"))
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main")
    tracked = repo / "tracked.txt"
    tracked.write_text("base\n", encoding="utf-8")
    initial = git_repository.commit_all(repo, "基点")
    marker = tmp_path / "child.pid"
    hook_program = tmp_path / "verifier.py"
    hook_program.write_text(
        "import pathlib,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],start_new_session=True)\n"
        f"marker=pathlib.Path({str(marker)!r}); pending=marker.with_suffix('.pending')\n"
        "pending.write_text(str(child.pid)); pending.replace(marker)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    config = repo / ".pre-commit-config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "repo": "local",
                        "hooks": [
                            {
                                "id": "verifier",
                                "name": "verifier",
                                "language": "system",
                                "entry": shlex.join([sys.executable, str(hook_program)]),
                                "pass_filenames": False,
                                "always_run": True,
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    pre_commit = hooks / "pre-commit"
    pre_commit.write_text("#!/bin/sh\nexec " + shlex.join([str(prek), "run", "--config", str(config)]) + "\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    git_repository.run_git(repo, "config", "core.hooksPath", str(hooks))
    git_repository.run_git(repo, "add", ".pre-commit-config.yaml")
    tracked.write_text("unstaged\n", encoding="utf-8")
    stdout, stderr = tmp_path / "stdout", tmp_path / "stderr"
    command = [
        sys.executable,
        "-m",
        "agent_toolkit.atk",
        "run-script",
        "commit-with-timeout",
        "--",
        "-C",
        str(repo),
        "--timeout",
        "3" if termination == "timeout" else "20",
        "--",
        "-m",
        "中断の確認",
    ]
    with (
        process_tree.process_scope([sys.executable, "-c", "import time; time.sleep(60)"], env=environment) as unrelated,
        stdout.open("wb") as out,
        stderr.open("wb") as err,
        process_tree.process_scope(command, cwd=repo, env=environment, start_new_session=True, stdout=out, stderr=err) as owned,
    ):
        known: list[psutil.Process] = []
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and owned.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert marker.exists(), stderr.read_text(encoding="utf-8")
            child = psutil.Process(int(marker.read_text(encoding="utf-8")))
            known = process_tree.collect_descendants(owned.pid)
            assert os.getsid(child.pid) != os.getsid(owned.pid)
            if termination == "interrupt":
                os.killpg(owned.pid, signal.SIGINT)
            assert owned.wait(timeout=30) == (124 if termination == "timeout" else 130), stderr.read_text(encoding="utf-8")
            assert ("Gitの起動後に時間上限" in stderr.read_text(encoding="utf-8")) is (termination == "timeout")
            assert not _holds_resources(child)
            assert not any(_holds_resources(process) for process in known)
            assert tracked.read_text(encoding="utf-8") == "unstaged\n"
            assert unrelated.poll() is None
            assert git_repository.git_output(repo, "rev-parse", "HEAD") == initial
        finally:
            process_tree.stop_tree(None, known=known)


@pytest.mark.skipif(os.name != "posix", reason="SIGINTとprekの退避復元の入口はPOSIX専用")
@pytest.mark.timeout(60)
def test_public_commit_interruption_waits_for_restore_slower_than_reclaim_grace(tmp_path: pathlib.Path) -> None:
    environment = dict(os.environ)
    prek = pathlib.Path(sys.executable).absolute().with_name("prek")
    assert prek.is_file() and os.access(prek, os.X_OK), f"{prek} を実行できません。make sync を実行してください。"
    environment.update(PYTHONPATH=str(run_script.PLUGIN_ROOT), PREK_HOME=str(tmp_path / "prek"))
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main")
    stashed = tmp_path / "stashed"
    delay = process_tree.RECLAIM_TIMEOUT_SECONDS + 1
    smudge = f"if [ -e {shlex.quote(str(stashed))} ]; then sleep {delay}; else : > {shlex.quote(str(stashed))}; fi; cat"
    git_repository.run_git(repo, "config", "filter.slow.clean", "cat")
    git_repository.run_git(repo, "config", "filter.slow.smudge", smudge)
    (repo / ".gitattributes").write_text("tracked.txt filter=slow\n", encoding="utf-8")
    tracked = repo / "tracked.txt"
    tracked.write_text("base\n", encoding="utf-8")
    initial = git_repository.commit_all(repo, "基点")
    marker = tmp_path / "hook.started"
    hook_program = tmp_path / "hook.py"
    hook_program.write_text(
        f"import pathlib,time\npathlib.Path({str(marker)!r}).write_text('started')\ntime.sleep(60)\n", encoding="utf-8"
    )
    config = repo / ".pre-commit-config.yaml"
    hook = {
        "id": "slow-restore",
        "name": "slow-restore",
        "language": "system",
        "entry": shlex.join([sys.executable, str(hook_program)]),
        "pass_filenames": False,
        "always_run": True,
    }
    config.write_text(yaml.safe_dump({"repos": [{"repo": "local", "hooks": [hook]}]}), encoding="utf-8")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    pre_commit = hooks / "pre-commit"
    pre_commit.write_text("#!/bin/sh\nexec " + shlex.join([str(prek), "run", "--config", str(config)]) + "\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    git_repository.run_git(repo, "config", "core.hooksPath", str(hooks))
    git_repository.run_git(repo, "add", ".pre-commit-config.yaml")
    tracked.write_text("unstaged\n", encoding="utf-8")
    stderr = tmp_path / "stderr"
    command = [sys.executable, "-m", "agent_toolkit.atk", "run-script", "commit-with-timeout", "--"]
    command += ["-C", str(repo), "--timeout", "40", "--", "-m", "復元の待ちの確認"]
    with (
        stderr.open("wb") as err,
        process_tree.process_scope(command, cwd=repo, env=environment, start_new_session=True, stderr=err) as owned,
    ):
        while not marker.exists() and owned.poll() is None:
            time.sleep(0.02)
        assert marker.exists() and stashed.exists(), stderr.read_text(encoding="utf-8")
        assert tracked.read_text(encoding="utf-8") == "base\n"
        os.killpg(owned.pid, signal.SIGINT)
        assert owned.wait() == 130, stderr.read_text(encoding="utf-8")
    assert tracked.read_text(encoding="utf-8") == "unstaged\n", stderr.read_text(encoding="utf-8")
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == initial


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
@pytest.mark.parametrize("inherited", [False, True])
def test_commit_goes_only_to_the_specified_repository_and_shows_it_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], inherited: bool
) -> None:
    """作業ディレクトリや`GIT_DIR`と別のリポジトリを指定すると、指定した方にだけcommitする。

    Gitの起動前にcommit先を表示する。  pyfltr: allow-comment
    """
    current = git_repository.init_repository(tmp_path / "current", files={"a": "base"}, commit_message="作業ディレクトリ側")
    target = git_repository.init_repository(tmp_path / "target", files={"b": "base"}, commit_message="指定した側")
    current_head = git_repository.git_output(current, "rev-parse", "HEAD")
    target_head = git_repository.git_output(target, "rev-parse", "HEAD")
    monkeypatch.chdir(current)
    if inherited:
        monkeypatch.setenv("GIT_DIR", str(current / ".git"))
    result = run_script.dispatch(
        argparse.Namespace(
            script_name="commit-with-timeout",
            script_args=["-C", str(target), "--timeout", "30", "--", "--allow-empty", "-m", "指定先へのcommit"],
        )
    )
    assert result == 0
    monkeypatch.delenv("GIT_DIR", raising=False)
    assert git_repository.git_output(current, "rev-parse", "HEAD") == current_head, "作業ディレクトリのリポジトリは変えない"
    assert git_repository.git_output(target, "log", "-1", "--format=%P %s") == f"{target_head} 指定先へのcommit"
    shown = capsys.readouterr().err
    branch = git_repository.git_output(target, "symbolic-ref", "--short", "HEAD")
    assert f"commit先: {target.resolve()}（branch: {branch}、HEAD: {target_head[:7]}" in shown
    assert "指定した側" in shown


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
@pytest.mark.parametrize("kind", ["missing", "relative", "not-worktree"])
def test_commit_without_an_absolute_worktree_fails_before_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    current = git_repository.init_repository(tmp_path / "current", files={"a": "base"}, commit_message="基点")
    target = git_repository.init_repository(tmp_path / "target", files={"b": "base"}, commit_message="基点")
    heads = {path: git_repository.git_output(path, "rev-parse", "HEAD") for path in (current, target)}
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(current)
    option = {"missing": [], "relative": ["-C", "../target"], "not-worktree": ["-C", str(plain)]}[kind]
    result = run_script.dispatch(
        argparse.Namespace(
            script_name="commit-with-timeout",
            script_args=[*option, "--timeout", "30", "--", "--allow-empty", "-m", "起動しないcommit"],
        )
    )
    assert result == 2
    assert {path: git_repository.git_output(path, "rev-parse", "HEAD") for path in heads} == heads
    error = capsys.readouterr().err
    assert "commitは開始していない" in error and "-C <commit先の作業ツリーの絶対パス>" in error


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
def test_slow_target_query_counts_in_timeout_and_does_not_start_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """commit先の確認も`--timeout`の上限に含め、確認の段階で止まったことを示す。  pyfltr: allow-comment"""
    target = git_repository.init_repository(tmp_path / "target", files={"b": "base"}, commit_message="基点")
    head = git_repository.git_output(target, "rev-parse", "HEAD")
    real_git = pathlib.Path(git_repository.git_output(target, "--exec-path")).parent.parent / "bin" / "git"
    if not real_git.exists():
        real_git = pathlib.Path("/usr/bin/git")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text(
        f'#!/bin/sh\ncase " $* " in *" rev-parse --show-toplevel "*) sleep 60;; esac\nexec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    (fake / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    started = time.monotonic()
    result = run_script.dispatch(
        argparse.Namespace(
            script_name="commit-with-timeout",
            script_args=["-C", str(target), "--timeout", "0.5", "--", "--allow-empty", "-m", "起動しないcommit"],
        )
    )
    assert result == 124
    assert time.monotonic() - started < 20, "commit先の確認を上限で打ち切る"
    assert git_repository.git_output(target, "rev-parse", "HEAD") == head
    error = capsys.readouterr().err
    assert "確認中に時間上限" in error and "commitは開始していない" in error


@pytest.mark.skipif(os.name != "posix", reason="commit入口はPOSIX専用")
@pytest.mark.parametrize(
    "options",
    [
        ["-C", "{target}", "--timeout", "30", "--"],
        ["--timeout", "30", "-C", "{target}", "--"],
        ["-C", "{target}", "--timeout=30", "--"],
        ["-C", "{target}", "-C", "{target}", "--timeout", "30", "--"],
        ["-C", "{target}", "--timeout", "30", "--timeout", "30", "--"],
        ["-C={target}", "--timeout", "30", "--"],
        ["-C", "{target}", "--timeo", "30", "--"],
        ["-C", "{target}", "--"],
        ["-C", "{target}", "--timeout", "30"],
    ],
)
def test_runner_accepts_exactly_the_forms_the_hook_reads_as_a_commit(
    tmp_path: pathlib.Path, options: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """実行側が受け付ける形と、hookがcommitと読む形を一致させる。

    hookが別の先と読むcommitを実行しない。  pyfltr: allow-comment
    """
    target = git_repository.init_repository(tmp_path / "target", files={"b": "base"}, commit_message="基点")
    head = git_repository.git_output(target, "rev-parse", "HEAD")
    arguments = [option.format(target=target) for option in options] + ["--allow-empty", "-m", "形の確認"]
    segments = shell_checks.extract_execution_segments(
        shlex.join(["atk", "run-script", "commit-with-timeout", "--", *arguments])
    )
    hook_reads = shell_checks.git_subcommand_tokens(segments[0])
    try:
        result = run_script.dispatch(argparse.Namespace(script_name="commit-with-timeout", script_args=arguments))
    except SystemExit as error:
        result = error.code
    capsys.readouterr()
    if hook_reads is None:
        assert result == 2
        assert git_repository.git_output(target, "rev-parse", "HEAD") == head
    else:
        assert result == 0
        assert git_repository.git_output(target, "log", "-1", "--format=%P %s") == f"{head} 形の確認"
