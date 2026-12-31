from __future__ import annotations

import pathlib
import shlex
import subprocess
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.wi import frontmatter, sync
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, reject_pushes
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi
from agent_toolkit._testing.wi_mutations_transitions_support import _set_agent_environment

pytestmark = REAL_GIT_CPU

_TARGET = "20261226-100000-001.md"
_OTHER = "20261226-100000-002.md"
_ALL = ("--all", "--yes")
_PEER_OWNER = (
    "state: processing\nowner:\n  id: 0123456789abcdef0123456789abcdef\n  host: elsewhere\n  user: other\n"
    "  system: Linux\n  kind: delegate\n  session: other-session\n  acquired: '2026-12-26T00:00:00+00:00'\n"
)


@pytest.fixture(name="places")
def _places(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "private-notes", initial_branch="main", origin=str(remote))
    write_awi(notes, _TARGET)
    git_repository.commit_all(notes, "inbox")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    return remote, notes, peer


@pytest.fixture(name="waited")
def _waited(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(time=time.time, sleep=waited.append))
    return waited


def _start(notes: pathlib.Path, *targets: str) -> Any:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", *targets, "--target-repo=github.com/example/repo"], home=notes.parent)
    return result.value.code


def _before_first_push(monkeypatch: pytest.MonkeyPatch, peer: pathlib.Path, change: Callable[[], object]) -> None:
    push = sync._push_claim
    pending = [change]

    def raced(notes: pathlib.Path, **kwargs: Any) -> int | None:
        if pending:
            pending.pop()()
            git_repository.commit_all(peer, "別の場所の保存")
            git_repository.run_git(peer, "push", "--quiet")
        return push(notes, **kwargs)

    monkeypatch.setattr(sync, "_push_claim", raced)


def _shared(remote: pathlib.Path) -> dict[str, Any]:
    parsed = parse_frontmatter(git_repository.git_output(remote, "show", f"main:2026/12/{_TARGET}") + "\n")
    assert parsed is not None
    return dict(parsed[0])


def _assert_nothing_left(notes: pathlib.Path) -> None:
    assert git_repository.git_output(notes, "rev-list", "@{u}..HEAD") == ""
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_start_succeeds_once_when_another_place_saved_an_unrelated_wi(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: bool,
    targets: tuple[str, ...],
) -> None:
    remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=agent)
    _before_first_push(monkeypatch, peer, lambda: write_awi(peer, _OTHER))

    assert _start(notes, *targets) == 0

    captured = capsys.readouterr()
    assert f"1件をprocessingへ移した: {_TARGET}" in captured.out
    assert "失敗:" not in captured.err and "rejected" not in captured.err
    assert _shared(remote)["state"] == "processing" and waited == []
    assert entry_path(notes, _OTHER).is_file()
    _assert_nothing_left(notes)


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_start_never_takes_a_wi_that_another_place_started_first(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: bool,
    targets: tuple[str, ...],
) -> None:
    remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=agent)

    def start_elsewhere() -> None:
        path = entry_path(peer, _TARGET)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", _PEER_OWNER), encoding="utf-8")

    _before_first_push(monkeypatch, peer, start_elsewhere)

    code = _start(notes, *targets)

    captured = capsys.readouterr()
    if targets == _ALL:
        assert code == 0 and captured.out.count("確認後に変更されたため処理開始しない") == 1
    else:
        assert code == 1 and "別の着手" in captured.err and "elsewhere" in captured.err
    assert "移した" not in captured.out and waited == []
    assert _shared(remote)["owner"]["session"] == "other-session"
    _assert_nothing_left(notes)


def test_a_batch_taken_in_part_starts_nothing_until_the_rest_is_named(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=True)
    write_awi(notes, _OTHER)
    git_repository.commit_all(notes, "2件目")
    git_repository.run_git(notes, "push", "--quiet")
    git_repository.run_git(peer, "pull", "--quiet")

    def start_elsewhere() -> None:
        path = entry_path(peer, _TARGET)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", _PEER_OWNER), encoding="utf-8")

    _before_first_push(monkeypatch, peer, start_elsewhere)

    assert _start(notes, _TARGET, _OTHER) == 1
    assert _TARGET in capsys.readouterr().err
    assert "state: inbox" in entry_path(notes, _OTHER).read_text(encoding="utf-8")
    _assert_nothing_left(notes)

    assert _start(notes, _OTHER) == 0
    assert "state: processing" in entry_path(notes, _OTHER).read_text(encoding="utf-8")


