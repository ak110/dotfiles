import datetime
import json
import os
import pathlib
import subprocess
import uuid
from collections.abc import Mapping

import pytest

from agent_toolkit._atk import lane_cleanup
from agent_toolkit._atk.wi import listing
from agent_toolkit._common import session_state
from agent_toolkit._common.delegated_session import OWNER_SESSION_ENV
from agent_toolkit._hooks import notice as notice_module
from agent_toolkit._hooks import progress_self_check
from agent_toolkit._testing import fork_runner as _fork_runner
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "hook.py"
_INTERVAL = progress_self_check.SELF_CHECK_INTERVAL_SECONDS
_OPENING = f'<atk-auto source="{progress_self_check.SOURCE}" kind="warn">'


def _entries(session_id: str) -> dict:
    return session_state.read_state(session_id).get(progress_self_check.STATE_KEY, {})


def _seed(session_id: str, agent_id: str, *, started_at: float, last_notified_at: float) -> None:
    def _mutate(state: dict) -> dict:
        entries = dict(state.get(progress_self_check.STATE_KEY, {}))
        entries[agent_id] = {"started_at": started_at, "last_notified_at": last_notified_at}
        state[progress_self_check.STATE_KEY] = entries
        return state

    assert session_state.update_state(session_id, _mutate)


def _session_id() -> str:
    return f"self-check-{uuid.uuid4().hex}"


_FAILING = "a_test.py::test_a"
_ANSWERED_NOTICE = "回答が届いたのに、まだ着手していないUWIがある: 20261123-145959-001.md。"


@pytest.fixture(autouse=True)
def _main_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)


@pytest.fixture
def pending_uwi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_self_check, "answered_wi_notice", lambda _sid: _ANSWERED_NOTICE)


def _transcript(path: pathlib.Path, outputs: list[tuple[float, str]]) -> str:
    rows = [
        {
            "type": "user",
            "timestamp": datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat(),
            "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{index}", "content": text}]},
        }
        for index, (stamp, text) in enumerate(outputs)
    ]
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def _failed_run(seconds: float, test: str = _FAILING) -> str:
    return f"FAILED {test} - AssertionError\n===== 1 failed, 2 passed in {seconds}s ====="


def test_first_observation_records_start_without_notice() -> None:
    sid = _session_id()
    assert progress_self_check.claim_notice({"session_id": sid}, now=1000.0) is None
    assert _entries(sid) == {"main": {"started_at": 1000.0, "last_notified_at": 1000.0}}


