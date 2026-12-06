import dataclasses
import datetime
import os
import pathlib
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

_NOW = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=datetime.UTC)
_NAME = "20261205-010000-001.md"


def _lease(**changes: object) -> lease.Lease:
    base = lease.Lease("a" * 32, "here", "lane", delegated=False, process_loop=False, acquired=_NOW, expires=_NOW + lease.TTL)
    return dataclasses.replace(base, **changes)


def _observer(*sessions: str, registry: str = "missing") -> lease.Observer:
    return lease.Observer("here", frozenset(sessions), lambda _session: registry)


_FRESH = {"acquired": _NOW, "expires": _NOW + lease.TTL}
_DUE = {"acquired": _NOW - 2 * lease.RENEW_AFTER, "expires": _NOW + lease.TTL - 2 * lease.RENEW_AFTER}


@pytest.mark.parametrize(
    ("held", "observer", "expected"),
    [
        pytest.param(_lease(expires=_NOW), _observer("lane"), lease.Action.RELEASE, id="expired"),
        pytest.param(_lease(delegated=True, **_FRESH), _observer(registry="missing"), lease.Action.RELEASE, id="lost-delegate"),
        pytest.param(
            _lease(delegated=True, host="elsewhere", **_FRESH),
            _observer(registry="missing"),
            lease.Action.KEEP,
            id="other-host-registry-unknown",
        ),
        pytest.param(_lease(**_FRESH), _observer("lane"), lease.Action.KEEP, id="owner-recently-renewed"),
        pytest.param(_lease(**_DUE), _observer("lane"), lease.Action.RENEW, id="owner-renews"),
        pytest.param(_lease(**_DUE), _observer("other"), lease.Action.KEEP, id="stranger-keeps"),
        pytest.param(_lease(host="elsewhere", **_DUE), _observer("lane"), lease.Action.KEEP, id="other-host-keeps"),
        pytest.param(
            _lease(process_loop=True, **_DUE), _observer("loop", "lane"), lease.Action.RENEW, id="loop-lineage-renews"
        ),
        pytest.param(
            _lease(process_loop=True, **_DUE), _observer("next-loop"), lease.Action.KEEP, id="other-loop-keeps-dead-main"
        ),
        pytest.param(
            _lease(process_loop=True, delegated=True, **_DUE),
            _observer("loop", registry="running"),
            lease.Action.RENEW,
            id="running-lane-renews",
        ),
        *(
            pytest.param(
                _lease(process_loop=True, delegated=True, **_DUE),
                _observer("loop", registry=state),
                lease.Action.KEEP,
                id=f"{state}-lane-not-renewed",
            )
            for state in ("terminal", "released", "unreadable")
        ),
    ],
)
def test_judge(held, observer, expected) -> None:
    assert lease.judge(held, now=_NOW, observer=observer).action is expected


@pytest.mark.parametrize("session", ["lane", None])
def test_lease_survives_frontmatter_round_trip(session: str | None) -> None:
    held = _lease(session=session, delegated=True, process_loop=True)
    text = serialize_frontmatter({"state": "processing", lease.KEY: held.to_frontmatter()}, "\n本文\n")
    parsed = parse_frontmatter(serialize_frontmatter(*parse_frontmatter(text) or ({}, "")))
    assert parsed is not None and lease.Lease.parse(parsed[0][lease.KEY]) == held


def _write(notes: pathlib.Path, held: lease.Lease | None, *, state: str = "processing") -> pathlib.Path:
    path = notes / "2026" / "12" / _NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {"state": state, "type": "awi", "target_repo": "github.com/example/foo"}
    if held is not None:
        data[lease.KEY] = held.to_frontmatter()
    data["merge_branch"] = "feature/x"
    path.write_text(serialize_frontmatter(data, "\n# 要求\n\n本文\n"), encoding="utf-8")
    return path


