import itertools
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._common import network_retry
from agent_toolkit._git import command
from agent_toolkit._testing import git_repository


@pytest.mark.parametrize(
    ("verb", "diagnostic", "changed", "attempts"),
    [
        ("fetch", b"Connection reset by peer", None, 3),
        ("fetch", b"Permission denied (publickey)", None, 1),
        ("fetch", b" ! 51c974e..04b878f  main -> origin/main  (unable to update local ref)", None, 3),
        ("fetch", b" ! [rejected]  v1 -> v1  (would clobber existing tag)", None, 1),
        ("pull", b"Connection reset by peer", None, 3),
        ("pull", b"Connection reset by peer", "head", 1),
        ("pull", b"Connection reset by peer", "rebase", 1),
        ("push", b"Connection reset by peer", None, 3),
        ("push", b"Connection reset by peer", "head", 1),
        ("push", b"[rejected] (non-fast-forward)", None, 1),
    ],
)
def test_run_retries_only_the_same_safe_remote_operation(tmp_path, monkeypatch, verb, diagnostic, changed, attempts):
    repo = git_repository.init_repository(tmp_path / "repo", files={"seed": "base"}, commit_message="基点")
    launch = command._launch
    seen = []

    def fake_launch(argv, **kwargs):
        if argv == ["git", verb]:
            seen.append((argv, kwargs["timeout"]))
            if len(seen) < 3:
                if changed == "head":
                    (repo / "seed").write_text("changed", encoding="utf-8")
                    git_repository.commit_all(repo, "外から先行")
                if changed == "rebase":
                    (repo / ".git" / "rebase-merge").mkdir()
                return subprocess.CompletedProcess(argv, 128, b"", diagnostic)
            return subprocess.CompletedProcess(argv, 0, b"success", b"")
        return launch(argv, **kwargs)

    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", lambda op, **kwargs: retry(op, initial_delay=0.001, **kwargs))
    monkeypatch.setattr(command, "_launch", fake_launch)
    result = command.run([verb], cwd=repo, timeout=15, capture_output=True)

    assert len(seen) == attempts
    assert all(0 < limit <= 15 for _, limit in seen)
    assert all(later[1] < earlier[1] for earlier, later in itertools.pairwise(seen))
    if attempts == 3:
        assert result.returncode == 0 and result.stdout == b"success"
    else:
        assert result.returncode == 128 and result.stderr == diagnostic


@pytest.mark.parametrize("override", ["none", "environment", "repository"])
def test_ssh_defaults_do_not_replace_configured_commands(tmp_path, monkeypatch, override):
    repo = git_repository.init_repository(tmp_path / "repo", files={"seed": "base"}, commit_message="基点")
    launch = command._launch
    seen = []
    env = {}
    if override == "environment":
        env["GIT_SSH_COMMAND"] = "custom-ssh"
    if override == "repository":
        git_repository.run_git(repo, "config", "core.sshCommand", "custom-ssh")

    def fake_launch(argv, **kwargs):
        if argv == ["git", "fetch"]:
            seen.append(kwargs["env"].get("GIT_SSH_COMMAND", ""))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return launch(argv, **kwargs)

    monkeypatch.setattr(command, "_launch", fake_launch)
    command.run(["fetch"], cwd=repo, env=env, capture_output=True)
    assert len(seen) == 1
    if override == "none":
        assert "ServerAliveCountMax=3" in seen[0]
    else:
        assert seen[0] == ("custom-ssh" if override == "environment" else "")


