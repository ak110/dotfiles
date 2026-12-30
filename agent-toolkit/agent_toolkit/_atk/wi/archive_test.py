import argparse
import datetime
import os
from pathlib import Path

import pytest

from agent_toolkit._atk.loop import snapshot
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import (
    add_drafts,
    alerts,
    entries,
    filenames,
    frontmatter,
    listing,
    public_post_alerts,
    readiness,
    wait,
)
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._atk.wi.entry_index import EntryIndex
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import Record, encode, ledger_path
from agent_toolkit._testing import git_repository

_REPO = "github.com/example/repo"
_ID = "20260401-000000-001.md"
_DATE = "2026-04-02T00:00:00+00:00"


def _store(notes: Path, name: str, metadata: dict[str, object], body: str) -> Path:
    path = notes / "2026" / "04" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.serialize_frontmatter(metadata, body), encoding="utf-8")
    return path


def _archive(notes: Path, path: Path, metadata: dict[str, object]) -> Path:
    relative = path.relative_to(notes).as_posix()
    commit = git_repository.commit_all(notes, "保存")
    blob = git_repository.git_output(notes, "rev-parse", f"HEAD:{relative}")
    item = Record(relative, commit, blob, metadata, True, _DATE, "処理日時")
    ledger = ledger_path(notes, "202604")
    ledger.parent.mkdir()
    ledger.write_bytes(encode({path.name: item}))
    path.unlink()
    git_repository.commit_all(notes, "退避")
    return ledger


@pytest.mark.parametrize("legacy", [True, False])
def test_readiness_from_index_and_files(tmp_path: Path, legacy: bool) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "uwi" if legacy else "awi", "state": "rejected"}
    closed = _store(notes, _ID, metadata, "# 確認\n\n## 回答\n\n回答済み\n")
    pending: dict[str, object] = {"target_repo": _REPO, "type": "awi", "state": "inbox"}
    if legacy:
        pending["queue_schedule"] = {"dependency": {"kind": "external-user", "condition": "回答", "uwi_filename": _ID}}
    else:
        pending["depends_on"] = [_ID]
    active = _store(notes, "20260403-000000-001.md", pending, "# 依頼\n")

    def consumers() -> tuple[object, ...]:
        rows, warnings = EntryIndex(notes).scan(WI_STATES)
        assert not warnings
        operations = wi_operations.Operations(notes)
        [entry], warnings = operations.entries_with_warnings({"status": "active"})
        assert not warnings
        queue = snapshot.scan_queue(notes, 1797705997, rows)
        assert queue is not None
        return entry["ready"], entry["blocked_reason"], queue["unassigned"], queue["neglect_candidates"]

    observed = consumers()
    assert observed[:2] == (True, None)
    before = readiness.calculate_readiness(notes, None)
    assert before.ready == (active.name,)
    ledger = _archive(notes, closed, metadata)
    assert consumers() == observed
    indexed, warnings = EntryIndex(notes).scan(WI_STATES)
    assert not warnings
    assert readiness.calculate_readiness(notes, None, snapshot=readiness.snapshot_from_index(indexed)) == before
    assert readiness.calculate_readiness(notes, None) == before
    ledger.write_text("{", encoding="utf-8")
    with pytest.raises(ActionableError, match="履歴へ移したWIの台帳"):
        readiness.calculate_readiness(notes, None)
    ledger.unlink()
    assert consumers()[0] is False
    assert readiness.calculate_readiness(notes, None).missing_dependencies == (active.name,)


def test_history_lookup_and_range(tmp_path: Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "awi", "state": "adopted", "adopted_at": _DATE}
    path = _store(notes, _ID, metadata, "# 昔の記録\n")
    expected = entries.read_named_entries(notes, [(_ID, _ID)], target_repo=None)
    ledger = _archive(notes, path, metadata)
    assert entries.read_named_entries(notes, [(_ID, _ID)], target_repo=None) == expected
    cutoff = datetime.datetime.fromisoformat(_DATE)
    assert list(entries.iter_entries(notes, WI_STATES, None, archive_states=WI_STATES, since=cutoff)) == expected[0]
    assert not list(entries.iter_entries(notes, WI_STATES, None, archive_states=WI_STATES, until=cutoff))
    commit, blob = (git_repository.git_output(notes, "rev-parse", name) for name in ("HEAD^", f"HEAD^:2026/04/{_ID}"))
    ledger.write_bytes(ledger.read_bytes().replace(commit.encode(), b"0" * 40))
    assert entries.read_named_entries(notes, [(_ID, _ID)], target_repo=None) == expected
    ledger.write_bytes(ledger.read_bytes().replace(blob.encode(), b"0" * 40))
    with pytest.raises(ActionableError, match="履歴へ移したWIを読み取れません"):
        entries.read_named_entries(notes, [(_ID, _ID)], target_repo=None)


@pytest.mark.parametrize("fingerprinted", [True, False])
def test_draft_retry_without_body(tmp_path: Path, fingerprinted: bool, capsys: pytest.CaptureFixture[str]) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")

    def prepare(proposal: str, body: str) -> tuple[list[add_drafts.Insertion], dict[str, str]]:
        return add_drafts.prepare(
            notes,
            [({"key": "a", "proposal_id": proposal}, body)],
            entry_type="awi",
            timestamp=_ID[:15],
            depends_on=(),
        )

    [draft], _ = prepare("a", "内容")
    metadata = dict(draft.message[0], target_repo=_REPO, state="adopted", type="awi", draft_retry_fingerprint="same")
    if not fingerprinted:
        del metadata["proposal_fingerprint"]
    path = _store(notes, _ID, metadata, "内容")
    for archived in (False, True):
        if archived:
            _archive(notes, path, metadata)
        assert prepare("a", "内容") == ([], {"a": _ID})
        assert ("原稿の指紋が無い" in capsys.readouterr().err) is not fingerprinted
        if fingerprinted:
            with pytest.raises(WebInputError, match="異なる"):
                prepare("a", "変更")
        assert prepare("b", "内容")[1] == {"a": "20260401-000000-002.md"}
        assert add_drafts.registered_retries(notes) == {"same": _ID}
        assert add_drafts.registered_filename(notes, "a") == _ID
        assert filenames.existing_entry_filenames(notes) == {_ID}


