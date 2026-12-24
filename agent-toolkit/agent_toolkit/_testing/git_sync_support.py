import json
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._atk import git_sync, git_sync_lock
from agent_toolkit._testing import git_repository

REAL_GIT_CPU = pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitのindex・分岐・ローカルremoteへの保存/同"
        + "期を確認し、Git応答の模擬群は通常区分へ残す。同群Linu"
        + "x CI所有CPU最大0.442秒。"
    ),
)


@pytest.fixture(autouse=True)
def _agent_output_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_sync, "is_human_terminal", lambda: False)
    monkeypatch.setattr(git_sync_lock, "is_human_terminal", lambda: False)


@pytest.fixture(name="remote_sync")
def _remote_sync_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    original = git_sync._run_git_result

    def query(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        if args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]:
            return subprocess.CompletedProcess(args, 0, "origin/main\n", "")
        return original(args, cwd)

    monkeypatch.setattr(git_sync, "_run_git_result", query)


_PROC_RECEIVE = """\
import json, os, pathlib, subprocess, sys

state_path = pathlib.Path(sys.argv[1])
state = json.loads(state_path.read_text(encoding="utf-8"))


def read_packet():
    size = sys.stdin.buffer.read(4)
    if not size or size == b"0000":
        return None
    return sys.stdin.buffer.read(int(size, 16) - 4)


def write_packet(data):
    sys.stdout.buffer.write(b"%04x" % (len(data) + 4) + data)


while read_packet() is not None:
    pass
write_packet(b"version=1\\0")
sys.stdout.buffer.write(b"0000")
sys.stdout.buffer.flush()
commands = []
while (packet := read_packet()) is not None:
    commands.append(packet.decode().split())
env = {key: value for key, value in os.environ.items() if key != "GIT_QUARANTINE_PATH"}
for old, new, ref in commands:
    shown = subprocess.run(["git", "show", f"{new}:{state['path']}"], capture_output=True, text=True, env=env)
    if state["remaining"] > 0 and state["text"] in shown.stdout:
        state["remaining"] -= 1
        target = new if state["deliver"] else state["advance_to"]
        if target:
            subprocess.run(["git", "update-ref", ref, target, old], check=True, env=env)
        write_packet(f"ng {ref} {state['reason'].format(old=old, new=new)}".encode())
        outcome = "rejected"
    else:
        updated = subprocess.run(["git", "update-ref", ref, new, old], env=env)
        write_packet(f"ok {ref}".encode() if updated.returncode == 0 else f"ng {ref} failed to update ref".encode())
        outcome = "accepted" if updated.returncode == 0 else "failed"
    with open(state["log"], "a", encoding="utf-8") as log:
        log.write(outcome + "\\n")
sys.stdout.buffer.write(b"0000")
sys.stdout.buffer.flush()
state_path.write_text(json.dumps(state), encoding="utf-8")
"""


def reject_pushes(
    remote: pathlib.Path,
    reason: str,
    *,
    times: int = 1,
    advance_to: str | None = None,
    deliver: bool = False,
    only_if: tuple[str, str] = (".", ""),
) -> pathlib.Path:
    script = remote / "proc-receive.py"
    state = remote / "proc-receive.json"
    log = remote / "proc-receive.log"
    script.write_text(_PROC_RECEIVE, encoding="utf-8")
    path, text = only_if
    state.write_text(
        json.dumps(
            {
                "reason": reason,
                "remaining": times,
                "advance_to": advance_to,
                "deliver": deliver,
                "path": path,
                "text": text,
                "log": str(log),
            }
        ),
        encoding="utf-8",
    )
    log.write_text("", encoding="utf-8")
    hook = remote / "hooks" / "proc-receive"
    python = pathlib.Path(sys.executable).as_posix()
    hook.write_text(f'#!/bin/sh\nexec "{python}" "{script.as_posix()}" "{state.as_posix()}"\n', encoding="utf-8")
    hook.chmod(0o755)
    git_repository.run_git(remote, "config", "receive.procReceiveRefs", "refs/heads/main")
    return log


_INTERFERED_UPLOAD_PACK = """\
import os, pathlib, subprocess, sys

repo, commit, interference, log = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], pathlib.Path(sys.argv[4])
code = subprocess.run(["git", "upload-pack", *sys.argv[5:]]).returncode
first = not log.exists()
with log.open("a") as file:
    file.write("fetch\\n")
if first and interference == "advance":
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git = ["git", "-C", str(repo)]
    while subprocess.run([*git, "cat-file", "-e", commit], env=env, stderr=subprocess.DEVNULL).returncode:
        pass
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", commit], check=True, env=env)
elif first:
    (repo / ".git/refs/remotes/origin/main.lock").touch()
sys.exit(code)
"""


def interfere_with_fetch(repo: pathlib.Path, commit: str, interference: str) -> pathlib.Path:
    """Gitのfetchは、送り手のプロセスの終わりを待ってからrefを更新する。 pyfltr: allow-comment(外部制約)"""
    script, log = repo.with_name(f"{repo.name}-upload-pack.py"), repo.with_name(f"{repo.name}-fetches.log")
    script.write_text(_INTERFERED_UPLOAD_PACK, encoding="utf-8")
    python = pathlib.Path(sys.executable).as_posix()
    words = [python, script.as_posix(), repo.as_posix(), commit, interference, log.as_posix()]
    git_repository.run_git(repo, "config", "remote.origin.uploadpack", " ".join(f'"{word}"' for word in words))
    return log
