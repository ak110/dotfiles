from __future__ import annotations

import pathlib
import subprocess
import types

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import (  # noqa: F401
    REAL_GIT_CPU,
    _agent_output_fixture,
    reject_pushes,
)

_OLD_VALUE = "incorrect old value provided"
_MIGRATION = "unable to migrate objects to permanent storage"
_SHORT_LOCK_CONFLICT = "reference already exists"
_DECLINED = "protected branch hook declined"
_LOCK_CONFLICT = "cannot lock ref 'refs/heads/main': is at {new} but expected {old}"

pytestmark = REAL_GIT_CPU


def _clones(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    local = git_repository.init_repository(
        tmp_path / "local",
        initial_branch="main",
        origin=str(remote),
        files={"wi.md": "state: processing\n"},
        commit_message="base",
    )
    git_repository.run_git(local, "push", "--quiet", "--set-upstream", "origin", "main")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    git_repository.run_git(peer, "config", "user.name", "peer")
    git_repository.run_git(peer, "config", "user.email", "peer@example.invalid")
    return remote, local, peer


def _peer_commit(peer: pathlib.Path, name: str, text: str) -> str:
    (peer / name).write_text(text, encoding="utf-8")
    head = git_repository.commit_all(peer, f"peer {name}")
    git_repository.run_git(peer, "push", "--quiet", "origin", "HEAD:refs/heads/peer")
    return head


@pytest.fixture(name="sleeps")
def _sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(sleep=waited.append), raising=False)
    return waited


def _save(local: pathlib.Path, name: str, text: str, *, guarded: bool = False, verify=lambda: None) -> None:
    (local / name).write_text(text, encoding="utf-8")
    with git_sync.repo_lock(local):
        if guarded:
            wi_sync.commit_guarded(local, name, [name], verify)
        else:
            wi_sync.commit_and_push(local, name, [name])


@pytest.mark.parametrize("colored", [False, True])
@pytest.mark.parametrize("reason", [_OLD_VALUE, _MIGRATION, _SHORT_LOCK_CONFLICT])
def test_push_right_after_previous_push_resends_after_temporary_rejection(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], reason: str, colored: bool
) -> None:
    remote, local, _peer = _clones(tmp_path)
    if colored:
        git_repository.run_git(local, "config", "color.transport", "always")
    log = reject_pushes(remote, reason, only_if=("result.md", "adopted"))

    _save(local, "plan.md", "plan\n")
    _save(local, "result.md", "adopted\n")

    assert log.read_text(encoding="utf-8").split() == ["accepted", "rejected", "accepted"]
    assert sleeps == [2.0]
    assert git_repository.git_output(remote, "rev-parse", "main") == git_repository.git_output(local, "rev-parse", "HEAD")
    assert git_repository.git_output(remote, "show", "main:plan.md") == "plan"
    assert reason not in capsys.readouterr().err


@pytest.mark.parametrize("times", [1, 4])
def test_retry_budget_is_shared_after_switching_to_history_recovery(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], times: int
) -> None:
    remote, local, peer = _clones(tmp_path)
    advanced = _peer_commit(peer, "peer.md", "peer\n")
    log = reject_pushes(remote, _OLD_VALUE, times=times, advance_to=advanced)

    if times == 1:
        _save(local, "result.md", "adopted\n")
        assert git_repository.git_output(remote, "rev-parse", "main^") == advanced
        assert git_repository.git_output(remote, "show", "main:result.md") == "adopted"
    else:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            _save(local, "result.md", "adopted\n")
        assert _OLD_VALUE in failure.value.stderr
        assert git_repository.git_output(remote, "rev-parse", "main") == advanced

    assert log.read_text(encoding="utf-8").split() == ["rejected"] * times + ["accepted"] * (times == 1)
    assert sleeps == [4.0, 8.0][: times - 1]
    assert capsys.readouterr().err.count("[remote rejected]") == (times > 1)


