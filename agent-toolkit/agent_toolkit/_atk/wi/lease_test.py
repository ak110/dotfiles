import dataclasses
import datetime
import os
import pathlib
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import place
from agent_toolkit._atk.wi import lease, user_comment
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._atk.wi.observation_record import Reflection
from agent_toolkit._common import session_activity, session_registry
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

_NOW = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=datetime.UTC)
_LATER = _NOW + datetime.timedelta(days=30)
_NAME = "20261205-010000-001.md"
_PROCESS = ProcessIdentity(4242, 1000.0, "linux:3f2c8a52-5d0e-4c1b-9a77-0b6f3f1d2e10:99")
_RESUMED = ProcessIdentity(4343, 2000.0, "linux:3f2c8a52-5d0e-4c1b-9a77-0b6f3f1d2e10:120")


def _owner(**changes: object) -> lease.Owner:
    base = lease.Owner("a" * 32, "here", lease.Kind.CONVERSATION, "session-a", _PROCESS, _NOW)
    return dataclasses.replace(base, **changes)


def _legacy(**changes: object) -> lease.Lease:
    base = lease.Lease(
        "a" * 32, "here", "lane", delegated=False, process_loop=False, acquired=_NOW, expires=_NOW + lease.LEGACY_TTL
    )
    return dataclasses.replace(base, **changes)


def _observer(
    *sessions: str,
    registry: lease.RegistryState = "missing",
    supervisor: tuple[str | None, bool] = (None, False),
    alive: bool | None = None,
    process: ProcessIdentity | None = None,
) -> lease.Observer:
    return lease.Observer(
        "here",
        frozenset(sessions),
        lambda _session: registry,
        supervisor=lambda: supervisor,
        alive=lambda _identity: alive,
        process=process,
    )


_KEEP, _UPDATE, _RELEASE = lease.Action.KEEP, lease.Action.UPDATE, lease.Action.RELEASE
_ALIVE, _OTHER, _UNKNOWN, _ENDED = lease.Status.ALIVE, lease.Status.OTHER_HOST, lease.Status.UNKNOWN, lease.Status.ENDED