@pytest.mark.parametrize("state", ["adopted", "rejected"])
@pytest.mark.parametrize("kind", ["awi", "uwi"])
def test_submission_history(tmp_path: Path, state: str, kind: str) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {
        "target_repo": _REPO,
        "type": kind,
        "state": state,
        "alert_keys": "ongoing,other",
        "github_source": "issue:10",
    }
    path = _store(notes, _ID, metadata, "# 通知\n")
    for archived in (False, True):
        if archived:
            ledger = _archive(notes, path, metadata)
            ledger.write_bytes(
                ledger.read_bytes().replace(git_repository.git_output(notes, "rev-parse", "HEAD^").encode(), b"0" * 40)
            )
        assert alerts.existing_alert_keys(notes, _REPO) == ({"ongoing", "other"} if kind == "awi" else set())
        assert alerts.existing_github_sources(notes, _REPO) == {"issue:10"}
        assert alerts.existing_github_sources(notes, _REPO, entry_type="awi") == ({"issue:10"} if kind == "awi" else set())
        assert not alerts.existing_github_sources(notes, _REPO + "2")
        assert not alerts.existing_alert_keys(notes, _REPO + "2")


def test_public_post_is_reported_once_after_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    posts = public_post_alerts
    saved: list[str] = []

    def save(_root: Path, *, messages: list[str], **_kwargs: object) -> None:
        saved.extend(messages)

    monkeypatch.setattr(posts, "_REPOS", ("repo",))
    monkeypatch.setattr(posts, "_posts", lambda _repo: iter([("releases/1", {"body": "Qz"})]))
    monkeypatch.setattr(posts.github_submission, "_github_api", lambda _endpoint: {"private": False})
    monkeypatch.setattr(posts.config_settings, "load_private_terms", lambda: ("qz",))
    monkeypatch.setattr(
        posts.config_settings, "repository_settings", lambda **_kwargs: {posts.model_price_alerts.DOTFILES_REPO: {}}
    )
    monkeypatch.setattr(posts.add, "add_entries", save)
    now = datetime.datetime.fromisoformat(_DATE)
    history = tmp_path / "state" / "public-posts" / "repo.json"
    monkeypatch.setattr(posts.state_paths, "state_dir", lambda: tmp_path / "state")
    assert posts.check(notes, now)
    (report,) = saved

    metadata: dict[str, object] = {"target_repo": "github.com/ak110/repo", "type": "uwi", "state": "adopted"}
    path = _store(notes, _ID, metadata, report)
    for archived in (False, True):
        if archived:
            _archive(notes, path, metadata)
        history.unlink()
        assert posts.check(notes, now)
        assert saved == [report]


def test_archived_report_is_refused_as_wait_target(tmp_path: Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "uwi", "state": "adopted", "question_type": "report"}
    path = _store(notes, _ID, metadata, "# 報告: 完了\n")
    before = wait._reports(notes, {_ID})
    _archive(notes, path, metadata)
    assert wait._reports(notes, {_ID}) == before == [_ID]


def test_screen_lists_wi_archived_after_the_last_scan(tmp_path: Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "awi", "state": "adopted"}
    path = _store(notes, _ID, metadata, "# 完了\n")
    os.utime(path, (0, 0))
    operations = wi_operations.Operations(notes)
    changed = operations.track_index_changes()
    operations.warm_index()
    _archive(notes, path, metadata)
    for _ in range(2):
        rows, warnings = operations.entries_with_warnings({"status": "adopted"})
        assert [row["filename"] for row in rows] == [_ID] and not warnings
        assert operations.target_repos("adopted") == [_REPO]
        changed(())


@pytest.mark.parametrize("state", ["adopted", "rejected"])
def test_staleness_history(tmp_path: Path, state: str, capsys: pytest.CaptureFixture[str]) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "awi", "state": state}
    path = _store(notes, _ID, metadata, "# 通知\n")
    active = _store(notes, "20260403-000000-001.md", dict(metadata, state="inbox"), "# 依頼\n")
    args = argparse.Namespace(target_repo=[_REPO], status=["all"])
    names = [_ID, active.name]
    listing._print_named_staleness(args, notes, names)
    expected = capsys.readouterr().out
    assert all(name in expected for name in names)
    ledger = _archive(notes, path, metadata)
    listing._print_named_staleness(args, notes, names)
    assert capsys.readouterr().out == expected
    with pytest.raises(ActionableError, match="見つからない"):
        listing._print_named_staleness(args, notes, ["20260404-000000-001.md"])
    with pytest.raises(ActionableError, match="対象リポジトリ"):
        listing._print_named_staleness(argparse.Namespace(target_repo=[_REPO + "2"], status=["all"]), notes, names)
    blob = git_repository.git_output(notes, "rev-parse", f"HEAD^:2026/04/{_ID}")
    ledger.write_bytes(ledger.read_bytes().replace(blob.encode(), b"0" * 40))
    listing._print_named_staleness(args, notes, [active.name])
    with pytest.raises(ActionableError, match="履歴へ移したWIを読み取れません"):
        listing._print_named_staleness(args, notes, names)