def _clones(
    tmp_path: pathlib.Path, held: lease.Lease | None, *, state: str = "processing"
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    seed = git_repository.init_repository(tmp_path / "seed", initial_branch="main", origin=str(remote))
    _write(seed, held, state=state)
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


def test_wi_list_keeps_legacy_processing_and_asks_for_a_decision(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """リース導入前の着手は、旧版の担当がまだ処理中かを判定できないため戻さない。

    一覧の警告で判断を求める。  pyfltr: allow-comment
    """
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main")
    path = _write_awi_file(notes, _NAME)
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    old = {"GIT_AUTHOR_DATE": "2026-12-01T00:00:00+00:00", "GIT_COMMITTER_DATE": "2026-12-01T00:00:00+00:00"}
    git_repository.commit_all(notes, "chore: start processing 1 entry", env={**os.environ, **old})
    with pytest.raises(SystemExit) as listed:
        atk.main(["wi", "list"], home=tmp_path, now=_NOW)
    assert listed.value.code == 0
    assert "state: processing" in path.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert _NAME in err and "atk wi return-to-inbox" in err
    result = lease.reconcile(notes, now=_NOW, observer=_observer())
    assert result is not None and result.released == ()
    started = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
    assert result.unleased == (lease.Unleased(_NAME, started, started),)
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
    stranger = lease.reconcile(
        notes, now=later, observer=dataclasses.replace(lease.observer(), sessions=frozenset({"stranger"}))
    )
    assert stranger == lease.Result()
    owner = lease.reconcile(notes, now=later, observer=lease.observer())
    assert owner is not None and owner.renewed == (_NAME,)
    renewed = _held(path)
    assert renewed == dataclasses.replace(held, expires=later + lease.TTL)


def _expired() -> lease.Lease:
    return _lease(host="elsewhere", acquired=_NOW - lease.TTL, expires=_NOW)


def test_quoted_processing_state_is_released(tmp_path: pathlib.Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    path = _write(notes, _expired())
    path.write_text(path.read_text(encoding="utf-8").replace("state: processing", 'state: "processing"'), encoding="utf-8")
    git_repository.commit_all(notes, "chore: start processing 1 entry")
    result = lease.reconcile(notes, now=_NOW, observer=_observer())
    assert result is not None and [name for name, _ in result.released] == [_NAME]


def test_reconcile_leaves_an_item_with_uncommitted_edits(tmp_path: pathlib.Path) -> None:
    remote, host_a, _ = _clones(tmp_path, _expired())
    path = host_a / "2026" / "12" / _NAME
    edited = path.read_text(encoding="utf-8") + "\n手で書きかけの追記\n"
    path.write_text(edited, encoding="utf-8")
    assert lease.reconcile(host_a, now=_NOW, observer=_observer()) == lease.Result()
    assert path.read_text(encoding="utf-8") == edited
    assert _remote_state(remote)[0]["state"] == "processing"
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: start processing 1 entry"


@pytest.mark.parametrize("state", ["inbox", "adopted", "rejected", "hold"])
def test_saving_a_wi_outside_processing_drops_the_lease(state: str) -> None:
    text = serialize_frontmatter({"state": state, lease.KEY: _lease().to_frontmatter()}, "\n本文\n")
    parsed = parse_frontmatter(text)
    assert parsed is not None and lease.KEY not in parsed[0] and parsed[0]["state"] == state


def _atk(notes: pathlib.Path, session: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, *argv: str) -> int:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit) as finished:
        atk.main(["wi", *argv, _NAME, "--target-repo", "github.com/example/foo"], home=tmp_path, now=_NOW)
    return int(finished.value.code or 0)


def _assert_guidance_order(err: str) -> None:
    """拒否の案内が、操作の停止、照会と解放後の正規の着手、ユーザーの選択肢の順に並ぶことを確かめる。  pyfltr: allow-comment"""
    guidance = err.split("次の操作: ", 1)[1]
    steps = [
        "この項目の操作を止める",
        "`atk wi list`で現在の状態を照会する",
        "`atk wi start-processing`",
        "ユーザーが自分で引き取ると決めた時",
    ]
    positions = [guidance.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "担当からユーザーへこの操作を依頼しない" in guidance


def test_released_holder_cannot_finish_an_item_another_agent_reclaimed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, host_a, host_b = _clones(tmp_path, None, state="inbox")
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    first = _remote_state(remote)[0][lease.KEY]["id"]
    git_repository.run_git(host_b, "pull", "--quiet")
    released = lease.reconcile(host_b, now=_NOW + lease.TTL, observer=_observer())
    assert released is not None and released.released
    assert _atk(host_b, "session-b", monkeypatch, tmp_path, "start-processing") == 0
    second = _remote_state(remote)[0][lease.KEY]["id"]
    assert second != first
    capsys.readouterr()
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "reject", "--note", "古い担当の結果") != 0
    err = capsys.readouterr().err
    data, _ = _remote_state(remote)
    expires = lease.Lease.parse(data[lease.KEY])
    assert expires is not None
    assert "この会話はそのリースを持たない" in err
    assert f"リースの期限は{format_display_time(expires.expires)}の見込み（所有者の活動で延びることがある）" in err
    assert "過ぎても照会で解放されていなければやり直さない" in err
    _assert_guidance_order(err)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == second
    assert git_repository.git_output(host_a, "status", "--porcelain") == ""
    assert _atk(host_b, "session-b", monkeypatch, tmp_path, "reject", "--note", "新しい担当の結果") == 0
    data, _ = _remote_state(remote)
    assert data["state"] == "rejected" and lease.KEY not in data


def test_holder_loses_when_the_item_is_reclaimed_between_check_and_push(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, host_a, host_b = _clones(tmp_path, None, state="inbox")
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    before = git_repository.git_output(host_a, "rev-parse", "HEAD")
    reclaimed = _lease(host="elsewhere", session="session-b", id="b" * 32)
    original = lease.guard

    def reclaim_after_check(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        verify = original(*args, **kwargs)
        git_repository.run_git(host_b, "pull", "--quiet")
        _write(host_b, reclaimed)
        git_repository.commit_all(host_b, "chore: start processing 1 entry")
        git_repository.run_git(host_b, "push", "--quiet")
        return verify

    monkeypatch.setattr(lease, "guard", reclaim_after_check)
    capsys.readouterr()
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "reject", "--note", "古い担当の結果") != 0
    err = capsys.readouterr().err
    assert "確認の後に他の更新で解放か着手し直しされた" in err
    assert "期限" not in err.split("次の操作: ", 1)[0] and "期限の時刻は目安" not in err
    _assert_guidance_order(err)
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == reclaimed.id
    assert git_repository.git_output(host_a, "rev-parse", "HEAD") == before
    assert git_repository.git_output(host_a, "status", "--porcelain") == ""


@pytest.mark.parametrize("staged", ["edit", "removal"])
@pytest.mark.parametrize("bulk", [False, True], ids=["named", "all"])
def test_rejected_claim_leaves_no_lease_and_can_be_retried(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bulk: bool, staged: str
) -> None:
    """着手のpushをremoteが拒否したら、着手のcommitも保持リースも残さず、indexと作業ツリーの未commitの編集を保ち、再実行で着手できる。

    pyfltr: allow-comment
    """
    remote, host_a, _ = _clones(tmp_path, None, state="inbox")
    other = host_a / "notes.txt"
    other.write_text("基点\n", encoding="utf-8")
    git_repository.commit_all(host_a, "chore: add notes")
    git_repository.run_git(host_a, "push", "--quiet")
    before = git_repository.git_output(host_a, "rev-parse", "HEAD")
    target = host_a / "2026" / "12" / _NAME
    relative = target.relative_to(host_a).as_posix()
    staged_target = target.read_text(encoding="utf-8") + "\nステージ済みの書きかけ\n"
    if staged == "edit":
        target.write_text(staged_target, encoding="utf-8")
        git_repository.run_git(host_a, "add", relative)
    else:
        git_repository.run_git(host_a, "rm", "--cached", "--quiet", relative)
    edited_target = staged_target + "\n着手前の書きかけ\n"
    target.write_text(edited_target, encoding="utf-8")
    other.write_text("対象外のステージ済み\n", encoding="utf-8")
    git_repository.run_git(host_a, "add", "notes.txt")
    other.write_text("対象外の書きかけ\n", encoding="utf-8")
    reject_pushes(remote, "cannot lock ref 'refs/heads/main'")
    argv = ("start-processing", "--all", "--yes") if bulk else ("start-processing",)

    def claim() -> int:
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(host_a))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-a")
        monkeypatch.setenv("CLAUDECODE", "1")
        names = () if bulk else (_NAME,)
        with pytest.raises(SystemExit) as finished:
            atk.main(["wi", *argv, *names, "--target-repo", "github.com/example/foo"], home=tmp_path, now=_NOW)
        return int(finished.value.code or 0)

    assert claim() != 0
    assert "今回の着手を取り消した" in capsys.readouterr().err
    assert git_repository.git_output(host_a, "rev-parse", "HEAD") == before
    assert target.read_text(encoding="utf-8") == edited_target
    if staged == "edit":
        assert git_repository.git_output(host_a, "show", f":{relative}") + "\n" == staged_target, "indexの内容も着手前へ戻す"
    else:
        assert git_repository.git_output(host_a, "ls-files", "--", relative) == "", "indexに無い状態も着手前へ戻す"
    assert git_repository.git_output(host_a, "show", ":notes.txt") == "対象外のステージ済み", "対象外のindexに触れない"
    assert other.read_text(encoding="utf-8") == "対象外の書きかけ\n"
    assert lease.held("session-a", host_a) == {}
    assert _remote_state(remote)[0]["state"] == "inbox"
    git_repository.run_git(host_a, "push", "--quiet")
    assert git_repository.git_output(remote, "rev-parse", "main") == before, "拒否された着手は後のpushでも公開されない"
    assert claim() == 0
    data, body = _remote_state(remote)
    assert data["state"] == "processing" and "着手前の書きかけ" in body
    assert lease.held("session-a", host_a) == {_NAME: data[lease.KEY]["id"]}
