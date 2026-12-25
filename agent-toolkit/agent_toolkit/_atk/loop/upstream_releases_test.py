from __future__ import annotations

import datetime
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk.loop import snapshot, upstream_releases
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import frontmatter, waits
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi

_NOW = datetime.datetime(2026, 12, 20, 3, tzinfo=datetime.UTC)
_NAME = "20261201-000000-001.md"
_BODY = "# 題\n\n## 再確認の手順\n\n確かめる。"


def _ago(**amount: float) -> str:
    return (_NOW - datetime.timedelta(**amount)).isoformat()


def _pypi(**releases: Any) -> dict[str, Any]:
    return {
        "releases": {
            version.removeprefix("v").replace("_", "."): [{"upload_time_iso_8601": at, "yanked": yanked}]
            for version, (at, yanked) in releases.items()
        }
    }


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(publication_scope, "responsible", lambda repo: repo != "example.com/elsewhere")
    notes = tmp_path / "notes"
    notes.mkdir()
    git(notes, "init", "-b", "main")
    git(notes, "config", "user.name", "Test")
    git(notes, "config", "user.email", "test@example.com")
    return notes


def _save(
    notes: pathlib.Path,
    *releases: str,
    name: str = _NAME,
    repo: str = "example.com/a",
    state: str = "inbox",
    set_at: datetime.datetime = _NOW,
    tail: str = "",
) -> pathlib.Path:
    data: dict[str, Any] = {"target_repo": repo, "type": "awi", "state": state, "cooldown_count": "2"}
    waits.set_release_wait(data, waits.normalize_releases(releases), _BODY, name, set_at)
    path = notes / "2026/12" / name
    write_wi(path, frontmatter="", body="")
    path.write_text(frontmatter.serialize_frontmatter(data, f"\n{_BODY}\n{tail}"), encoding="utf-8")
    git(notes, "add", ".")
    git(notes, "commit", "-m", "save")
    return path


def _check(notes: pathlib.Path, versions: dict[str, str | None]) -> tuple[list[str], list[str]]:
    def read(package: str, _now: datetime.datetime) -> upstream_releases.Release | None:
        version = versions[package]
        if version is None:
            raise upstream_releases.ReadError(f"{package}を読めない")
        return upstream_releases.Release(version, _NOW - datetime.timedelta(days=2))

    entries = snapshot.scan_entries(notes)
    assert entries is not None
    return upstream_releases.check(notes, notes.parent, entries, _NOW, read_release=read)


def _data(path: pathlib.Path) -> tuple[dict[str, Any], str]:
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed


def test_newest_takes_only_stable_versions_published_a_day_ago() -> None:
    payload = _pypi(
        v0_9=(_ago(days=9), False),
        v0_10=(_ago(days=1), False),
        v0_11=(_ago(hours=23), False),
        v0_12=(_ago(days=2), True),
        v1_0rc1=(_ago(days=2), False),
    )
    found = upstream_releases.newest("pypi:sample", payload, _NOW)
    assert found is not None and found.version == "0.10"

    npm = {
        "time": {"1.0.0": _ago(days=3), "1.1.0": _ago(days=2), "2.0.0-alpha.1": _ago(days=2), "1.2.0": _ago(hours=1)},
        "versions": {"1.0.0": {}, "1.1.0": {"deprecated": "誤り"}, "2.0.0-alpha.1": {}, "1.2.0": {}},
    }
    found = upstream_releases.newest("npm:@scope/sample", npm, _NOW)
    assert found is not None and found.version == "1.0.0"
    with pytest.raises(upstream_releases.ReadError):
        upstream_releases.newest("npm:sample", {"error": "not found"}, _NOW)


def test_unchanged_versions_keep_the_wait_without_writing(notes: pathlib.Path) -> None:
    path = _save(notes, "pypi:sample@0.4.1")
    before = path.read_bytes()
    assert _check(notes, {"pypi:sample": "0.4.1"}) == ([], [])
    assert path.read_bytes() == before