def test_clean_conversation_stays_silent_and_is_checked_once_per_interval(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    sid = _session_id()
    path = _transcript(tmp_path / f"{sid}.jsonl", [(1500.0, "3 passed in 1.0s")])
    payload = {"session_id": sid, "transcript_path": path}
    checks = []
    original = progress_self_check.answered_wi_notice
    monkeypatch.setattr(
        progress_self_check, "answered_wi_notice", lambda session: (checks.append(session), original(session))[1]
    )
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    for offset in (_INTERVAL - 1, _INTERVAL, _INTERVAL + 1, 2 * _INTERVAL - 1, 2 * _INTERVAL):
        assert progress_self_check.claim_notice(payload, now=1000.0 + offset) is None
    assert checks == [sid, sid]
    assert _entries(sid)["main"] == {"started_at": 1000.0, "last_notified_at": 1000.0 + 2 * _INTERVAL}


def test_repeated_test_failures_do_not_trigger_progress_notice(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    sid = _session_id()
    path = _transcript(tmp_path / f"{sid}.jsonl", [(1100.0 + n, _failed_run(n)) for n in (1, 2, 3)])
    payload = {"session_id": sid, "transcript_path": path}
    _seed(sid, "main", started_at=1000.0, last_notified_at=1000.0)
    assert progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL) is None
    assert _entries(sid)["main"]["last_notified_at"] == 1000.0 + _INTERVAL


@pytest.mark.parametrize("mode", ["mixed", "empty", "failure", "delegated"])
def test_orphan_worktrees_are_named_until_the_list_changes(
    mode: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    if mode == "delegated":
        monkeypatch.setenv(OWNER_SESSION_ENV, "test-owner")
    monkeypatch.setattr(lane_cleanup, "repository_at", lambda _path: tmp_path)
    own, done, others, old, recent = (str(tmp_path / name) for name in ("own", "done", "others", "old", "recent"))
    rows: list[dict[str, object]] = [
        {"worktree": own, "removable": False, "reason": "呼出元", "age_seconds": 86401},
        {"worktree": done, "removable": True, "reason": None, "age_seconds": 30, "origin": "agent"},
        {"worktree": others, "removable": True, "reason": None, "age_seconds": 30, "origin": "unknown"},
        {"worktree": old, "removable": False, "reason": "未追跡あり", "age_seconds": 86401},
        {"worktree": recent, "removable": False, "reason": "未追跡あり", "age_seconds": 86400},
    ]
    scanned = []

    def scan(_repo, _registered, **_kwargs):
        scanned.append(mode)
        if mode == "failure":
            raise ValueError("Gitの一覧エラー")
        return [] if mode == "empty" else list(rows)

    monkeypatch.setattr(lane_cleanup, "classify_orphans", scan)
    payload = {"session_id": _session_id(), "cwd": own}
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    assert not scanned
    notice = progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL)
    assert scanned == ([] if mode == "delegated" else [mode])
    if mode in {"empty", "delegated"}:
        assert notice is None
        return
    assert notice is not None and "atk lane delete --list --repo <統合先worktree>" in notice
    if mode == "failure":
        assert "一覧を取得できない" in notice and "Gitの一覧エラー" in notice
        return
    assert f"`{done}`" in notice and f"`{old}`" in notice
    assert own not in notice and others not in notice and recent not in notice
    notice_module.record_delivery(notice)
    assert progress_self_check.claim_notice(payload, now=1000.0 + 2 * _INTERVAL) is None
    rows[4]["age_seconds"] = 86401
    changed = progress_self_check.claim_notice(payload, now=1000.0 + 3 * _INTERVAL)
    assert changed is not None and recent in changed
    notice_module.record_delivery(changed)
    progress_self_check.reset_notice(payload["session_id"], "main")
    restored = progress_self_check.claim_notice(payload, now=1000.0 + 4 * _INTERVAL)
    assert restored is not None and recent in restored
    notice_module.record_delivery(restored)
    rows.clear()
    assert progress_self_check.claim_notice(payload, now=1000.0 + 5 * _INTERVAL) is None


@pytest.mark.usefixtures("pending_uwi")
def test_render_failure_releases_reservation_so_next_hook_can_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _session_id()
    payload = {"session_id": sid}
    _seed(sid, "main", started_at=1.0, last_notified_at=1.0)
    due = 1.0 + _INTERVAL

    def fail(*_args: object) -> str:
        raise RuntimeError("描画失敗")

    with monkeypatch.context() as patch:
        patch.setattr(progress_self_check, "_render_notice", fail)
        with pytest.raises(RuntimeError, match="描画失敗"):
            progress_self_check.claim_notice(payload, now=due)

    assert _entries(sid)["main"] == {"started_at": 1.0, "last_notified_at": 1.0}
    assert progress_self_check.claim_notice(payload, now=due + 1)


@pytest.mark.parametrize("old_checked", [True, False])
def test_expired_progress_reservation_cannot_change_new_reservation(monkeypatch, old_checked: bool) -> None:
    sid = _session_id()
    payload = {"session_id": sid}
    _seed(sid, "main", started_at=1.0, last_notified_at=1.0)
    old_at = 1.0 + _INTERVAL
    monkeypatch.setattr(progress_self_check, "_render_notice", lambda _payload, _sid, _agent, when, *_: str(when))
    old_text = progress_self_check.claim_notice(payload, now=old_at)
    assert old_text
    old = _entries(sid)["main"]["reservation"]
    assert progress_self_check.claim_notice(payload, now=old_at + 1) is None

    new_at = old_at + progress_self_check._RESERVATION_SECONDS
    new_text = progress_self_check.claim_notice(payload, now=new_at)
    assert new_text
    held = _entries(sid)["main"]
    assert held["reservation"] != old
    progress_self_check.finish_notice(sid, "main", old, checked=old_checked)
    assert _entries(sid)["main"] == held
    notice_module.record_delivery(new_text)
    assert _entries(sid)["main"] == {"started_at": 1.0, "last_notified_at": new_at}


@pytest.mark.usefixtures("pending_uwi")
def test_parallel_claim_of_the_same_subject_is_suppressed() -> None:
    sid = _session_id()
    _seed(sid, "main", started_at=0.0, last_notified_at=0.0)
    first = progress_self_check.claim_notice({"session_id": sid}, now=float(_INTERVAL))
    assert first is not None
    assert progress_self_check.claim_notice({"session_id": sid}, now=float(_INTERVAL) + 1) is None

    later = float(2 * _INTERVAL)
    assert progress_self_check.claim_notice({"session_id": sid}, now=later) is not None


@pytest.mark.parametrize(
    ("role", "payload_extra", "env_pair"),
    [
        ("subagent", {"agent_id": "sub-1"}, None),
        ("delegated-owner", {}, (OWNER_SESSION_ENV, "test-owner")),
        ("delegated-flag", {}, ("AGENT_TOOLKIT_DELEGATED_SESSION", "1")),
    ],
)
def test_subagent_and_delegated_sessions_skip_state_recording(
    role: str, payload_extra: dict[str, str], env_pair: tuple[str, str] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if env_pair is not None:
        monkeypatch.setenv(*env_pair)
    calls: list[str] = []
    monkeypatch.setattr(progress_self_check, "answered_wi_notice", lambda sid: (calls.append(sid), _ANSWERED_NOTICE)[1])
    sid = _session_id()
    payload = {"session_id": sid, **payload_extra}
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    assert progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL) is None
    assert _entries(sid) == {}
    assert calls == []


@pytest.mark.parametrize("payload", [{}, {"session_id": ""}, {"session_id": 1}])
def test_payload_without_session_is_ignored(payload: dict) -> None:
    assert progress_self_check.claim_notice(payload) is None


def test_broken_entry_is_reinitialized_without_notice() -> None:
    sid = _session_id()
    assert session_state.update_state(sid, lambda state: {**state, progress_self_check.STATE_KEY: {"main": "broken"}})
    assert progress_self_check.claim_notice({"session_id": sid}, now=5000.0) is None
    assert _entries(sid)["main"] == {"started_at": 5000.0, "last_notified_at": 5000.0}


def _run_hook(subcommand: str, payload: dict) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("AGENT_TOOLKIT_DELEGATED_SESSION", None)
    env.pop(OWNER_SESSION_ENV, None)
    return _fork_runner.run_script(_SCRIPT, argv=(subcommand,), input=json.dumps(payload, ensure_ascii=False), env=env)


def _additional_context(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stderr

    assert "Traceback" not in result.stderr, result.stderr
    if not result.stdout:
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")


_POSTTOOLUSE_PAYLOAD = {
    "hook_event_name": "PostToolUse",
    "tool_name": "Read",
    "tool_input": {"file_path": "/nonexistent/progress-self-check.txt"},
    "tool_response": {},
}


@pytest.mark.parametrize(
    ("subcommand", "payload"),
    [
        ("posttooluse", _POSTTOOLUSE_PAYLOAD),
        (
            "user_prompt_submit",
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "<task-notification>\n<status>completed</status>\n</task-notification>",
            },
        ),
    ],
    ids=["posttooluse", "task-notification"],
)
def test_hooks_attach_notice_only_after_interval(subcommand: str, payload: dict, tmp_path: pathlib.Path) -> None:
    sid = _session_id()
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, env=git_env, check=True)
    orphan = repo / ".claude" / "worktrees" / "process-wi-lane-01"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "orphan-lane", str(orphan)], cwd=repo, env=git_env, check=True)
    payload = {**payload, "cwd": str(repo)}
    first = _additional_context(_run_hook(subcommand, {**payload, "session_id": sid}))
    assert _OPENING not in first
    assert set(_entries(sid)) == {"main"}

    started_at = _entries(sid)["main"]["started_at"]
    _seed(sid, "main", started_at=started_at - 2 * _INTERVAL, last_notified_at=started_at - _INTERVAL)
    second = _additional_context(_run_hook(subcommand, {**payload, "session_id": sid}))
    assert second.count(_OPENING) == 1

    third = _additional_context(_run_hook(subcommand, {**payload, "session_id": sid}))
    assert _OPENING not in third
    assert _entries(sid)["main"]["last_notified_at"] >= started_at