@pytest.mark.parametrize(
    ("held", "observer", "action", "status"),
    [
        pytest.param(_owner(kind=lease.Kind.DELEGATE, process=None), _observer(), _RELEASE, _ENDED, id="delegate-gone"),
        pytest.param(
            _owner(kind=lease.Kind.DELEGATE, process=None), _observer(registry="running"), _KEEP, _ALIVE, id="delegate-running"
        ),
        pytest.param(
            _owner(kind=lease.Kind.DELEGATE, process=None),
            _observer(registry="terminal"),
            _KEEP,
            _ALIVE,
            id="delegate-finished-but-registered",
        ),
        pytest.param(
            _owner(kind=lease.Kind.DELEGATE, process=None),
            _observer(registry="stopped"),
            _RELEASE,
            _ENDED,
            id="delegate-stopped",
        ),
        pytest.param(
            _owner(kind=lease.Kind.DELEGATE, process=None),
            _observer(registry="released"),
            _KEEP,
            _ALIVE,
            id="delegate-retention-expired-is-resumable",
        ),
        pytest.param(
            _owner(kind=lease.Kind.DELEGATE, process=None),
            _observer(registry="unreadable"),
            _KEEP,
            _UNKNOWN,
            id="delegate-unreadable",
        ),
        pytest.param(
            _owner(kind=lease.Kind.PROCESS_LOOP, session="loop", process=None),
            _observer(supervisor=("loop", True)),
            _KEEP,
            _ALIVE,
            id="loop-running",
        ),
        pytest.param(
            _owner(kind=lease.Kind.PROCESS_LOOP, session="loop", process=None),
            _observer(supervisor=("loop", False)),
            _KEEP,
            _UNKNOWN,
            id="loop-restarting",
        ),
        pytest.param(
            _owner(kind=lease.Kind.PROCESS_LOOP, session="loop", process=None),
            _observer(supervisor=("next-loop", True)),
            _RELEASE,
            _ENDED,
            id="loop-replaced",
        ),
        pytest.param(
            _owner(kind=lease.Kind.PROCESS_LOOP, session="loop", process=None),
            _observer(),
            _KEEP,
            _UNKNOWN,
            id="loop-record-missing",
        ),
        pytest.param(_owner(), _observer("session-a", process=_PROCESS), _KEEP, _ALIVE, id="conversation-self"),
        pytest.param(_owner(), _observer(alive=True), _KEEP, _ALIVE, id="conversation-process-alive"),
        pytest.param(_owner(), _observer(alive=False), _RELEASE, _ENDED, id="conversation-process-ended"),
        pytest.param(_owner(), _observer(alive=None), _KEEP, _UNKNOWN, id="conversation-process-unobservable"),
        pytest.param(_owner(process=None), _observer(alive=False), _KEEP, _UNKNOWN, id="conversation-without-process"),
        pytest.param(_owner(kind=lease.Kind.USER, process=None), _observer(), _KEEP, _UNKNOWN, id="user"),
        pytest.param(_owner(host="elsewhere"), _observer(alive=False), _KEEP, _OTHER, id="other-host-conversation"),
        pytest.param(
            _owner(host="elsewhere", kind=lease.Kind.DELEGATE, process=None),
            _observer(),
            _KEEP,
            _OTHER,
            id="other-host-delegate",
        ),
        pytest.param(_legacy(expires=_NOW), _observer(), _RELEASE, _ENDED, id="legacy-expired"),
        pytest.param(_legacy(delegated=True), _observer(), _RELEASE, _ENDED, id="legacy-lost-delegate"),
        pytest.param(_legacy(host="elsewhere", delegated=True), _observer(), _KEEP, _OTHER, id="legacy-other-host"),
        pytest.param(_legacy(), _observer("lane"), _UPDATE, _ALIVE, id="legacy-self-moves-to-owner"),
        pytest.param(_legacy(), _observer(supervisor=("lane", True)), _UPDATE, _ALIVE, id="legacy-supervisor-moves"),
        pytest.param(_legacy(), _observer("stranger"), _KEEP, _UNKNOWN, id="legacy-stranger"),
        pytest.param(_legacy(delegated=True), _observer(registry="running"), _KEEP, _ALIVE, id="legacy-running-delegate"),
        pytest.param(_legacy(delegated=True), _observer(registry="stopped"), _RELEASE, _ENDED, id="legacy-stopped-delegate"),
        pytest.param(
            _legacy(delegated=True), _observer(registry="released"), _KEEP, _UNKNOWN, id="legacy-retention-expired-delegate"
        ),
    ],
)
def test_judge(held: lease.Holder, observer: lease.Observer, action: lease.Action, status: lease.Status) -> None:
    verdict = lease.judge(held, now=_NOW, observer=observer, updated=_NOW - datetime.timedelta(hours=23))
    assert (verdict.action, verdict.status) == (action, status)


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [
        pytest.param(
            session_registry.SessionResolution(session_registry.Resolution.RELEASED, released_reason="stopped"),
            "stopped",
            id="stopped",
        ),
        pytest.param(
            session_registry.SessionResolution(session_registry.Resolution.RELEASED, released_reason="retention_expired"),
            "released",
            id="retention-expired",
        ),
        pytest.param(session_registry.SessionResolution(session_registry.Resolution.TERMINAL), "terminal", id="terminal"),
    ],
)
def test_registry_state_separates_stopped_from_resumable_release(
    monkeypatch: pytest.MonkeyPatch, resolution: session_registry.SessionResolution, expected: str
) -> None:
    """明示の停止による解放だけを終了の状態にし、保持期限の失効は再開できる解放として残す。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_registry, "resolve", lambda _session_id, **_options: resolution)
    assert lease._registry_state("session-a") == expected


@pytest.mark.parametrize("held", [_owner(), _owner(kind=lease.Kind.DELEGATE, process=None)], ids=["conversation", "delegate"])
def test_live_owner_is_kept_regardless_of_elapsed_time(held: lease.Owner) -> None:
    """生きている担当の項目は時間がたっても戻らない。  pyfltr: allow-comment"""
    verdict = lease.judge(held, now=_LATER, observer=_observer(registry="running", alive=True))
    assert verdict.action is _KEEP and verdict.status is _ALIVE


def test_resumed_conversation_updates_the_recorded_process() -> None:
    """会話の再開でプロセスが変わったら、照会した会話自身が所有の記録を新しいプロセスへ移す。  pyfltr: allow-comment"""
    verdict = lease.judge(_owner(), now=_LATER, observer=_observer("session-a", process=_RESUMED))
    assert verdict.action is _UPDATE and verdict.owner == _owner(process=_RESUMED)


def test_legacy_lease_moves_to_an_owner_without_deadline() -> None:
    verdict = lease.judge(_legacy(session="session-a"), now=_NOW, observer=_observer("session-a", process=_PROCESS))
    assert verdict.owner == lease.Owner("a" * 32, "here", lease.Kind.CONVERSATION, "session-a", _PROCESS, _NOW)


def test_legacy_lease_takes_precedence_when_both_are_recorded() -> None:
    """旧版が着手し直すと`owner`を残したまま`lease`を書くため、`lease`を現在の所有とする。  pyfltr: allow-comment"""
    data = {lease.KEY: _owner(id="b" * 32).to_frontmatter(), lease.LEGACY_KEY: _legacy().to_frontmatter()}
    assert lease.holder_of(data) == _legacy()


@pytest.mark.parametrize(
    "held",
    [_owner(), _owner(session=None, process=None, kind=lease.Kind.USER), _owner(process=ProcessIdentity(7, 1.5))],
    ids=["conversation", "user", "without-start-id"],
)
def test_owner_survives_frontmatter_round_trip(held: lease.Owner) -> None:
    text = serialize_frontmatter({"state": "processing", lease.KEY: held.to_frontmatter()}, "\n本文\n")
    parsed = parse_frontmatter(serialize_frontmatter(*parse_frontmatter(text) or ({}, "")))
    assert parsed is not None and lease.Owner.parse(parsed[0][lease.KEY]) == held
    assert "expires" not in parsed[0][lease.KEY]


def _write(
    notes: pathlib.Path, held: lease.Holder | None, *, state: str = "processing", body: str = "\n# 要求\n\n本文\n"
) -> pathlib.Path:
    path = notes / "2026" / "12" / _NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {"state": state, "type": "awi", "target_repo": "github.com/example/foo"}
    if held is not None:
        data[lease.LEGACY_KEY if isinstance(held, lease.Lease) else lease.KEY] = held.to_frontmatter()
    data["merge_branch"] = "feature/x"
    path.write_text(serialize_frontmatter(data, body), encoding="utf-8")
    return path


def _clones(
    tmp_path: pathlib.Path, held: lease.Holder | None, *, state: str = "processing", body: str = "\n# 要求\n\n本文\n"
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    seed = git_repository.init_repository(tmp_path / "seed", initial_branch="main", origin=str(remote))
    _write(seed, held, state=state, body=body)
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


def _ended() -> lease.Owner:
    return _owner(host=lease.host_name())


def _local_observer(*, alive: bool | None = False) -> lease.Observer:
    return dataclasses.replace(_observer(alive=alive), host=lease.host_name())


def _remote_history(remote: pathlib.Path) -> str:
    return git_repository.git_output(remote, "show", f"main:attachments/{pathlib.Path(_NAME).stem}/history.md")


def test_ended_conversation_is_released_with_trace_and_pushed(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.wi.readiness import calculate_readiness

    remote, host_a, _ = _clones(tmp_path, _ended())
    result = lease.reconcile(host_a, now=_NOW, observer=_local_observer())
    assert calculate_readiness(host_a, None, now=_NOW).actionable_count == 1
    assert result is not None and result.released == ((_NAME, "着手した会話のプロセスが終了した"),)
    data, body = _remote_state(remote)
    assert data["state"] == "inbox" and lease.KEY not in data
    assert f"## {lease.RELEASE_HEADING}" not in body
    trace = _remote_history(remote)
    assert f"## {lease.RELEASE_HEADING}" in trace
    assert f"場所{place.current().host}" in trace and "作業ブランチ: feature/x" in trace
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: release 1 processing owner(s)"


def test_release_trace_keeps_the_user_comment(tmp_path: pathlib.Path) -> None:
    """ユーザーコメント節は末尾に置く契約のため、解放の経緯は添付へ移し、コメントは変わらない。  pyfltr: allow-comment"""
    original = "\n# 要求\n\n本文\n\n## ユーザーコメント\n\n仕事環境でも起きる。\n"
    remote, host_a, _ = _clones(tmp_path, _ended(), body=original)
    lease.reconcile(host_a, now=_NOW, observer=_local_observer())
    _data, body = _remote_state(remote)
    assert body == original
    assert user_comment.extract_user_comment(body) == "仕事環境でも起きる。"
    assert "仕事環境でも起きる。" not in _remote_history(remote)


@pytest.mark.parametrize(
    ("delegator", "action", "status"),
    [
        pytest.param(False, _RELEASE, _ENDED, id="delegator-ended"),
        pytest.param(True, _KEEP, _ALIVE, id="delegator-continues"),
        pytest.param(None, _KEEP, _ALIVE, id="delegator-unknown"),
    ],
)
@pytest.mark.parametrize(
    "held",
    [_owner(kind=lease.Kind.DELEGATE, process=None), _legacy(delegated=True, session="session-a")],
    ids=["owner", "legacy"],
)
def test_retention_expired_delegate_returns_only_when_its_delegator_ended(
    held: lease.Holder, delegator: bool | None, action: lease.Action, status: lease.Status
) -> None:
    """保持期限で解放された委譲先は、続けられる委譲元がこのホストで終わったと確かめた時だけ戻る。  pyfltr: allow-comment"""
    asked: list[str] = []

    def continues(session: str) -> bool | None:
        asked.append(session)
        return delegator

    observer = dataclasses.replace(_observer(registry="released"), delegator=continues)
    verdict = lease.judge(held, now=_NOW, observer=observer, updated=_NOW - datetime.timedelta(hours=23))
    expected_status = _UNKNOWN if isinstance(held, lease.Lease) and action is _KEEP else status
    assert (verdict.action, verdict.status) == (action, expected_status)
    assert asked == ["session-a"]


def test_retention_expired_delegate_is_released_with_trace(tmp_path: pathlib.Path) -> None:
    """委譲元が終わった保持期限切れの委譲先のWIは照合でinboxへ戻り、着手の解放に理由が残る。  pyfltr: allow-comment"""
    remote, host_a, _ = _clones(tmp_path, _owner(host=lease.host_name(), kind=lease.Kind.DELEGATE, process=None))
    observer = dataclasses.replace(_local_observer(), resolve=lambda _session: "released", delegator=lambda _session: False)
    result = lease.reconcile(host_a, now=_NOW, observer=observer)
    assert result is not None and [name for name, _ in result.released] == [_NAME]
    data, body = _remote_state(remote)
    assert data["state"] == "inbox" and lease.KEY not in data
    assert lease.RELEASE_HEADING not in body
    trace = _remote_history(remote)
    assert "保持期限の失効" in trace and "委譲元もこのホストで終わった" in trace


def _registry(
    monkeypatch: pytest.MonkeyPatch,
    launchers: dict[str, str],
    states: dict[str, session_registry.SessionResolution],
    *,
    supervisor: tuple[str | None, bool] = (None, False),
    roots: dict[str, bool] | None = None,
) -> None:
    """委譲の連鎖（会話IDから起動元）と各会話の登録・記録したプロセスの存否を与える。  pyfltr: allow-comment"""
    monkeypatch.setattr(lease.session_launchers, "launcher_of", launchers.get)
    monkeypatch.setattr(
        session_registry,
        "resolve",
        lambda session, **_options: states.get(
            session, session_registry.SessionResolution(session_registry.Resolution.MISSING)
        ),
    )
    monkeypatch.setattr(lease, "_supervisor_state", lambda: supervisor)

    class _Root:
        def __init__(self, alive: bool) -> None:
            self.alive = alive

        def exists(self) -> bool:
            return self.alive

    known = roots or {}
    monkeypatch.setattr(
        session_activity,
        "recorded_root_process",
        lambda session: _Root(known[session]) if session in known else None,
    )


_RUNNING = session_registry.SessionResolution(session_registry.Resolution.RUNNING)
_TERMINAL = session_registry.SessionResolution(session_registry.Resolution.TERMINAL)
_EXPIRED = session_registry.SessionResolution(session_registry.Resolution.RELEASED, released_reason="retention_expired")
_STOPPED_RELEASE = session_registry.SessionResolution(session_registry.Resolution.RELEASED, released_reason="stopped")


@pytest.mark.parametrize(
    ("launchers", "states", "supervisor", "roots", "expected"),
    [
        pytest.param({"child": "root"}, {}, (None, False), {"root": False}, False, id="root-conversation-ended"),
        pytest.param({"child": "root"}, {}, (None, False), {"root": True}, True, id="root-conversation-alive"),
        pytest.param({"child": "root"}, {}, (None, False), {}, None, id="root-conversation-unrecorded"),
        pytest.param({"child": "lane"}, {"lane": _RUNNING}, (None, False), {}, True, id="running-delegator"),
        pytest.param({"child": "lane"}, {"lane": _STOPPED_RELEASE}, (None, False), {}, False, id="stopped-delegator"),
        pytest.param(
            {"child": "lane", "lane": "root"}, {"lane": _TERMINAL}, (None, False), {"root": False}, False, id="via-terminal"
        ),
        pytest.param(
            {"child": "lane", "lane": "root"}, {"lane": _EXPIRED}, (None, False), {"root": True}, True, id="via-expired"
        ),
        pytest.param({"child": "loop"}, {}, ("loop", True), {}, True, id="supervisor-running"),
        pytest.param({"child": "loop"}, {}, ("loop", False), {"loop": False}, None, id="supervisor-restarting"),
        pytest.param({}, {}, (None, False), {}, None, id="launcher-unrecorded"),
        pytest.param({"child": "a", "a": "child"}, {"a": _TERMINAL}, (None, False), {}, None, id="cycle"),
    ],
)
def test_delegator_continues_follows_the_launcher_chain(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    launchers: dict[str, str],
    states: dict[str, session_registry.SessionResolution],
    supervisor: tuple[str | None, bool],
    roots: dict[str, bool],
    expected: bool | None,
) -> None:
    """委譲元が続いているかを起動元の連鎖で決め、確かめられない時はNoneにする。  pyfltr: allow-comment"""
    _registry(monkeypatch, launchers, states, supervisor=supervisor, roots=roots)
    assert lease._delegator_continues("child") is expected


def test_other_host_item_is_neither_released_nor_rewritten(tmp_path: pathlib.Path) -> None:
    """別のホストの所有は、そのホストの照会が判定する。こちらの照会は戻さず、書き換えもしない。  pyfltr: allow-comment"""
    remote, host_a, _ = _clones(tmp_path, _owner(host="elsewhere"))
    assert lease.reconcile(host_a, now=_LATER, observer=_local_observer()) == lease.Result()
    assert _remote_state(remote)[0]["state"] == "processing"
    statuses = lease.statuses(host_a, now=_LATER, observer=_local_observer())
    assert statuses[_NAME][1] is lease.Status.OTHER_HOST


def test_release_loses_to_a_concurrent_reclaim(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = _ended()
    remote, host_a, host_b = _clones(tmp_path, held)
    reclaimed = dataclasses.replace(held, id="b" * 32, session="session-b")
    original = lease._apply

    def reclaim_elsewhere_first(change: lease.Change, now: datetime.datetime, records: dict[str, list[str]]) -> bytes:
        _write(host_b, reclaimed)
        git_repository.commit_all(host_b, "chore: start processing 1 entry")
        git_repository.run_git(host_b, "push", "--quiet")
        return original(change, now, records)

    monkeypatch.setattr(lease, "_apply", reclaim_elsewhere_first)
    assert lease.reconcile(host_a, now=_NOW, observer=_local_observer()) is None
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == reclaimed.id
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


def _held(path: pathlib.Path) -> lease.Owner | None:
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return lease.Owner.parse(parsed[0][lease.KEY])


def test_start_processing_writes_an_owner_without_deadline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main")
    path = _write_awi_file(notes, _NAME)
    git_repository.commit_all(notes, "投入")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "owner-session")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("AI_AGENT", raising=False)
    monkeypatch.delenv("CODEX_CI", raising=False)
    monkeypatch.delenv("CURSOR_AGENT", raising=False)
    with pytest.raises(SystemExit):
        atk.main(["wi", "start-processing", _NAME, "--target-repo", "github.com/example/foo"], home=tmp_path, now=_NOW)
    held = _held(path)
    assert held is not None and held.session == "owner-session" and held.kind is lease.Kind.USER
    assert "expires" not in path.read_text(encoding="utf-8")
    stranger = dataclasses.replace(lease.observer(), sessions=frozenset({"stranger"}))
    assert lease.reconcile(notes, now=_LATER, observer=stranger) == lease.Result()
    assert _held(path) == held


def test_quoted_processing_state_is_released(tmp_path: pathlib.Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    path = _write(notes, _ended())
    path.write_text(path.read_text(encoding="utf-8").replace("state: processing", 'state: "processing"'), encoding="utf-8")
    git_repository.commit_all(notes, "chore: start processing 1 entry")
    result = lease.reconcile(notes, now=_NOW, observer=_local_observer())
    assert result is not None and [name for name, _ in result.released] == [_NAME]


def test_reconcile_leaves_an_item_with_uncommitted_edits(tmp_path: pathlib.Path) -> None:
    remote, host_a, _ = _clones(tmp_path, _ended())
    path = host_a / "2026" / "12" / _NAME
    edited = path.read_text(encoding="utf-8") + "\n手で書きかけの追記\n"
    path.write_text(edited, encoding="utf-8")
    assert lease.reconcile(host_a, now=_NOW, observer=_local_observer()) == lease.Result()
    assert path.read_text(encoding="utf-8") == edited
    assert _remote_state(remote)[0]["state"] == "processing"
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: start processing 1 entry"


@pytest.mark.parametrize("state", ["inbox", "adopted", "rejected", "hold"])
def test_saving_a_wi_outside_processing_drops_the_owner(state: str) -> None:
    data = {"state": state, lease.KEY: _owner().to_frontmatter(), lease.LEGACY_KEY: _legacy().to_frontmatter()}
    parsed = parse_frontmatter(serialize_frontmatter(data, "\n本文\n"))
    assert parsed is not None and parsed[0]["state"] == state
    assert lease.KEY not in parsed[0] and lease.LEGACY_KEY not in parsed[0]


def _atk(notes: pathlib.Path, session: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, *argv: str) -> int:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit) as finished:
        atk.main(["wi", *argv, _NAME, "--target-repo", "github.com/example/foo"], home=tmp_path, now=_NOW)
    return int(finished.value.code or 0)


def _assert_guidance_order(err: str) -> None:
    """案内が照会、着手、所有者の状態ごとの操作、ユーザーの選択肢の順に並ぶことを確かめる。  pyfltr: allow-comment"""
    guidance = err.split("次の操作: ", 1)[1]
    steps = [
        "`atk wi list`で現在の状態と所有者の判定（JSON Linesの`owner.status`、テキストの`owner_status=`）を照会する",
        "`atk wi start-processing`",
        "other_hostなら所有者のホストで判定する",
        "aliveは動かせない制約",
        "強制せず、AWIは`atk wi edit --append`",
        "終了・停止を確かめても処理中なら、うっかり防止",
        "`--force-lease <理由>`",
        "所有者のホストでもunknown",
        "ユーザーがそのWIを閉じると決めている時だけ",
        "理由に決定の所在",
        "それ以外の判定不能時は稼働中",
        "UWIの内部連絡は追記でユーザーに返信せず",
        "ユーザーが自分で引き取ると決めた時",
    ]
    positions = [guidance.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "担当からユーザーへこの操作を依頼しない" in guidance


def test_released_holder_cannot_finish_an_item_another_agent_reclaimed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """着手した会話のプロセスは実行環境の親プロセスに依らないよう固定し、終了の判定は観測側の`alive=False`で与える。

    pyfltr: allow-comment
    """
    monkeypatch.setattr(session_activity, "host_process", lambda: session_activity.HostProcess("claude", _PROCESS))
    remote, host_a, host_b = _clones(tmp_path, None, state="inbox")
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    first = _remote_state(remote)[0][lease.KEY]["id"]
    git_repository.run_git(host_b, "pull", "--quiet")
    released = lease.reconcile(host_b, now=_NOW, observer=_local_observer())
    assert released is not None and released.released
    assert _atk(host_b, "session-b", monkeypatch, tmp_path, "start-processing") == 0
    second = _remote_state(remote)[0][lease.KEY]["id"]
    assert second != first
    capsys.readouterr()
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "reject", "--note", "古い担当の結果") != 0
    err = capsys.readouterr().err
    assert "この会話はその所有を持たない" in err and "会話session-b" in err
    _assert_guidance_order(err)
    data, _ = _remote_state(remote)
    assert data["state"] == "processing" and data[lease.KEY]["id"] == second
    assert git_repository.git_output(host_a, "status", "--porcelain") == ""
    assert _atk(host_b, "session-b", monkeypatch, tmp_path, "reject", "--note", "新しい担当の結果") == 0
    data, _ = _remote_state(remote)
    assert data["state"] == "rejected" and lease.KEY not in data


def test_successor_reclaims_processing_item_and_stranger_is_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """担当交代の後任（委譲元が着手のidを控える会話）は着手し直して所有を移し、所有を持たない会話は拒否される。

    pyfltr: allow-comment
    """
    remote, host_a, _ = _clones(tmp_path, None, state="inbox")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "orchestrator")
    assert _atk(host_a, "predecessor", monkeypatch, tmp_path, "start-processing") == 0
    first = _remote_state(remote)[0][lease.KEY]
    assert lease.held("orchestrator", host_a) == {_NAME: first["id"]}
    capsys.readouterr()
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION")
    assert _atk(host_a, "stranger", monkeypatch, tmp_path, "start-processing") != 0
    assert "この会話はその所有を持たない" in capsys.readouterr().err
    assert _remote_state(remote)[0][lease.KEY]["id"] == first["id"]
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "orchestrator")
    assert _atk(host_a, "successor", monkeypatch, tmp_path, "start-processing") == 0
    second = _remote_state(remote)[0][lease.KEY]
    assert second["id"] != first["id"] and second["session"] == "successor"


def test_owner_removes_its_own_processing_item_and_stranger_is_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """中止や組み替えで自分が押さえたprocessingの項目は、所有を持つ会話が`--force`なしで削除でき、別の会話は削除できない。

    pyfltr: allow-comment
    """
    remote, host_a, _ = _clones(tmp_path, None, state="inbox")
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    capsys.readouterr()
    assert _atk(host_a, "stranger", monkeypatch, tmp_path, "rm") != 0
    assert "所有を持たないprocessingの項目を削除できません" in capsys.readouterr().err
    assert _remote_state(remote)[0]["state"] == "processing"
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "rm") == 0
    listed = git_repository.git_output(remote, "ls-tree", "-r", "--name-only", "main")
    assert _NAME not in listed


def test_agent_cannot_remove_processing_item_without_owner_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """所有の記録の無い処理中（旧版の着手）は、まだ処理中かを判定できないためエージェントは削除できない。

    pyfltr: allow-comment
    """
    remote, host_a, _ = _clones(tmp_path, None)
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "rm") != 0
    assert "所有を持たないprocessingの項目を削除できません" in capsys.readouterr().err
    assert _remote_state(remote)[0]["state"] == "processing"


def test_holder_loses_when_the_item_is_reclaimed_between_check_and_push(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, host_a, host_b = _clones(tmp_path, None, state="inbox")
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    before = git_repository.git_output(host_a, "rev-parse", "HEAD")
    reclaimed = _owner(host="elsewhere", session="session-b", id="b" * 32)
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


def test_orchestrator_start_through_the_supervisor_id_is_kept_as_a_process_loop_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """オーケストレーターの着手は委譲先の印を残してスーパーバイザーの会話IDで動くが、所有はprocess_loopで保つ。

    委譲先として記録すると、スーパーバイザーの会話IDはagents_serverの登録に無いため、次の照合で
    「登録から消えた」と戻され、引き継いだ直後の所有を失っていた（2026-12-10）。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.loop import orchestrator_identity

    for name in ("CODEX_THREAD_ID", "AGENT_TOOLKIT_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "orchestrator")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "supervisor")
    environ = orchestrator_identity.environment("supervisor")
    held = lease.acquire(_NOW, environ, lease.Context(supervisor_id=lambda: "supervisor", conversation_process=lambda _s: None))
    assert (held.kind, held.session) == (lease.Kind.PROCESS_LOOP, "supervisor")
    observer = dataclasses.replace(_observer(registry="missing", supervisor=("supervisor", True)), host=lease.host_name())
    verdict = lease.judge(held, now=_LATER, observer=observer)
    assert (verdict.action, verdict.status) == (_KEEP, _ALIVE)


def test_delegate_that_is_not_the_supervisor_is_still_a_delegate_owner() -> None:
    environ = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "lane", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}
    held = lease.acquire(_NOW, environ, lease.Context(supervisor_id=lambda: "supervisor", conversation_process=lambda _s: None))
    assert (held.kind, held.session) == (lease.Kind.DELEGATE, "lane")