@pytest.mark.parametrize(("refusals", "waits"), [(1, [2.0]), (99, [2.0, 4.0, 8.0])])
@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_remote_refusal_is_reported_only_after_the_last_attempt(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    capsys: pytest.CaptureFixture[str],
    refusals: int,
    waits: list[float],
    targets: tuple[str, ...],
) -> None:
    remote, notes, _peer = places
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'", times=refusals)

    code = _start(notes, *targets)

    err = capsys.readouterr().err
    assert waited == waits
    if refusals == 1:
        assert code == 0 and "失敗:" not in err and _shared(remote)["state"] == "processing"
    else:
        assert code == 1 and err.count("失敗:") == 1 and "今回の状態の変更を取り消した" in err and "同じ操作を再実行する" in err
        assert _shared(remote)["state"] == "inbox"
    _assert_nothing_left(notes)


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_edits_during_push_survive_claim_withdrawal(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    targets: tuple[str, ...],
    refused: bool,
) -> None:
    remote, notes, _peer = places
    write_awi(notes, _OTHER)
    git_repository.commit_all(notes, "2件目")
    git_repository.run_git(notes, "push", "--quiet")
    paths = [entry_path(notes, name) for name in (_TARGET, _OTHER)]
    for path in paths:
        path.write_bytes(path.read_bytes() + b"before\n")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\nset -e\n"
        "test ! -f first || exit 0\n"
        'read old new ref\necho "$new" > first\n'
        + f"sed -i 's/^before$/edited/;s/^  host:.*/  host: changed/' {shlex.quote(paths[1].as_posix())}\n"
        + "".join(f'echo "during-{path.name}" >> {shlex.quote(path.as_posix())}\n' for path in paths)
        + ("exit 1\n" if refused else ""),
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)

    assert _start(notes, *targets) == 0

    assert waited == ([2.0] if refused else [])
    for path in paths:
        parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        data, body = parsed
        previous = "before" if path.name == _TARGET else "edited"
        assert body == f"\n本文\n{previous}\nduring-{path.name}\n"
        started = not refused if targets == _ALL else path.name == _TARGET
        assert data["state"] == ("processing" if started else "inbox")
        assert ("owner" in data) == started
    git_repository.run_git(notes, "push", "--quiet")
    first = (remote / "first").read_text(encoding="utf-8").strip()
    assert (first in git_repository.git_output(remote, "rev-list", "main").splitlines()) is not refused


def test_bulk_start_stops_when_draining_begins_before_the_next_attempt(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, notes, _peer = places
    draining: list[float] = []
    monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(time=time.time, sleep=draining.append))
    monkeypatch.setattr(drain, "refusing", lambda: draining or None)
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'")

    assert _start(notes, *_ALL) == 1

    assert "終了待ち" in capsys.readouterr().err
    assert _shared(remote)["state"] == "inbox"
    _assert_nothing_left(notes)


def test_claim_is_withdrawn_even_if_the_delivery_check_uses_up_its_time(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes, _peer = places
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'")
    base = git_repository.git_output(notes, "rev-parse", "HEAD")
    (notes / "claim.md").write_text("claim\n", encoding="utf-8")
    run_git = sync.run_git
    reserved: list[float] = []

    def stalled(args: list[str], cwd: pathlib.Path, **kwargs: Any) -> None:
        if args == ["fetch"]:
            remaining = git_command.remaining_timeout()
            assert remaining is not None
            reserved.append(remaining)
            raise subprocess.TimeoutExpired("git fetch", remaining)
        run_git(args, cwd, **kwargs)

    monkeypatch.setattr(sync, "run_git", stalled)
    with sync.repo_lock(notes), git_command.timeout_scope(60), pytest.raises(git_sync.ClaimRefusedError):
        sync.commit_and_push(notes, "claim", ["claim.md"], exclusive_claim=True)

    assert reserved[0] <= 60 - git_sync._ROLLBACK_RESERVE_SECONDS
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize(
    ("when", "targets"),
    [
        (when, targets)
        for when in ("before", "while-sending", "never")
        for targets in ((_TARGET,), (_TARGET, "--if-inbox"), (*_ALL, "--state=inbox"))
        if when != "before" or targets != (_TARGET,)
    ],
)
def test_reject_if_inbox_leaves_a_wi_that_another_place_started(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: bool,
    when: str,
    targets: tuple[str, ...],
) -> None:
    remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=agent)

    def start_elsewhere() -> None:
        path = entry_path(peer, _TARGET)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", _PEER_OWNER), encoding="utf-8")

    if when == "before":
        start_elsewhere()
        git_repository.commit_all(peer, "着手")
        git_repository.run_git(peer, "push", "--quiet")
    elif when == "while-sending":
        _before_first_push(monkeypatch, peer, start_elsewhere)

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "reject", *targets, "--target-repo=github.com/example/repo"], home=notes.parent)

    assert (result.value.code == 0) is (when == "never" or "--all" in targets)
    assert _shared(remote)["state"] == ("rejected" if when == "never" else "processing")
    if agent and when == "while-sending" and targets == (_TARGET,):
        assert "other@elsewhere" in capsys.readouterr().err
    assert not list(notes.rglob("conflict-*.md"))
    _assert_nothing_left(notes)