@pytest.mark.parametrize("guarded", [False, True])
def test_retry_stops_inside_lock_deadline_with_first_diagnostic(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool
) -> None:
    remote, local, _peer = _clones(tmp_path)
    start = git_repository.git_output(local, "rev-parse", "HEAD")
    log = reject_pushes(remote, _OLD_VALUE, times=99)

    with git_command.timeout_scope(git_sync._ROLLBACK_RESERVE_SECONDS + 3.0), pytest.raises(subprocess.CalledProcessError):
        _save(local, "result.md", "adopted\n", guarded=guarded)

    assert sleeps == [2.0]
    assert log.read_text(encoding="utf-8").split() == ["rejected", "rejected"]
    assert capsys.readouterr().err.count(_OLD_VALUE) == 1
    assert (git_repository.git_output(local, "rev-parse", "HEAD") == start) is guarded


def _pad_status_column(local: pathlib.Path) -> None:
    """private-notesは省略したOIDが9桁になる大きさで、拒否行は`! [remote rejected]     master -> master (...)`になる（
    2026年12月8日の`atk wi adopt`の保存出力）。 pyfltr: allow-comment(外部制約)
    """
    git_repository.run_git(local, "config", "core.abbrev", "9")


@pytest.mark.parametrize("padded", [False, True], ids=["single-space", "padded-status"])
@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("delivered", [True, False], ids=["remote-has-head", "remote-unchanged"])
def test_cannot_lock_ref_rejection_ends_with_remote_holding_head(
    tmp_path: pathlib.Path,
    sleeps: list[float],
    capsys: pytest.CaptureFixture[str],
    guarded: bool,
    delivered: bool,
    padded: bool,
) -> None:
    remote, local, _peer = _clones(tmp_path)
    if padded:
        _pad_status_column(local)
    log = reject_pushes(remote, _LOCK_CONFLICT, deliver=delivered)

    _save(local, "result.md", "adopted\n", guarded=guarded, verify=lambda: _verify_wi_unchanged(local))

    assert log.read_text(encoding="utf-8").split() == ["rejected"] + ["accepted"] * (not delivered)
    assert sleeps == ([] if delivered else [2.0])
    assert git_repository.git_output(remote, "rev-parse", "main") == git_repository.git_output(local, "rev-parse", "HEAD")
    assert git_repository.git_output(remote, "show", "main:result.md") == "adopted"
    assert "cannot lock ref" not in capsys.readouterr().err


def _race_once(remote: pathlib.Path, advanced: str) -> None:
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        'rm -f "$0"\n'
        "unset GIT_QUARANTINE_PATH GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES\n"
        f"git update-ref refs/heads/main {advanced}\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


def _race_each_push(remote: pathlib.Path, advances: list[str]) -> None:
    queue = remote / "race-queue"
    queue.write_text("".join(f"{oid}\n" for oid in advances), encoding="utf-8")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        f'queue="{queue.as_posix()}"\n'
        'next=$(head -n 1 "$queue")\n'
        '[ -n "$next" ] || exit 0\n'
        'tail -n +2 "$queue" > "$queue.tmp" && mv "$queue.tmp" "$queue"\n'
        "unset GIT_QUARANTINE_PATH GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES\n"
        'git update-ref refs/heads/main "$next"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)


def _lock_ref_once(remote: pathlib.Path) -> pathlib.Path:
    record = remote / "pre-receive.log"
    hook = remote / "hooks" / "pre-receive"
    lock = remote / "refs" / "heads" / "main.lock"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ -f "{record.as_posix()}" ]; then rm -f "{lock.as_posix()}"; echo second >> "{record.as_posix()}"; exit 0; fi\n'
        f'echo first > "{record.as_posix()}"\n'
        f': > "{lock.as_posix()}"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)
    return record


@pytest.mark.parametrize("guarded", [False, True])
def test_push_waits_and_resends_while_another_push_holds_the_ref_lock(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool
) -> None:
    remote, local, _peer = _clones(tmp_path)
    record = _lock_ref_once(remote)

    _save(local, "result.md", "adopted\n", guarded=guarded, verify=lambda: _verify_wi_unchanged(local))

    assert record.read_text(encoding="utf-8").split() == ["first", "second"]
    assert sleeps == [2.0]
    assert git_repository.git_output(remote, "show", "main:result.md") == "adopted"
    assert git_repository.git_output(local, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "main")
    assert "[remote rejected]" not in capsys.readouterr().err