def test_delegator_continues_across_rotated_orchestrator_under_running_supervisor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成条件2・3: 交代で停止したオーケストレーター起動のレーン担当はスーパーバイザー稼働中は継続し、
    スーパーバイザー交代後とprocess-loop外は終了としてinboxへ戻る。  pyfltr: allow-comment
    """
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    monkeypatch.setattr(lease.session_launchers, "registry_directory", lambda _root: reg_dir)
    (reg_dir / "lane-a.json").write_text(
        '{"launcher_session_id": "orch-old", "released_reason": "retention_expired"}\n', encoding="utf-8"
    )
    (reg_dir / "orch-old.json").write_text('{"launcher_session_id": "sup-1", "released_reason": "stopped"}\n', encoding="utf-8")
    (reg_dir / "sub-b.json").write_text(
        '{"launcher_session_id": "mid-stopped", "released_reason": "retention_expired"}\n', encoding="utf-8"
    )
    (reg_dir / "mid-stopped.json").write_text(
        '{"launcher_session_id": "parent-conv", "released_reason": "stopped"}\n', encoding="utf-8"
    )

    def _resolve(session_id: str, **_options: object) -> typing.Any:
        if session_id == "orch-old":
            return _STOPPED_RELEASE
        if session_id == "mid-stopped":
            return _STOPPED_RELEASE
        if session_id == "parent-conv":
            return _RUNNING
        return session_registry.SessionResolution(session_registry.Resolution.MISSING)

    monkeypatch.setattr(session_registry, "resolve", _resolve)

    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup-1", True))
    assert lease._delegator_continues("lane-a") is True  # noqa: SLF001
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup-1", False))
    assert lease._delegator_continues("lane-a") is None  # noqa: SLF001
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup-2", True))
    assert lease._delegator_continues("lane-a") is False  # noqa: SLF001
    assert lease._delegator_continues("sub-b") is False  # noqa: SLF001


def test_transfer_deferred_owners_protects_wi_after_lane_delegate_is_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成条件1: 延期adoptの所有移転はprocess-loop配下ではprocess_loopへ、外では統合を許可した会話へ移す。

    pyfltr: allow-comment
    """
    notes = tmp_path / "notes"
    entry = notes / "2026" / "12" / _NAME
    entry.parent.mkdir(parents=True)
    lane_owner = _owner(host=lease.host_name(), kind=lease.Kind.DELEGATE, session="lane-stopped")
    _write(notes, lane_owner)

    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    monkeypatch.setattr(lease.session_launchers, "registry_directory", lambda _root: reg_dir)
    (reg_dir / "orch-gen.json").write_text('{"launcher_session_id": "sup-1"}\n', encoding="utf-8")

    transferred = lease.transfer_deferred_owners(
        notes,
        [_NAME],
        now=_NOW,
        environ={
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "lane-stopped",
            "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
            "AGENT_TOOLKIT_OWNER_SESSION": "orch-gen",
        },
        context=lease.Context(supervisor_id=lambda: "sup-1", conversation_process=lambda _s: None),
    )
    assert transferred == (_NAME,)
    parsed = lease.parse_frontmatter(entry.read_text(encoding="utf-8"))
    assert parsed is not None
    new_holder = lease.holder_of(parsed[0])
    assert isinstance(new_holder, lease.Owner)
    assert (new_holder.kind, new_holder.session) == (lease.Kind.PROCESS_LOOP, "sup-1")
    observer = dataclasses.replace(_observer(registry="stopped", supervisor=("sup-1", True)), host=lease.host_name())
    verdict = lease.judge(new_holder, now=_LATER, observer=observer)
    assert (verdict.action, verdict.status) == (_KEEP, _ALIVE)

    notes_outside = tmp_path / "notes-outside"
    entry_outside = notes_outside / "2026" / "12" / _NAME
    entry_outside.parent.mkdir(parents=True)
    _write(notes_outside, lane_owner)
    transferred_outside = lease.transfer_deferred_owners(
        notes_outside,
        [_NAME],
        now=_NOW,
        environ={
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "lane-stopped",
            "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
            "AGENT_TOOLKIT_OWNER_SESSION": "interactive-parent",
        },
        context=lease.Context(supervisor_id=lambda: "sup-1", conversation_process=lambda _s: None),
    )
    assert transferred_outside == (_NAME,)
    parsed_outside = lease.parse_frontmatter(entry_outside.read_text(encoding="utf-8"))
    assert parsed_outside is not None
    outside_holder = lease.holder_of(parsed_outside[0])
    assert isinstance(outside_holder, lease.Owner)
    assert (outside_holder.kind, outside_holder.session) == (lease.Kind.CONVERSATION, "interactive-parent")