@pytest.mark.parametrize("inside", [False, True])
def test_set_dependencies_outside_a_worktree_needs_no_target_repo(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    inside: bool,
) -> None:
    _remote, notes, _peer = places
    write_awi(notes, _OTHER)
    git_repository.commit_all(notes, "2件目")
    cwd = tmp_path / "cwd"
    if inside:
        git_repository.init_repository(cwd, origin="https://github.com/example/another.git")
    else:
        cwd.mkdir()
    monkeypatch.chdir(cwd)

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "set-dependencies", _TARGET, "--add", _OTHER], home=notes.parent)

    assert (result.value.code == 0) is not inside
    assert (_OTHER in entry_path(notes, _TARGET).read_text(encoding="utf-8")) is not inside


@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_edits_after_transition_before_commit_survive_refusal(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    monkeypatch: pytest.MonkeyPatch,
    targets: tuple[str, ...],
) -> None:
    remote, notes, _peer = places
    if targets == _ALL:
        write_awi(notes, _OTHER)
        git_repository.commit_all(notes, "2件目")
        git_repository.run_git(notes, "push", "--quiet")
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'")
    paths = [entry_path(notes, name) for name in ((_TARGET, _OTHER) if targets == _ALL else targets)]
    write = frontmatter.write_entry_text
    edited = False

    def edit_after_write(path: pathlib.Path, content: str) -> None:
        nonlocal edited
        write(path, content)
        if not edited:
            edited = True
            for target in paths:
                target.write_bytes(target.read_bytes() + b"before-commit\n")

    monkeypatch.setattr(frontmatter, "write_entry_text", edit_after_write)
    assert _start(notes, *targets) == 0
    assert waited == [2.0]
    for target in paths:
        assert target.read_bytes().endswith(b"before-commit\n")
    assert _shared(remote)["state"] == ("inbox" if targets == _ALL else "processing")


def test_refused_reject_if_inbox_keeps_conflicting_note_without_publishing_rejection(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path], waited: list[float]
) -> None:
    remote, notes, _peer = places
    target = entry_path(notes, _TARGET)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\nset -e\ntest ! -f first || exit 0\ntouch first\n"
        f"sed -i 's/original-note/edited-note/' {shlex.quote(target.as_posix())}\nexit 1\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)

    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "reject", _TARGET, "--if-inbox", "--note=original-note", "--target-repo=github.com/example/repo"],
            home=notes.parent,
        )
    assert result.value.code != 0
    assert waited == []
    with pytest.raises(SystemExit) as committed:
        atk.main(["wi", "commit"], home=notes.parent)
    assert committed.value.code == 0
    assert _shared(remote)["state"] == "inbox"
    assert "採否: rejected" not in target.read_text(encoding="utf-8")
    (copy,) = (notes / "attachments" / target.stem).glob("conflict-*.md")
    assert "edited-note" in copy.read_text(encoding="utf-8")
    assert "edited-note" in git_repository.git_output(remote, "show", f"main:{copy.relative_to(notes).as_posix()}")


@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
@pytest.mark.parametrize("stage", [False, True])
@pytest.mark.parametrize("rewrite", [False, True])
def test_refused_claim_separates_staged_and_worktree_edits(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    waited: list[float],
    targets: tuple[str, ...],
    stage: bool,
    rewrite: bool,
) -> None:
    remote, notes, _peer = places
    target = entry_path(notes, _TARGET)
    relative = target.relative_to(notes).as_posix()
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        '#!/bin/sh\nset -e\ntest ! -f first || exit 0\nread old new ref\necho "$new" > first\n'
        f"unset $(git rev-parse --local-env-vars)\ncd {shlex.quote(notes.as_posix())}\necho draft >> {relative}\n"
        + (f"git add -- {relative}\n" if stage else "")
        + (f"sed -i 's/draft/final/' {relative}\n" if rewrite else "")
        + "exit 1\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    code = _start(notes, *targets)
    local = target.read_text(encoding="utf-8")
    assert local.endswith("final\n" if rewrite else "draft\n")
    if stage:
        index = git_repository.git_output(notes, "show", f":{relative}")
        assert index.endswith("draft")
        assert "state: inbox" in index and "owner:" not in index
        assert code != 0 and waited == []
    else:
        assert code == 0 and waited == [2.0]
    with pytest.raises(SystemExit) as committed:
        atk.main(["wi", "commit"], home=notes.parent)
    assert committed.value.code == 0
    assert _shared(remote)["state"] == ("processing" if not stage and targets == (_TARGET,) else "inbox")
    first = (remote / "first").read_text(encoding="utf-8").strip()
    assert first not in git_repository.git_output(remote, "rev-list", "main").splitlines()


