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
    """スーパーバイザーの会話IDで着手し、まだ延長していない処理中の項目を1件持つprivate-notes。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    held = lease.Lease("a" * 32, lease.host_name(), _SUPERVISOR, False, False, _NOW, _NOW + lease.TTL)
    path = notes / "2026" / "12" / _NAME
    path.parent.mkdir(parents=True)
    data = {"state": "processing", "type": "awi", "target_repo": "github.com/example/foo", lease.KEY: held.to_frontmatter()}
    path.write_text(serialize_frontmatter(data, "\n# 要求\n\n本文\n"), encoding="utf-8")
    git_repository.commit_all(notes, "chore: start processing 1 entry")
    git_repository.run_git(notes, "push", "--quiet", "-u", "origin", "main")
    return notes, held


def _state(notes: pathlib.Path) -> tuple[str, lease.Lease | None]:
    parsed = parse_frontmatter((notes / "2026" / "12" / _NAME).read_text(encoding="utf-8"))
    assert parsed is not None
    return str(parsed[0]["state"]), lease.Lease.parse(parsed[0].get(lease.KEY))


def test_supervisor_check_renews_its_leases_past_the_original_expiry(tmp_path: pathlib.Path) -> None:
    """スーパーバイザーが点検を続ける間は、着手から6時間を過ぎても処理中のまま残る。  pyfltr: allow-comment"""
    notes, held = _notes(tmp_path)
    now = _NOW
    while now <= _NOW + lease.TTL + lease.RENEW_AFTER:
        now += lease.RENEW_AFTER + datetime.timedelta(seconds=leases.INTERVAL_SECONDS)
        assert leases.renew(_SUPERVISOR, now, notes) is not None
    state, current = _state(notes)
    assert state == "processing" and current is not None
    assert current.expires > now and current == dataclasses.replace(held, expires=current.expires)
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(notes, "rev-parse", "@{u}")


def test_renewal_reports_the_item_and_new_expiry(tmp_path: pathlib.Path) -> None:
    notes, _ = _notes(tmp_path)
    later = _NOW + 2 * lease.RENEW_AFTER
    result = leases.renew(_SUPERVISOR, later, notes)
    assert result is not None and result.renewed == (_NAME,)
    current = _state(notes)[1]
    assert current is not None and current.expires == later + lease.TTL


def test_without_the_supervisor_the_lease_expires_and_returns_to_inbox(tmp_path: pathlib.Path) -> None:
    """スーパーバイザーが止まって点検しない間は延長されず、期限の後の他の会話の点検でinboxへ戻る。  pyfltr: allow-comment"""
    notes, held = _notes(tmp_path)
    orchestrator = dataclasses.replace(lease.observer({}), sessions=frozenset({"orchestrator"}))
    assert lease.reconcile(notes, now=held.expires - datetime.timedelta(minutes=1), observer=orchestrator) == lease.Result()
    assert _state(notes) == ("processing", held)
    released = lease.reconcile(notes, now=held.expires, observer=orchestrator)
    assert released is not None and [name for name, _ in released.released] == [_NAME]
    assert _state(notes)[0] == "inbox"


def test_missing_private_notes_is_skipped(tmp_path: pathlib.Path) -> None:
    assert leases.renew(_SUPERVISOR, _NOW, tmp_path / "absent") is None