def test_lane_integrate_finalization_transfers_deferred_owner_and_survives_lane_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """完成条件1: lane_integrationの最終化経路で延期adoptの所有がprocess_loopへ移り、レーンstop後もprocessingを保つ。

    pyfltr: allow-comment
    """
    import json

    from agent_toolkit._testing import lane_support
    from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection

    repo, selected, record = lane_support._create(tmp_path, monkeypatch, capsys)  # noqa: SLF001
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    wi_name = "20261023-000000-001.md"
    notes = tmp_path / "notes"
    wi_path = notes / "2026" / "10" / wi_name
    lane_owner = _owner(host=lease.host_name(), kind=lease.Kind.DELEGATE, session="lane-worker")
    parsed_init = lease.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert parsed_init is not None
    init_data, init_body = parsed_init
    init_data[lease.KEY] = lane_owner.to_frontmatter()
    wi_path.write_text(lease.serialize_frontmatter(init_data, init_body), encoding="utf-8")

    head = git_repository.commit_all(worktree, f"延期成果\n\nWI: {wi_name}")
    wi_entry_files.append_observation_resume(notes, wi_name, head)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [{"name": wi_name, "commands": []}]}), encoding="utf-8")

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lane-worker")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "sup-live")
    monkeypatch.setattr("agent_toolkit._atk.wi.lease_owner._supervisor_id", lambda: "sup-live")

    code, result, stderr = lane_support._invoke(capsys, *_integration_args(record, repo, manifest, head))  # noqa: SLF001
    assert code == 0 and result["phase"] == "finalized", stderr
    assert result["results"]["deferred-owner-transfer"]["transferred"] == [wi_name]

    parsed_after = lease.parse_frontmatter(wi_path.read_text(encoding="utf-8"))
    assert parsed_after is not None
    after_holder = lease.holder_of(parsed_after[0])
    assert isinstance(after_holder, lease.Owner)
    assert (after_holder.kind, after_holder.session) == (lease.Kind.PROCESS_LOOP, "sup-live")
    observer = dataclasses.replace(_observer(registry="stopped", supervisor=("sup-live", True)), host=lease.host_name())
    verdict = lease.judge(after_holder, now=_LATER, observer=observer)
    assert (verdict.action, verdict.status) == (_KEEP, _ALIVE)