def _verify_wi_unchanged(local: pathlib.Path) -> None:
    if git_repository.git_output(local, "show", "@{u}:wi.md") != "state: processing":
        raise WebInputError("確認の後に他の更新で着手し直された", next_action="現在の状態を照会する")


@pytest.mark.parametrize("guarded", [False, True])
def test_concurrent_push_on_another_file_keeps_both_updates(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool
) -> None:
    remote, local, peer = _clones(tmp_path)
    advanced = _peer_commit(peer, "other.md", "peer\n")
    _race_once(remote, advanced)

    _save(local, "result.md", "adopted\n", guarded=guarded, verify=lambda: _verify_wi_unchanged(local))

    assert git_repository.git_output(remote, "rev-parse", "main^") == advanced
    assert git_repository.git_output(remote, "show", "main:other.md") == "peer"
    assert git_repository.git_output(remote, "show", "main:result.md") == "adopted"
    assert git_repository.git_output(local, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "main")
    assert not sleeps
    assert "failed to update ref" not in capsys.readouterr().err


@pytest.mark.parametrize("padded", [False, True], ids=["single-space", "padded-status"])
@pytest.mark.parametrize("guarded", [False, True])
def test_upstream_advancing_on_every_resend_keeps_every_actors_update(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool, padded: bool
) -> None:
    remote, local, peer = _clones(tmp_path)
    if padded:
        _pad_status_column(local)
    first = _peer_commit(peer, "peer-1.md", "adopted\n")
    second_peer = tmp_path / "peer-2"
    git_repository.run_git(tmp_path, "clone", "--quiet", "--branch", "peer", str(remote), str(second_peer))
    git_repository.run_git(second_peer, "config", "user.name", "peer-2")
    git_repository.run_git(second_peer, "config", "user.email", "peer-2@example.invalid")
    second = _peer_commit(second_peer, "peer-2.md", "rejected\n")
    _race_each_push(remote, [first, second])

    _save(local, "result.md", "adopted\n", guarded=guarded, verify=lambda: _verify_wi_unchanged(local))

    assert (remote / "race-queue").read_text(encoding="utf-8") == ""
    assert git_repository.git_output(remote, "rev-parse", "main^") == second
    assert git_repository.git_output(remote, "rev-parse", "main^^") == first
    assert git_repository.git_output(remote, "show", "main:peer-1.md") == "adopted"
    assert git_repository.git_output(remote, "show", "main:peer-2.md") == "rejected"
    assert git_repository.git_output(remote, "show", "main:result.md") == "adopted"
    assert git_repository.git_output(local, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "main")
    assert not sleeps
    assert "failed to update ref" not in capsys.readouterr().err


def test_concurrent_push_on_the_same_wi_rejects_the_later_update(tmp_path: pathlib.Path, sleeps: list[float]) -> None:
    remote, local, peer = _clones(tmp_path)
    start = git_repository.git_output(local, "rev-parse", "HEAD")
    advanced = _peer_commit(peer, "wi.md", "state: inbox\n")
    _race_once(remote, advanced)

    with pytest.raises(WebInputError):
        _save(local, "wi.md", "state: done\n", guarded=True, verify=lambda: _verify_wi_unchanged(local))

    assert git_repository.git_output(remote, "rev-parse", "main") == advanced
    assert git_repository.git_output(remote, "show", "main:wi.md") == "state: inbox"
    assert git_repository.git_output(local, "rev-parse", "HEAD") == start
    assert not sleeps


