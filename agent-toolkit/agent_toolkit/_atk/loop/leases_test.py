import dataclasses
import datetime
import pathlib

from agent_toolkit._atk.loop import leases
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._testing import git_repository

_NOW = datetime.datetime(2026, 12, 6, 12, 0, tzinfo=datetime.UTC)
_NAME = "20261206-010000-001.md"
_SUPERVISOR = "supervisor-session"


def _notes(tmp_path: pathlib.Path) -> tuple[pathlib.Path, lease.Lease]:
    """スーパーバイザーの会話IDで旧版が着手した、期限付きの処理中の項目を1件持つprivate-notes。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    held = lease.Lease("a" * 32, lease.host_name(), _SUPERVISOR, False, True, _NOW, _NOW + lease.LEGACY_TTL)
    path = notes / "2026" / "12" / _NAME
    path.parent.mkdir(parents=True)
    data = {
        "state": "processing",
        "type": "awi",
        "target_repo": "github.com/example/foo",
        lease.LEGACY_KEY: held.to_frontmatter(),
    }
    path.write_text(serialize_frontmatter(data, "\n# 要求\n\n本文\n"), encoding="utf-8")
    git_repository.commit_all(notes, "chore: start processing 1 entry")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    return notes, held


def _state(notes: pathlib.Path) -> tuple[str, lease.Holder | None]:
    parsed = parse_frontmatter((notes / "2026" / "12" / _NAME).read_text(encoding="utf-8"))
    assert parsed is not None
    return str(parsed[0]["state"]), lease.holder_of(parsed[0])


def test_supervisor_check_moves_its_legacy_lease_to_an_owner_that_outlives_the_old_expiry(tmp_path: pathlib.Path) -> None:
    """スーパーバイザーの照合は自分の会話IDの旧版の所有を期限の無い所有へ移し、旧版の期限を過ぎても処理中のまま残る。

    pyfltr: allow-comment
    """
    notes, held = _notes(tmp_path)
    result = leases.reconcile(_SUPERVISOR, _NOW + datetime.timedelta(minutes=15), notes)
    assert result is not None and result.updated == (_NAME,) and result.released == ()
    state, current = _state(notes)
    assert state == "processing" and isinstance(current, lease.Owner)
    assert (current.id, current.session, current.acquired) == (held.id, _SUPERVISOR, held.acquired)
    assert git_repository.git_output(notes, "log", "-1", "--format=%s") == "chore: update 1 processing owner(s)"
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(notes, "rev-parse", "@{u}")

    later = _NOW + 2 * lease.LEGACY_TTL
    assert leases.reconcile(_SUPERVISOR, later, notes) == lease.Result()
    orchestrator = dataclasses.replace(lease.observer({}), sessions=frozenset({"orchestrator"}))
    assert lease.reconcile(notes, now=later, observer=orchestrator) == lease.Result()
    assert _state(notes) == ("processing", current)


def test_supervisor_check_moves_its_legacy_lease_to_a_process_loop_owner(tmp_path: pathlib.Path) -> None:
    """スーパーバイザーの会話IDの旧版の所有は、スーパーバイザーの交代で戻せるようprocess_loopの所有になる。

    pyfltr: allow-comment
    """
    notes, _ = _notes(tmp_path)
    assert leases.reconcile(_SUPERVISOR, _NOW, notes) is not None
    current = _state(notes)[1]
    assert isinstance(current, lease.Owner) and current.kind is lease.Kind.PROCESS_LOOP


def test_without_the_supervisor_the_legacy_lease_expires_and_returns_to_inbox(tmp_path: pathlib.Path) -> None:
    """スーパーバイザーが止まって照合しない間は所有が移らず、旧版の期限の後の他の会話の照合でinboxへ戻る。

    pyfltr: allow-comment
    """
    notes, held = _notes(tmp_path)
    orchestrator = dataclasses.replace(lease.observer({}), sessions=frozenset({"orchestrator"}))
    assert lease.reconcile(notes, now=held.expires - datetime.timedelta(minutes=1), observer=orchestrator) == lease.Result()
    assert _state(notes) == ("processing", held)
    released = lease.reconcile(notes, now=held.expires, observer=orchestrator)
    assert released is not None and [name for name, _ in released.released] == [_NAME]
    assert _state(notes)[0] == "inbox"
    assert git_repository.git_output(notes, "log", "-1", "--format=%s") == "chore: release 1 processing owner(s)"


def test_missing_private_notes_is_skipped(tmp_path: pathlib.Path) -> None:
    assert leases.reconcile(_SUPERVISOR, _NOW, tmp_path / "absent") is None