@pytest.mark.parametrize("attachment", [True, False])
def test_processless_conversation_timeout(tmp_path, monkeypatch, capsys, attachment):
    monkeypatch.setenv("GIT_COMMITTER_DATE", _NOW.isoformat())
    remote, host_a, _ = _clones(tmp_path, _owner(host=lease.host_name(), process=None))
    lease.remember(host_a, [_NAME], "a" * 32, {"CLAUDE_CODE_SESSION_ID": "session-a"})
    updated = _NOW + datetime.timedelta(hours=1)
    monkeypatch.setenv("GIT_COMMITTER_DATE", updated.isoformat())
    if attachment:
        path = host_a / "attachments" / pathlib.Path(_NAME).stem / "note.md"
        path.parent.mkdir(parents=True)
    else:
        path = host_a / "2026" / "12" / _NAME
    with path.open("a", encoding="utf-8") as stream:
        stream.write("進捗\n")
    git_repository.commit_all(host_a, "chore: update")
    git_repository.run_git(host_a, "push", "--quiet")
    cutoff = updated + datetime.timedelta(hours=24)
    assert not lease.plan(host_a, now=cutoff - datetime.timedelta(seconds=1), observer=_local_observer())
    assert not lease.plan(host_a, now=cutoff, observer=dataclasses.replace(_observer(), host="remote"))
    result = lease.reconcile(host_a, now=cutoff, observer=_local_observer())
    assert result and result.released and _remote_state(remote)[0]["state"] == "inbox"
    assert "最後の更新から24時間" in _remote_history(remote)
    capsys.readouterr()
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "reject", "--note", "古い担当の結果") != 0
    _assert_guidance_order(capsys.readouterr().err)
    body = tmp_path / "body.md"
    body.write_text("# 表題\n\n新しい本文。\n", encoding="utf-8")
    edit = ("edit", "--body-file", str(body))
    entry = host_a / "2026" / "12" / _NAME
    before = entry.read_bytes()
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, *edit) != 0
    _assert_guidance_order(capsys.readouterr().err)
    assert entry.read_bytes() == before
    assert _atk(host_a, "session-b", monkeypatch, tmp_path, *edit) == 0
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "edit", "--append", "--body-file", str(body)) == 0
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, "start-processing") == 0
    assert _atk(host_a, "session-a", monkeypatch, tmp_path, *edit) == 0