@pytest.mark.parametrize("targets", [(_TARGET,), _ALL])
def test_refused_claim_keeps_unparsable_edit_for_recovery(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    waited: list[float],
    targets: tuple[str, ...],
) -> None:
    remote, notes, _peer = places
    target = entry_path(notes, _TARGET)
    monkeypatch.setattr(git_sync, "is_human_terminal", lambda: True)
    if targets == _ALL:
        write_awi(notes, _OTHER)
        git_repository.commit_all(notes, "2件目")
        git_repository.run_git(notes, "push", "--quiet")
    hook = remote / "hooks" / "pre-receive"
    names = [_TARGET, _OTHER] if targets == _ALL else [_TARGET]
    paths = shlex.join(entry_path(notes, name).as_posix() for name in names)
    hook.write_text(
        "#!/bin/sh\nset -e\ntest ! -f first || exit 0\ntouch first\n"
        f"for file in {paths}; do\n"
        'sed -i \'2i foo: [\' "$file"\necho draft >> "$file"\ndone\nexit 1\n',
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    code = _start(notes, *targets)
    err = capsys.readouterr().err
    assert all(name in err for name in names)
    assert err.count("atk wi detach") == 1 and "-deleted.md" not in err
    if targets == _ALL:
        assert err.count("一括操作の候補を取得") == err.count("一括操作の対象を再確認") == 1
    with pytest.raises(SystemExit) as shown:
        atk.main(["wi", "show", _TARGET], home=notes.parent)
    assert shown.value.code == 0
    warning = capsys.readouterr().err
    assert warning.count(f"atk wi detach {_TARGET} ") == 1
    assert "conflict-" in warning and "別の場所" not in warning and "-deleted.md" not in warning
    with pytest.raises(SystemExit) as committed:
        atk.main(["wi", "commit"], home=notes.parent)
    assert committed.value.code == 0
    assert _shared(remote)["state"] == "inbox"
    assert "owner" not in _shared(remote)
    (copy,) = (notes / "attachments" / target.stem).glob("conflict-*.md")
    recovered = copy.read_text(encoding="utf-8")
    assert "foo: [" in recovered and recovered.endswith("draft\n")
    assert code != 0 and waited == []


def test_start_changes_nothing_when_the_index_cannot_be_read(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, notes, _peer = places
    with monkeypatch.context() as patch:
        git_repository.time_out(patch, "ls-files", "-s")
        assert _start(notes, _TARGET) == 1

    assert "再実行" in capsys.readouterr().err
    assert _shared(remote)["state"] == "inbox"
    _assert_nothing_left(notes)


@pytest.mark.parametrize("action", ["adopt", "reject", "rm"])
def test_agent_transition_checks_peer_owner_before_changing_stale_inbox(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=True)
    path = entry_path(peer, _TARGET)
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", _PEER_OWNER), encoding="utf-8")
    git_repository.commit_all(peer, "着手")
    git_repository.run_git(peer, "push", "--quiet")

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", action, _TARGET, "--target-repo=github.com/example/repo"], home=notes.parent)

    assert result.value.code == 1
    assert "所有" in capsys.readouterr().err
    assert entry_path(notes, _TARGET).read_bytes() == path.read_bytes()
    assert _shared(remote)["owner"]["session"] == "other-session"
    _assert_nothing_left(notes)


def test_reject_retry_names_only_the_changed_wi(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, notes, peer = places
    _set_agent_environment(monkeypatch, agent=False)
    write_awi(peer, _OTHER)
    git_repository.commit_all(peer, "2件目")
    git_repository.run_git(peer, "push", "--quiet")

    def start_elsewhere() -> None:
        path = entry_path(peer, _OTHER)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", _PEER_OWNER), encoding="utf-8")

    _before_first_push(monkeypatch, peer, start_elsewhere)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "reject", _TARGET, _OTHER, "--target-repo=github.com/example/repo"], home=notes.parent)

    assert result.value.code == 1
    error = capsys.readouterr().err
    assert _OTHER in error and _TARGET not in error


def test_reject_mixed_states_retries_when_another_place_only_changed_an_unrelated_file(
    places: tuple[pathlib.Path, pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes, peer = places
    _set_agent_environment(monkeypatch, agent=False)
    write_awi(peer, _OTHER, state="processing")
    git_repository.commit_all(peer, "2件目")
    git_repository.run_git(peer, "push", "--quiet")
    _before_first_push(monkeypatch, peer, lambda: (peer / "other.md").touch())

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "reject", _TARGET, _OTHER, "--target-repo=github.com/example/repo"], home=notes.parent)

    assert result.value.code == 0
    assert _shared(remote)["state"] == "rejected"
    assert "state: rejected" in git_repository.git_output(remote, "show", f"main:2026/12/{_OTHER}")
    _assert_nothing_left(notes)