def _fake_ssh(tmp_path: pathlib.Path, local: pathlib.Path, message: str, code: int) -> pathlib.Path:
    record = tmp_path / "ssh.log"
    script = tmp_path / "ssh.sh"
    script.write_text(f'#!/bin/sh\necho "$*" >> "{record.as_posix()}"\necho "{message}" >&2\nexit {code}\n', encoding="utf-8")
    git_repository.run_git(local, "config", "core.sshCommand", f'sh "{script.as_posix()}"')
    git_repository.run_git(local, "remote", "set-url", "origin", "ssh://git@example.invalid/notes.git")
    return record


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("failure", ["authentication", "missing-remote"])
def test_other_push_failures_send_no_second_push(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool, failure: str
) -> None:
    _remote, local, _peer = _clones(tmp_path)
    start = git_repository.git_output(local, "rev-parse", "HEAD")
    verified: list[bool] = []
    if failure == "authentication":
        record = _fake_ssh(tmp_path, local, "git@example.invalid: Permission denied (publickey).", 255)
        diagnostic = "Permission denied (publickey)."
    else:
        record = _fake_ssh(tmp_path, local, "ERROR: Repository not found.", 1)
        diagnostic = "ERROR: Repository not found."

    with pytest.raises(subprocess.CalledProcessError) as raised:
        _save(local, "result.md", "adopted\n", guarded=guarded, verify=lambda: verified.append(True))

    pushes = [line for line in record.read_text(encoding="utf-8").splitlines() if "git-receive-pack" in line]
    assert len(pushes) == 1, pushes
    assert diagnostic in raised.value.stderr
    assert diagnostic in capsys.readouterr().err
    assert not verified and not sleeps
    assert (git_repository.git_output(local, "rev-parse", "HEAD") == start) is guarded


@pytest.mark.parametrize("guarded", [False, True])
def test_permanent_remote_rejection_fails_with_first_diagnostic_after_all_resends(
    tmp_path: pathlib.Path, sleeps: list[float], capsys: pytest.CaptureFixture[str], guarded: bool
) -> None:
    remote, local, _peer = _clones(tmp_path)
    start = git_repository.git_output(local, "rev-parse", "HEAD")
    log = reject_pushes(remote, _DECLINED, times=99)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        _save(local, "result.md", "adopted\n", guarded=guarded)

    assert _DECLINED in raised.value.stderr
    assert log.read_text(encoding="utf-8").split() == ["rejected"] * 4
    assert sleeps == [2.0, 4.0, 8.0]
    assert capsys.readouterr().err.count(_DECLINED) == 1
    assert (git_repository.git_output(local, "rev-parse", "HEAD") == start) is guarded


def test_exclusive_claim_does_not_resend_after_temporary_rejection(tmp_path: pathlib.Path, sleeps: list[float]) -> None:
    remote, local, _peer = _clones(tmp_path)
    log = reject_pushes(remote, _OLD_VALUE)
    (local / "wi.md").write_text("state: processing\nowner: me\n", encoding="utf-8")

    with git_sync.repo_lock(local), pytest.raises(subprocess.CalledProcessError):
        wi_sync.commit_and_push(local, "claim", ["wi.md"], exclusive_claim=True)

    assert log.read_text(encoding="utf-8").split() == ["rejected"]
    assert not sleeps


@pytest.mark.parametrize("peer_advances", [False, True])
def test_guarded_push_keeps_delivered_revision_after_lost_response(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, peer_advances: bool
) -> None:
    remote, local, peer = _clones(tmp_path)
    run = wi_sync.run_git
    pushed: list[str] = []

    def lose_response(args, cwd, **kwargs):
        run(args, cwd, **kwargs)
        if args == ["push"]:
            pushed.append(git_repository.git_output(remote, "rev-parse", "main"))
            if peer_advances:
                git_repository.run_git(peer, "pull", "--ff-only")
                (peer / "other.md").write_text("peer", encoding="utf-8")
                git_repository.commit_all(peer, "peer")
                git_repository.run_git(peer, "push", "--quiet")
            raise subprocess.CalledProcessError(128, args, stderr="Connection reset by peer")

    monkeypatch.setattr(wi_sync, "run_git", lose_response)
    _save(local, "wi.md", "state: adopted\n", guarded=True, verify=lambda: _verify_wi_unchanged(local))
    assert pushed == [git_repository.git_output(local, "rev-parse", "HEAD")]
    assert git_repository.git_output(remote, "show", "main:wi.md") == "state: adopted"