@pytest.mark.parametrize("kind", [lease.Kind.DELEGATE, lease.Kind.PROCESS_LOOP, lease.Kind.CONVERSATION])
@pytest.mark.parametrize(
    ("owner_place", "released"),
    [
        ({"user": "eco", "system": "Linux"}, False),
        ({"user": "aki", "system": "Windows"}, False),
        ({"user": "aki", "system": "Linux"}, True),
        ({}, True),
    ],
    ids=["other-user", "other-system", "same-place", "previous-version"],
)
def test_the_same_host_name_with_another_user_or_system_is_another_place(
    kind: lease.Kind, owner_place: dict[str, str], released: bool
) -> None:
    """登録簿を共有しない別のOSユーザー・OSの所有は、手元の登録に無くても戻さない。  pyfltr: allow-comment"""
    observer = dataclasses.replace(
        _observer(registry="missing", supervisor=("sup-2", True), alive=False), user="aki", system="Linux"
    )
    verdict = lease.judge(_owner(kind=kind, session="gone", **owner_place), now=_NOW, observer=observer)
    expected = (_RELEASE, _ENDED) if released else (_KEEP, _OTHER)
    assert (verdict.action, verdict.status) == expected
    if kind is lease.Kind.CONVERSATION:
        expired = lease.judge(
            _owner(process=None, **owner_place), now=_NOW + datetime.timedelta(hours=24), observer=observer, updated=_NOW
        )
        assert (expired.action, expired.status) == expected