def _in_process(subcommand: str, payload: dict) -> str:
    result = _run_hook_in_process(subcommand, payload)
    assert result.returncode == 0, result.stderr
    if not result.stdout:
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")


@pytest.mark.usefixtures("pending_uwi")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "模擬時刻の11イベントを公開User/Postへ順に渡し、3周期でユーザー発話による延期が無いことを確認する（Linux限定再確認のCPU"
        "合計最大0.848秒）。"
    ),
)
def test_mixed_event_sequence_keeps_the_period_across_cycles(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _session_id()
    clock = {"now": 10_000.0}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    events: list[tuple[str, Mapping[str, object]]] = [
        ("user_prompt_submit", {"hook_event_name": "UserPromptSubmit", "prompt": "進めて"}),
        ("posttooluse", _POSTTOOLUSE_PAYLOAD),
        (
            "user_prompt_submit",
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "<task-notification>\n<status>completed</status>\n</task-notification>",
            },
        ),
    ]
    notified: list[float] = []
    step = 0
    while clock["now"] <= 10_000.0 + 3 * _INTERVAL + 600:
        subcommand, payload = events[step % len(events)]
        if _OPENING in _in_process(subcommand, {**payload, "session_id": sid}):
            notified.append(clock["now"])
        step += 1
        clock["now"] += 10 * 60

    assert notified == [10_000.0 + cycle * _INTERVAL for cycle in range(1, 4)]