@pytest.mark.parametrize("verb", ["pull", "fetch"])
@pytest.mark.parametrize("inspection_seconds", [7.9, 8.0])
def test_retry_preserves_whole_deadline_after_head_probe_or_lock_recovery(tmp_path, monkeypatch, verb, inspection_seconds):
    from types import SimpleNamespace

    now = 100.0
    transfers = []
    probes = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(command, "time", clock)
    monkeypatch.setattr(network_retry, "time", clock)

    def launch(argv, **kwargs):
        nonlocal now, probes
        if argv[1:3] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, b"base\n", b"")
        if argv[1:3] == ["rev-parse", "--path-format=absolute"]:
            probes += 1
            if probes == 3:
                now += inspection_seconds
            return subprocess.CompletedProcess(argv, 0, b"merge-head\nrebase-merge\nrebase-apply\n", b"")
        assert argv[1:] == [verb]
        transfers.append(kwargs["timeout"])
        if len(transfers) == 1:
            diagnostic = b"Connection reset by peer" if verb == "pull" else b"unable to create .lock"
            return subprocess.CompletedProcess(argv, 128, b"", diagnostic)
        now += 0.2
        return subprocess.CompletedProcess(argv, 0, b"late", b"")

    def recover(*_args, **_kwargs):
        nonlocal now
        now += inspection_seconds
        return SimpleNamespace(retry=True)

    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", lambda op, **kwargs: retry(op, initial_delay=0.001, **kwargs))
    monkeypatch.setattr(command, "_launch", launch)
    monkeypatch.setattr(command.stale_lock, "recover_after_failure", recover)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(subprocess.TimeoutExpired) as error:
        command.run([verb], cwd=tmp_path, timeout=8, capture_output=True, env={"GIT_SSH_COMMAND": "ssh"})
    assert error.value.timeout == 8
    assert transfers == pytest.approx([8.0, 0.1] if inspection_seconds < 8 else [8.0])


# 取得する値を送った後、手元がrefを更新する前に、別の操作を1回だけ割り込ませる。  pyfltr: allow-comment
_UPLOAD_PACK = """\
import os, pathlib, subprocess, sys

repo, commit, interference, log = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], pathlib.Path(sys.argv[4])
code = subprocess.run(["git", "upload-pack", *sys.argv[5:]]).returncode
first = not log.exists()
with log.open("a") as file:
    file.write("fetch\\n")
if first and interference == "advance":
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", commit], check=True, env=env)
elif first:
    (repo / ".git/refs/remotes/origin/main.lock").touch()
sys.exit(code)
"""


@pytest.mark.parametrize(
    ("interference", "options", "attempts"),
    [
        ("advance", [], 2),
        ("advance", ["--quiet"], 2),
        ("advance", ["--atomic"], 2),
        ("released", [], 2),
        ("held", [], 1),
    ],
)
def test_fetch_retries_after_losing_the_ref_race(tmp_path, monkeypatch, interference, options, attempts):
    """相手がrefを進めたか、ロックを放した後は取り直し、ロックが残る時は待ちを重ねずに失敗する。  pyfltr: allow-comment"""
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", "files")
    remote = git_repository.init_repository(tmp_path / "remote", initial_branch="main", files={"seed": "1"}, commit_message="1")
    repo = tmp_path / "repo"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(repo))
    (remote / "seed").write_text("2", encoding="utf-8")
    advanced = git_repository.commit_all(remote, "2")
    script, log = tmp_path / "upload_pack.py", tmp_path / "fetches.log"
    script.write_text(_UPLOAD_PACK, encoding="utf-8")
    words = [
        pathlib.Path(sys.executable).as_posix(),
        script.as_posix(),
        repo.as_posix(),
        advanced,
        interference,
        log.as_posix(),
    ]
    git_repository.run_git(repo, "config", "remote.origin.uploadpack", " ".join(f'"{word}"' for word in words))
    lock = repo / ".git/refs/remotes/origin/main.lock"
    recover = command.stale_lock.recover_after_failure

    def recover_after_interference(*args, **kwargs):
        # 残る時は、保持者が動いていて待ちの上限に達した結果にする。  pyfltr: allow-comment
        if interference == "held":
            return command.stale_lock.Recovery(False)
        # 失敗したfetchが終わった後、残ったロックを調べる前に、相手が更新を終える順序に固定する。  pyfltr: allow-comment
        lock.unlink(missing_ok=True)
        return recover(*args, **kwargs)

    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", lambda op, **kwargs: retry(op, initial_delay=0.001, **kwargs))
    monkeypatch.setattr(command.stale_lock, "recover_after_failure", recover_after_interference)
    result = command.run(["fetch", *options], cwd=repo, capture_output=True)

    assert log.read_text(encoding="utf-8").split() == ["fetch"] * attempts
    assert (result.returncode == 0) is (attempts == 2), result.stderr
    if attempts == 2:
        assert git_repository.git_output(repo, "rev-parse", "origin/main") == advanced