def test_the_deadline_moves_before_it_runs_out(notes: pathlib.Path) -> None:
    path = _save(notes, "pypi:sample@0.4.1", set_at=_NOW - datetime.timedelta(days=16))
    assert _check(notes, {"pypi:sample": "0.4"}) == ([], [])
    data, _ = _data(path)
    assert waits.release_wait(data) == ("pypi:sample@0.4.1",)
    assert data["cooldown_until"] == (_NOW + datetime.timedelta(days=30)).isoformat()


def test_a_wait_past_its_deadline_stays_open(notes: pathlib.Path) -> None:
    path = _save(notes, "pypi:sample@0.4.1", set_at=_NOW - datetime.timedelta(days=30))
    before = path.read_bytes()
    assert _check(notes, {"pypi:sample": "0.4.1"}) == ([], [])
    assert path.read_bytes() == before


def test_a_new_version_opens_the_wi_and_leaves_the_next_wait(notes: pathlib.Path) -> None:
    path = _save(
        notes, "pypi:sample@0.4.1", "npm:other@1.0.0", tail="\n## 処理結果\n\n前の回\n\n## ユーザーコメント\n\n急がない\n"
    )
    assert _check(notes, {"pypi:sample": "0.10.0", "npm:other": "1.0.0"}) == ([_NAME], [])
    data, body = _data(path)
    assert not {"cooldown_until", "cooldown_reason", "upstream_releases"} & data.keys() and data["cooldown_count"] == "2"
    assert "pypi:sample: 0.4.1 → 0.10.0" in body and "npm:other: 1.0.0のまま" in body
    assert "--wait-release 'pypi:sample@0.10.0' --wait-release 'npm:other@1.0.0'" in body
    assert body.index("## 追記: ") < body.index("## 処理結果") < body.index("## ユーザーコメント")
    assert _check(notes, {}) == ([], [])


def test_a_change_is_not_hidden_by_an_unreadable_package(notes: pathlib.Path) -> None:
    path = _save(notes, "pypi:sample@0.4.1", "npm:other@1.0.0")
    assert _check(notes, {"pypi:sample": "0.5.0", "npm:other": None}) == ([_NAME], [])
    assert "npm:other: 1.0.0（今回は読めなかった）" in _data(path)[1]


def test_only_a_repeated_read_failure_is_reported(notes: pathlib.Path) -> None:
    _save(notes, "pypi:sample@0.4.1")
    assert _check(notes, {"pypi:sample": None}) == ([], [])
    assert _check(notes, {"pypi:sample": None}) == ([], ["pypi:sampleを読めない（2回続けて）"])
    assert _check(notes, {"pypi:sample": "0.4.1"}) == ([], [])
    assert _check(notes, {"pypi:sample": None}) == ([], [])


@pytest.mark.parametrize(("state", "repo"), [("processing", "example.com/a"), ("inbox", "example.com/elsewhere")])
def test_work_in_progress_and_another_place_are_left_alone(notes: pathlib.Path, state: str, repo: str) -> None:
    path = _save(notes, "pypi:sample@0.4.1", state=state, repo=repo)
    before = path.read_bytes()
    assert _check(notes, {"pypi:sample": "0.5.0"}) == ([], [])
    assert path.read_bytes() == before


def test_a_wait_changed_while_reading_versions_is_kept(notes: pathlib.Path) -> None:
    path = _save(notes, "pypi:sample@0.4.1")
    entries = snapshot.scan_entries(notes)
    assert entries is not None

    def read(_package: str, _now: datetime.datetime) -> upstream_releases.Release:
        _save(notes, "pypi:sample@0.5.0")
        return upstream_releases.Release("0.5.0", _NOW - datetime.timedelta(days=2))

    assert upstream_releases.check(notes, notes.parent, entries, _NOW, read_release=read) == ([], [])
    assert waits.release_wait(_data(path)[0]) == ("pypi:sample@0.5.0",)


def test_a_wait_replaced_by_an_older_atk_no_longer_counts() -> None:
    data: dict[str, Any] = {}
    waits.set_release_wait(data, ("pypi:sample@0.4.1",), _BODY, _NAME, _NOW)
    data["cooldown_reason"] = "決まった時刻を待つ"
    assert waits.release_wait(data) == ()
