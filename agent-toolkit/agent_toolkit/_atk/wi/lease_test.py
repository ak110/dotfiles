import dataclasses
import datetime
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import lease, process_loop_schedule
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

_NOW = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=datetime.UTC)
_NAME = "20261205-010000-001.md"


def _lease(**changes: object) -> lease.Lease:
    base = lease.Lease("a" * 32, "here", "lane", delegated=False, process_loop=False, acquired=_NOW, expires=_NOW + lease.TTL)
    return dataclasses.replace(base, **changes)


def _observer(*, session: str | None = None, process_loop: bool = False, registry: str = "running") -> lease.Observer:
    return lease.Observer("here", session, process_loop, lambda _session: registry)


_FRESH = {"acquired": _NOW, "expires": _NOW + lease.TTL}
_DUE = {"acquired": _NOW - 2 * lease.RENEW_AFTER, "expires": _NOW + lease.TTL - 2 * lease.RENEW_AFTER}


@pytest.mark.parametrize(
    ("held", "observer", "legacy_started", "expected"),
    [
        pytest.param(None, _observer(), _NOW - lease.TTL / 2, lease.Action.KEEP, id="legacy-recent"),
        pytest.param(None, _observer(), _NOW - lease.TTL, lease.Action.RELEASE, id="legacy-old"),
        pytest.param(None, _observer(), None, lease.Action.RELEASE, id="legacy-unknown-start"),
        pytest.param(_lease(expires=_NOW), _observer(session="lane"), None, lease.Action.RELEASE, id="expired"),
        pytest.param(
            _lease(delegated=True, **_FRESH), _observer(registry="missing"), None, lease.Action.RELEASE, id="lost-delegate"
        ),
        pytest.param(
            _lease(delegated=True, host="elsewhere", **_FRESH),
            _observer(registry="missing"),
            None,
            lease.Action.KEEP,
            id="other-host-registry-unknown",
        ),
        pytest.param(_lease(**_FRESH), _observer(session="lane"), None, lease.Action.KEEP, id="owner-recently-renewed"),
        pytest.param(_lease(**_DUE), _observer(session="lane"), None, lease.Action.RENEW, id="owner-renews"),
        pytest.param(_lease(**_DUE), _observer(session="other"), None, lease.Action.KEEP, id="stranger-keeps"),
        pytest.param(
            _lease(host="elsewhere", **_DUE), _observer(session="lane"), None, lease.Action.KEEP, id="other-host-keeps"
        ),
        pytest.param(
            _lease(process_loop=True, **_DUE), _observer(process_loop=True), None, lease.Action.RENEW, id="loop-renews"
        ),
        pytest.param(
            _lease(process_loop=True, delegated=True, **_DUE),
            _observer(process_loop=True, registry="released"),
            None,
            lease.Action.KEEP,
            id="loop-stops-renewing-released-lane",
        ),
        pytest.param(
            _lease(process_loop=False, **_DUE), _observer(process_loop=True), None, lease.Action.KEEP, id="loop-ignores-session"
        ),
    ],
)
def test_judge(held, observer, legacy_started, expected) -> None:
    assert lease.judge(held, now=_NOW, observer=observer, legacy_started=legacy_started).action is expected


@pytest.mark.parametrize("session", ["lane", None])
def test_lease_survives_frontmatter_round_trip(session: str | None) -> None:
    held = _lease(session=session, delegated=True, process_loop=True)
    text = serialize_frontmatter({"state": "processing", lease.KEY: held.to_frontmatter()}, "\n本文\n")
    parsed = parse_frontmatter(serialize_frontmatter(*parse_frontmatter(text) or ({}, "")))
    assert parsed is not None and lease.Lease.parse(parsed[0][lease.KEY]) == held


def _write(notes: pathlib.Path, held: lease.Lease | None) -> pathlib.Path:
    path = notes / "2026" / "12" / _NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {"state": "processing", "type": "awi", "target_repo": "github.com/example/foo"}
    if held is not None:
        data[lease.KEY] = held.to_frontmatter()
    data["merge_branch"] = "feature/x"
    path.write_text(serialize_frontmatter(data, "\n# 要求\n\n本文\n"), encoding="utf-8")
    return path