@pytest.mark.usefixtures("pending_uwi")
def test_two_wait_returns_notify_just_before_the_normal_due_time(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _session_id()
    clock = {"now": 10_000.0}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    _seed(sid, "main", started_at=clock["now"], last_notified_at=clock["now"])
    wait_return = {"session_id": sid, "prompt": "<task-notification>\n<status>completed</status>\n</task-notification>"}
    for _ in range(2):
        clock["now"] += _INTERVAL - 1
        assert _OPENING not in _in_process("user_prompt_submit", {"session_id": sid, "prompt": "状況は？"})
        assert _OPENING not in _in_process("posttooluse", {**_POSTTOOLUSE_PAYLOAD, "session_id": sid})
        assert _in_process("user_prompt_submit", wait_return).count(_OPENING) == 1
        assert _entries(sid)["main"]["last_notified_at"] == clock["now"]


def test_manually_selected_main_repeats_answered_uwi_until_processing(monkeypatch):
    sid = _session_id()
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    session_state.update_state(sid, lambda state: {**state, session_state.PROCESS_WI_STATE_KEY: True})
    names = tuple(f"20261123-145959-{index:03}.md" for index in range(1, 9))
    answered = names
    monkeypatch.setattr(listing, "newly_answered_uwis", lambda *_args: answered)
    payload = {"session_id": sid}
    assert progress_self_check.claim_notice(payload, now=1) is None
    for now in (1801, 3601):
        notice = progress_self_check.claim_notice(payload, now=now)
        assert notice is not None and all(name in notice for name in names)
        notice_module.record_delivery(notice)
    answered = ()
    assert progress_self_check.claim_notice(payload, now=5401) is None