def test_the_acquired_place_survives_the_frontmatter() -> None:
    owner = lease.acquire(_NOW, {})
    here = place.current()
    assert owner.place == here and here.user and here.system
    assert lease.Owner.parse(owner.to_frontmatter()) == owner


@pytest.mark.parametrize(
    ("extra", "waiting"),
    [
        ({}, True),
        ({"reflection": Reflection("a" * 40, "2026-12-01T00:00:00+09:00", "反映済み")}, False),
        ({"resume": "reimplement"}, False),
    ],
)
def test_released_observation_waits_until_trigger(tmp_path: pathlib.Path, extra: dict[str, typing.Any], waiting: bool) -> None:
    from agent_toolkit._atk.wi.readiness import calculate_readiness

    _, host, _ = _clones(tmp_path, _ended(), body="\n# 要求\n")
    path = next(host.glob(f"20*/*/{_NAME}"))
    recorded = wi_entry_files.with_observation(
        path.read_text(encoding="utf-8"), **{"deadline": "2099-01-01T00:00:00+09:00", **extra}
    )
    path.write_text(recorded, encoding="utf-8")
    git_repository.commit_all(host, "再開記録")
    result = lease.reconcile(host, now=_NOW, observer=_local_observer())
    assert result and result.released
    ready = calculate_readiness(host, None, now=_NOW)
    assert calculate_readiness(host, None, now=_NOW.replace(year=2099)).actionable_count == 1
    assert (_NAME in ready.cooldown_pending) is waiting
    assert ready.actionable_count == int(not waiting)