def _clones(tmp_path: pathlib.Path, held: lease.Lease | None) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    seed = git_repository.init_repository(tmp_path / "seed", initial_branch="main", origin=str(remote))
    _write(seed, held)
    git_repository.commit_all(seed, "chore: start processing 1 entry")
    git_repository.run_git(seed, "push", "--quiet", "-u", "origin", "main")
    clones = []
    for name in ("host-a", "host-b"):
        git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), name)
        clones.append(tmp_path / name)
    return remote, clones[0], clones[1]


def _remote_state(remote: pathlib.Path) -> tuple[dict, str]:
    parsed = parse_frontmatter(git_repository.git_output(remote, "show", f"main:2026/12/{_NAME}") + "\n")
    assert parsed is not None
    return parsed


def test_expired_lease_is_released_with_trace_and_pushed(tmp_path: pathlib.Path) -> None:
    remote, host_a, _ = _clones(tmp_path, _lease(host="elsewhere", acquired=_NOW - lease.TTL, expires=_NOW))
    result = lease.reconcile(host_a, now=_NOW, observer=_observer())
    assert result is not None and [name for name, _ in result.released] == [_NAME]
    data, body = _remote_state(remote)
    assert data["state"] == "inbox" and lease.KEY not in data
    assert f"## {lease.RELEASE_HEADING}" in body
    assert "ホストelsewhere" in body and "作業ブランチ: feature/x" in body
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: release 1 processing lease(s)"


def test_release_loses_to_a_concurrent_renewal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = _lease(host="elsewhere", acquired=_NOW - lease.TTL, expires=_NOW)
    remote, host_a, host_b = _clones(tmp_path, held)
    renewed = dataclasses.replace(held, expires=_NOW + lease.TTL)
    original = lease._apply  # pylint: disable=protected-access

    def renew_elsewhere_first(change: lease.Change, now: datetime.datetime) -> None:
        _write(host_b, renewed)
        git_repository.commit_all(host_b, "chore: renew 1 processing lease(s)")
        git_repository.run_git(host_b, "push", "--quiet")
        original(change, now)

    monkeypatch.setattr(lease, "_apply", renew_elsewhere_first)
    assert lease.reconcile(host_a, now=_NOW, observer=_observer()) is None
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["expires"] == renewed.expires.isoformat(timespec="seconds")
    assert git_repository.git_output(host_a, "status", "--porcelain") == ""


def test_wi_list_releases_legacy_processing_but_skip_pull_does_not(tmp_path: pathlib.Path) -> None:
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main")
    path = _write_awi_file(notes, _NAME)
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, "リース導入前の着手")
    with pytest.raises(SystemExit):
        atk.main(["wi", "list", "--skip-pull"], home=tmp_path)
    assert "state: processing" in path.read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as listed:
        atk.main(["wi", "list"], home=tmp_path)
    assert listed.value.code == 0
    text = path.read_text(encoding="utf-8")
    assert "state: inbox" in text and "リース導入前の着手" in text
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


def _held(path: pathlib.Path) -> lease.Lease | None:
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return lease.Lease.parse(parsed[0][lease.KEY])


def test_start_processing_writes_lease_that_its_session_renews(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main")
    path = _write_awi_file(notes, _NAME)
    git_repository.commit_all(notes, "投入")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "owner-session")
    with pytest.raises(SystemExit):
        atk.main(["wi", "start-processing", _NAME, "--target-repo", "github.com/example/foo"], home=tmp_path, now=_NOW)
    held = _held(path)
    assert held is not None and held.session == "owner-session" and held.expires == _NOW + lease.TTL
    later = _NOW + 2 * lease.RENEW_AFTER
    stranger = lease.reconcile(notes, now=later, observer=dataclasses.replace(lease.observer(), session="stranger"))
    assert stranger == lease.Result()
    owner = lease.reconcile(notes, now=later, observer=lease.observer())
    assert owner is not None and owner.renewed == (_NAME,)
    renewed = _held(path)
    assert renewed == dataclasses.replace(held, expires=later + lease.TTL)


def test_process_loop_scheduler_renews_leases_taken_inside_the_loop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    held = _lease(host=lease.host_name(), session="lane-session", process_loop=True, **_DUE)
    path = _write(notes, held)
    git_repository.commit_all(notes, "chore: start processing 1 entry")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    process_loop_schedule._reconcile_leases(_NOW.timestamp())  # pylint: disable=protected-access
    assert _held(path) == dataclasses.replace(held, expires=_NOW + lease.TTL)
