"""agent-toolkit/agent_toolkit/_hooks/progress_self_check.py のテスト。

通知の要否と状態の更新を判定関数で確かめ、PostToolUseとUserPromptSubmitの両フックが
判定の結果を`additionalContext`へ載せることをhook.pyのサブコマンド経由で確かめる。
"""

import json
import os
import pathlib
import subprocess
import time
import uuid
from collections.abc import Mapping
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_findings
from agent_toolkit._atk import config, lane_cleanup, managed_temp
from agent_toolkit._atk.wi import listing
from agent_toolkit._atk.wi.formatters import NewWorkItem
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot
from agent_toolkit._common import session_state
from agent_toolkit._common.delegated_session import OWNER_SESSION_ENV
from agent_toolkit._hooks import notice as notice_module
from agent_toolkit._hooks import progress_self_check
from agent_toolkit._testing import fork_runner as _fork_runner
from agent_toolkit._testing.output_policy_support import assert_output_policy
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "hook.py"
_INTERVAL = progress_self_check.SELF_CHECK_INTERVAL_SECONDS
_OPENING = f'<atk-auto source="{progress_self_check.SOURCE}" kind="notice">'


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


@pytest.mark.parametrize(
    ("reflected", "assigned", "waiting", "at", "expected"),
    [
        (True, False, False, 1.0, "action"),
        (True, False, False, 2.0, "clear"),
        (True, True, False, 1.0, "clear"),
        (True, False, True, 1.0, "waiting"),
        (False, False, False, 1.0, "waiting"),
        (None, True, False, 1.0, "unknown"),
        (True, None, False, 1.0, "unknown"),
        (True, False, None, 1.0, "unknown"),
        (True, False, False, None, "unknown"),
        (True, False, False, 1802.0, "unknown"),
    ],
)
def test_observation_requires_delivery_owner_wait_and_elapsed_evidence(reflected, assigned, waiting, at, expected):
    assert (
        progress_self_check.observation_status(
            reflected=reflected, assigned=assigned, waiting=waiting, available_since=at, now=1801.0
        )
        == expected
    )


@pytest.mark.parametrize(
    ("selected", "started", "waiting", "at", "expected"),
    [
        (True, False, False, 1.0, "action"),
        (True, False, False, 2.0, "clear"),
        (False, False, False, 1.0, "clear"),
        (True, True, False, None, "clear"),
        (True, False, True, None, "waiting"),
        (True, None, False, 1.0, "unknown"),
        (True, False, False, None, "unknown"),
    ],
)
def test_start_needs_per_wi_start_and_readiness_evidence(selected, started, waiting, at, expected):
    assert (
        progress_self_check.start_status(selected=selected, started=started, waiting=waiting, ready_since=at, now=1801.0)
        == expected
    )


@pytest.mark.parametrize(
    ("count", "assigned", "expected"),
    [(1, False, "action"), (1, True, "clear"), (1, None, "unknown"), (None, True, "unknown"), (0, None, "clear")],
)
def test_repository_assignment_distinguishes_zero_and_unconfirmed(count, assigned, expected):
    assert progress_self_check.assignment_status(processable_count=count, assigned=assigned) == expected


def test_first_observation_records_start_without_notice() -> None:
    sid = _session_id()
    assert progress_self_check.claim_notice({"session_id": sid}, now=1000.0) is None
    assert _entries(sid) == {"main": {"started_at": 1000.0, "last_notified_at": 1000.0}}


def test_wait_return_absorbs_one_minute_before_the_interval() -> None:
    sid = _session_id()
    payload = {"session_id": sid}
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    early = 1000.0 + _INTERVAL - 1
    assert progress_self_check.claim_notice(payload, now=early) is None
    assert progress_self_check.claim_notice(payload, now=early, wait_return=True) is not None


@pytest.mark.parametrize("mode", ["mixed", "empty", "failure", "delegated"])
def test_orphan_candidates_are_read_only_when_main_notice_is_due(
    mode: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    if mode == "delegated":
        monkeypatch.setenv(OWNER_SESSION_ENV, "test-owner")
    monkeypatch.setattr(lane_cleanup, "repository_at", lambda _path: tmp_path)
    scanned = []

    def scan(_repo, _registered, **_kwargs):
        scanned.append(mode)
        if mode == "failure":
            raise ValueError("Gitの一覧エラー")
        if mode == "mixed":
            return [
                {"worktree": "統合済み", "removable": True, "reason": None, "age_seconds": 30},
                {"worktree": "古い変更", "removable": False, "reason": "未追跡あり", "age_seconds": 86401},
                {"worktree": "最近の変更", "removable": False, "reason": "未追跡あり", "age_seconds": 86400},
            ]
        return []

    monkeypatch.setattr(lane_cleanup, "classify_orphans", scan)
    payload = {"session_id": _session_id(), "cwd": str(tmp_path)}
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    assert not scanned
    notice = progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL)
    assert notice and "完成条件の根拠と残工程" in notice
    assert scanned == ([] if mode == "delegated" else [mode])
    if mode == "mixed":
        assert "回収可能な登録外worktree 1件。" in notice
        assert "保持候補 1件。" in notice
        assert "古い変更" not in notice and "最近の変更" not in notice
        assert "atk lane delete --list --repo <統合先worktree>" in notice
    elif mode == "failure":
        assert "登録外worktreeの一覧を取得できない" in notice and "Gitの一覧エラー" in notice
        assert "atk lane delete --list --repo <統合先worktree>" in notice
    else:
        assert "登録外worktree" not in notice


def test_notice_waits_for_interval_and_fires_once() -> None:
    sid = _session_id()
    payload = {"session_id": sid}
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    assert progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL - 1) is None
    assert _entries(sid)["main"]["last_notified_at"] == 1000.0

    notice = progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL)
    assert notice is not None and notice.startswith(_OPENING)

    assert "完成条件の根拠と残工程" in notice
    assert "完了見込み" not in notice
    assert "git -C" not in notice
    assert "`agent-toolkit:report-to-user/references/progress-reporting.md`「進捗点検」" in notice
    assert "cat --" not in notice and "Get-Content" not in notice

    assert _entries(sid)["main"]["last_notified_at"] == 1000.0
    notice_module.record_delivery(notice)
    assert _entries(sid)["main"]["last_notified_at"] == 1000.0 + _INTERVAL

    assert progress_self_check.claim_notice(payload, now=1000.0 + _INTERVAL + 60) is None
    assert _entries(sid)["main"]["last_notified_at"] == 1000.0 + _INTERVAL
    assert progress_self_check.claim_notice(payload, now=1000.0 + 2 * _INTERVAL) is None
    assert _entries(sid)["main"]["last_checked_at"] == 1000.0 + 2 * _INTERVAL


@pytest.mark.parametrize("old_delivered", [True, False])
def test_expired_progress_reservation_cannot_change_new_reservation(monkeypatch, old_delivered: bool) -> None:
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
    progress_self_check.finish_notice(sid, "main", old, delivered=old_delivered)
    assert _entries(sid)["main"] == held
    notice_module.record_delivery(new_text)
    assert _entries(sid)["main"] == {"started_at": 1.0, "last_notified_at": new_at}


def test_progress_recheck_distinguishes_transfer_receipt_wait_and_lost_evidence(tmp_path, monkeypatch) -> None:
    target = "github.com/example/first"
    previous = "11111111-2222-4333-8444-555555555555"
    successor = "11111111-2222-4333-8444-666666666666"
    wi = "20261123-144500-001.md"
    contract = tmp_path / "work-contract.md"
    decision = {"対象": target, "WI": wi, "旧担当": previous, "新担当": successor}

    def save(extra: dict) -> None:
        line = json.dumps({**decision, **extra}, ensure_ascii=False)
        contract.write_text(f"# 巡回\n\n## 完遂事項\n\n- 移管: {line}\n", encoding="utf-8")

    save({})
    assigned = progress_evidence.Assignments(complete=True, live_sessions=frozenset({previous}))
    scope = frozenset({target, "github.com/example/other"})
    session = _session_id()
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", session)
    registered = tuple(config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git") for repo in sorted(scope))
    snapshot = ProgressWiSnapshot((), (), registered)
    observed = []

    def observe(*_args, **_kwargs):
        observed.append(session)
        return snapshot

    monkeypatch.setattr("agent_toolkit._atk.wi.listing.progress_wi_snapshot", observe)
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args: assigned)
    monkeypatch.setattr(managed_temp, "find_session_temp", lambda sid: tmp_path if sid == session else None)
    payload = {"session_id": session}

    def recheck(at: float = 1000.0) -> tuple[str, ...]:
        return progress_findings.transfers(tmp_path, assigned, scope, at)

    (first,) = recheck()
    assert f"{target} {wi}" in first and "未実行" in first
    assert progress_self_check.claim_notice(payload, now=1000.0) is None
    first_due = 1000.0 + _INTERVAL
    notice = progress_self_check.claim_notice(payload, now=first_due)
    assert notice and "[transfer]" in notice and wi in notice
    assert progress_self_check.claim_notice(payload, now=first_due) is None
    assert observed == [session]

    save({"再確認時刻": "1970-01-01T00:20:00Z", "待機理由": "旧担当が実行中"})
    (waiting,) = recheck()
    assert "待機中" in waiting and "旧担当が実行中" in waiting
    assert recheck() == (waiting,)
    assert "未実行" in recheck(1200.0)[0]

    assigned.live_sessions = frozenset({successor})
    assigned.terminal_sessions.add(previous)
    assert "起動受付のみ・実受領未確認" in recheck(1200.0)[0]
    assigned.receipts.add((successor, target, wi))
    assert not recheck(1201.0)
    next_notice = progress_self_check.claim_notice(payload, now=first_due + _INTERVAL)
    assert next_notice and "[transfer]" not in next_notice
    assert observed == [session, session]
    assigned.receipts.clear()
    assigned.live_sessions = None
    assert "根拠未確認" in recheck(1202.0)[0]
    save({"対象": "github.com/example/not-registered"})
    assert "対象・担当の対応を確かめる" in recheck(1202.0)[0]


_SEND_TOOL = "mcp__plugin_agent-toolkit_agents_server__send_to_user"


def _due_notice(sid: str, *, agent: str | None = None) -> str:
    now = time.time()
    payload = {"session_id": sid, **({"agent_id": agent} if agent else {})}
    _seed(sid, agent or "main", started_at=now - 2 * _INTERVAL, last_notified_at=now - _INTERVAL - 1)
    generated = progress_self_check.claim_notice(payload, now=now)
    assert generated is not None
    return generated


def _report_hook(subcommand: str, payload: dict) -> dict:
    result = _run_hook_in_process(subcommand, payload)
    assert result.returncode in (0, 2), result.stderr
    return json.loads(result.stdout) if result.stdout else {}


@pytest.mark.parametrize(
    ("delegated", "agent", "content", "warns"),
    [
        (False, None, ("長" * 4001).encode(), True),
        (False, None, ("長" * 4000 + "\n").encode(), False),
        (True, None, ("長" * 4001).encode(), True),
        (True, None, b"short", False),
        (True, None, None, False),
        (True, None, b"\xff", False),
        (False, "built-in", ("長" * 4001).encode(), False),
    ],
    ids=["main-long", "main-limit", "own-long", "own-short", "missing", "unreadable", "shared-main-contract"],
)
def test_progress_notice_checks_records_and_warns_only_about_owned_long_contract(
    tmp_path, monkeypatch, delegated, agent, content, warns
):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    if delegated:
        monkeypatch.setenv(OWNER_SESSION_ENV, "test-owner")
    contract = progress_self_check.work_contract
    whole = tmp_path / "work-contract.md"
    own = tmp_path / "work-contract-own" / "work-contract.md" if delegated else whole
    if delegated:
        own.parent.mkdir()
        whole.write_text("親" * 4100, encoding="utf-8")
        prompt = f'起動本文\n\n<atk-auto source="agents-server" kind="own-work-contract">\n自身の作業契約: {own}\n</atk-auto>'
        info = SimpleNamespace(launch_info=SimpleNamespace(prompt=prompt))
        monkeypatch.setattr(
            contract.session_registry, "resolve", lambda _sid: SimpleNamespace(resume_info=info, handoff_info=None)
        )
        monkeypatch.setattr(managed_temp, "temp_root_path", lambda: tmp_path)
    if content is not None:
        own.write_bytes(content)
    monkeypatch.setattr(managed_temp, "find_session_temp", lambda _sid: tmp_path)
    reads = []
    read_text = pathlib.Path.read_text

    def record_read(path, *args, **kwargs):
        if path in (own, whole):
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", record_read)
    notice = _due_notice(_session_id(), agent=agent)
    assert "繰り返し読む作業記録の重複" in notice
    assert ("作業契約が4000文字を超えています" in notice) == warns
    assert (str(own) in notice) == warns
    assert "長" * 50 not in notice
    if delegated:
        assert str(whole) not in notice
    assert reads == ([] if agent else [own])
    if content is not None:
        assert own.read_bytes() == content


@pytest.mark.parametrize("tool", [_SEND_TOOL, "mcp__agent-toolkit__send_to_user"])
def test_received_check_notice_does_not_block_a_report_without_time_estimate(tool: str) -> None:
    sid = _session_id()
    notice_module.record_delivery(_due_notice(sid))
    payload = {
        "session_id": sid,
        "tool_name": tool,
        "hook_event_name": "PreToolUse",
        "tool_input": {"message": "対象試験が終了0。公開後のCIは未確認。"},
    }

    response = _report_hook("pretooluse", payload)
    assert response.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_in_process_subagent_notice_does_not_require_user_report() -> None:
    generated = _due_notice(_session_id(), agent="subagent-1")
    assert "委譲元の判断が必要な差は直上へ通知" in generated
    assert "引き継ぎ記録" not in generated
    assert "完了見込み" not in generated


def test_parallel_claim_of_the_same_subject_is_suppressed() -> None:
    sid = _session_id()
    _seed(sid, "main", started_at=0.0, last_notified_at=0.0)
    _seed(sid, "sub-1", started_at=0.0, last_notified_at=0.0)
    first = progress_self_check.claim_notice({"session_id": sid}, now=float(_INTERVAL))
    assert first is not None
    assert progress_self_check.claim_notice({"session_id": sid}, now=float(_INTERVAL) + 1) is None
    assert progress_self_check.claim_notice({"session_id": sid, "agent_id": "sub-1"}, now=float(_INTERVAL) + 1) is not None

    later = float(2 * _INTERVAL)
    assert progress_self_check.claim_notice({"session_id": sid}, now=later) is not None


@pytest.mark.parametrize(
    ("elapsed_seconds", "expected"),
    [(45 * 60, "45分"), (2 * 3600, "2時間"), (13 * 3600 + 5 * 60, "13時間5分")],
)
def test_notice_reports_elapsed_time_since_session_start(elapsed_seconds: int, expected: str) -> None:
    sid = _session_id()
    now = 100000.0
    _seed(sid, "main", started_at=now - elapsed_seconds, last_notified_at=now - _INTERVAL)
    notice = progress_self_check.claim_notice({"session_id": sid}, now=now)
    assert notice is not None and f"この主体の初回観測から{expected}たった。" in notice
    assert "前回の通知から30分たった" in notice
    assert "+00:00" not in notice


def test_agents_in_same_session_have_independent_timers() -> None:
    sid = _session_id()
    _seed(sid, "main", started_at=0.0, last_notified_at=0.0)
    now = float(_INTERVAL * 2)
    assert progress_self_check.claim_notice({"session_id": sid, "agent_id": "sub-1"}, now=now) is None
    assert progress_self_check.claim_notice({"session_id": sid}, now=now) is not None
    assert _entries(sid)["sub-1"] == {"started_at": now, "last_notified_at": now}


@pytest.mark.parametrize("now", [86399.0, 86400.0])
def test_notice_reports_elapsed_time_across_midnight(now: float) -> None:
    sid = _session_id()
    _seed(sid, "main", started_at=now - _INTERVAL, last_notified_at=now - _INTERVAL)
    notice = progress_self_check.claim_notice({"session_id": sid}, now=now)
    assert notice is not None and "初回観測から30分" in notice
    assert "前回の通知から" not in notice and "+00:00" not in notice


def test_notice_does_not_report_negative_elapsed_after_clock_disagreement() -> None:
    sid = _session_id()
    _seed(sid, "main", started_at=100000.0, last_notified_at=1000.0)
    notice = progress_self_check.claim_notice({"session_id": sid}, now=2800.0)
    assert notice is not None and "経過時間は不明" in notice
    assert "-1620分" not in notice
    assert _entries(sid)["main"]["started_at"] == 100000.0


@pytest.mark.parametrize("payload", [{}, {"session_id": ""}, {"session_id": 1}])
def test_payload_without_session_is_ignored(payload: dict) -> None:
    assert progress_self_check.claim_notice(payload) is None


def test_broken_entry_is_reinitialized_without_notice() -> None:
    sid = _session_id()
    assert session_state.update_state(sid, lambda state: {**state, progress_self_check.STATE_KEY: {"main": "broken"}})
    assert progress_self_check.claim_notice({"session_id": sid}, now=5000.0) is None
    assert _entries(sid)["main"] == {"started_at": 5000.0, "last_notified_at": 5000.0}


def _run_hook(subcommand: str, payload: dict) -> subprocess.CompletedProcess[str]:
    return _fork_runner.run_script(
        _SCRIPT, argv=(subcommand,), input=json.dumps(payload, ensure_ascii=False), env=os.environ.copy()
    )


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
def test_hooks_attach_notice_only_after_interval(subcommand: str, payload: dict) -> None:
    sid = _session_id()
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


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "模擬時刻の11イベントを公開User/Postへ順に渡し、3周期で同じ通知の抑止と周期保持を確認する（Linux限定再確認のCPU"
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

    assert notified == [10_000.0 + 1800.0]


def test_two_wait_returns_notify_just_before_the_normal_due_time(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _session_id()
    clock = {"now": 10_000.0}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    _seed(sid, "main", started_at=clock["now"], last_notified_at=clock["now"])
    wait_return = {"session_id": sid, "prompt": "<task-notification>\n<status>completed</status>\n</task-notification>"}
    for index in range(2):
        clock["now"] += _INTERVAL - 1
        assert _OPENING not in _in_process("user_prompt_submit", {"session_id": sid, "prompt": "状況は？"})
        assert _OPENING not in _in_process("posttooluse", {**_POSTTOOLUSE_PAYLOAD, "session_id": sid})
        assert _in_process("user_prompt_submit", wait_return).count(_OPENING) == int(index == 0)
        entry = _entries(sid)["main"]
        assert entry["last_notified_at"] == 10_000.0 + _INTERVAL - 1
        if index == 1:
            assert entry["last_checked_at"] == clock["now"]


@pytest.mark.parametrize("failed", [None, OSError, SystemExit])
def test_process_loop_new_wis_reports_unconfirmed(monkeypatch, failed):
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    if failed:

        def unable(_sid, **_kwargs):
            raise failed("取得不能")

        monkeypatch.setattr(listing, "progress_wi_snapshot", unable)
    notice = _due_notice(sid)
    assert "新着WIは未確認" in notice
    assert "処理可能な新着WI: 計0件" not in notice


def test_new_wi_details_depend_on_delivered_confirmed_candidates(monkeypatch):
    sid = str(uuid.uuid4())
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    clock = {"now": 10_000.0}
    view = {"snapshot": ProgressWiSnapshot((), (), ())}
    monkeypatch.setattr(progress_self_check.time, "time", lambda: clock["now"])
    monkeypatch.setattr(progress_self_check, "_point_text", lambda *_args, **_kwargs: f"\n点検 {clock['now']}")
    monkeypatch.setattr(listing, "progress_wi_snapshot", lambda *_args, **_kwargs: view["snapshot"])
    first, second = (NewWorkItem(f"20261203-000000-00{i}.md", "process-loop", False) for i in (1, 2))

    def sample(rows, *, partial=False):
        view["snapshot"] = ProgressWiSnapshot(rows, (), (), unconfirmed={"new_wi": ("一部の取得に失敗",)} if partial else {})
        body = _in_process("posttooluse", {**_POSTTOOLUSE_PAYLOAD, "session_id": sid})
        clock["now"] += _INTERVAL
        return body

    def preview(body: str) -> str:
        label = "処理可能な新着WI:"
        line = next(line for line in body.splitlines() if label in line)
        return line[line.index(label) :]

    assert _OPENING not in sample(())
    with monkeypatch.context() as pending:
        pending.setattr(notice_module, "record_delivery", lambda _text: None)
        assert first.filename in sample((first,))
    sent = sample((first,))
    assert first.filename in sent
    assert_output_policy("wi_progress_first", preview(sent))
    unchanged = sample((first,))
    assert "処理可能な新着WI: 計1件。" in unchanged
    assert first.filename not in unchanged and "--category new_wi" not in unchanged
    assert_output_policy("wi_progress_repeat", preview(unchanged))
    partial = sample((second,), partial=True)
    assert "確認分1件" in partial and second.filename in partial
    assert first.filename not in sample((first,))
    replacement = sample((second,))
    assert second.filename in replacement and first.filename not in replacement
    assert "--category new_wi" in replacement
    assert "新着WIは未確認" in sample(None)
    assert second.filename not in sample((second,))
    assert "処理可能な新着WI: 計0件。" in sample(())
    assert second.filename in sample((second,))


def test_process_loop_due_notice_reports_each_open_correction(monkeypatch, tmp_path):
    sid = _session_id()
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    path = tmp_path / "work-contract.md"
    monkeypatch.setattr(progress_self_check.work_contract, "record_path", lambda _: path)
    prefix = "## 完遂事項\n\n"
    first = "- 未処理の是正: 配分（作業記録A）\n"
    second = "- 未処理の是正: 報告（作業記録B）\n"
    ignored = "\n```md\n- 未処理の是正: 例（作業記録D）\n```\n\n## 守る制約\n\n- 未処理の是正: 対象外（作業記録C）\n"
    path.write_text(prefix + first + second + ignored, encoding="utf-8")
    initial = _due_notice(sid)
    assert f"未処理の是正 2件。作業契約の「完遂事項」で確かめる: {path}" in initial
    assert first.strip() not in initial and second.strip() not in initial
    assert "作業記録C" not in initial and "作業記録D" not in initial
    path.write_text(prefix + second + ignored, encoding="utf-8")
    later = _due_notice(sid)
    assert "未処理の是正 1件。" in later and second.strip() not in later
    assert "作業記録A" not in later


def test_manually_selected_main_repeats_answered_uwi_until_processing(monkeypatch):
    sid = _session_id()
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv(OWNER_SESSION_ENV, raising=False)
    monkeypatch.setattr(progress_self_check, "_orphan_worktree_notice", lambda *_args: "")
    session_state.update_state(sid, lambda state: {**state, session_state.PROCESS_WI_STATE_KEY: True})
    name = "20261123-145959-001.md"
    rows = (NewWorkItem(name, "process-wi", False, answered_inbox=True),)
    monkeypatch.setattr(listing, "progress_new_wis", lambda *_args: rows)
    payload = {"session_id": sid}
    assert progress_self_check.claim_notice(payload, now=1) is None
    for now in (1801, 3601):
        notice = progress_self_check.claim_notice(payload, now=now)
        assert notice is not None
        assert name in notice and "--category answered_uwi" in notice
        assert "処理可能な新着WI" not in notice
        assert_output_policy(
            "answered_uwi_repeat", next(line for line in notice.splitlines() if "--category answered_uwi" in line)
        )
        notice_module.record_delivery(notice)
    rows = (NewWorkItem(name, "process-wi", False),)
    notice = progress_self_check.claim_notice(payload, now=5401)
    assert not notice or name not in notice


def test_scoped_notices_merge_at_delivery_even_if_built_before_either_was_sent() -> None:
    sid = _session_id()
    left, right, extra = (f"20261123-152201-00{i}.md" for i in (1, 2, 3))

    def delta(*names: str, recipient: str = "main") -> notice_module.NewWiDelta:
        return notice_module.new_wi_delta(session_state.read_state(sid), recipient, names, confirmed=True)

    def stage(name: str, *, scoped: bool = True) -> None:
        snapshot = delta(name).snapshot
        assert snapshot is not None
        notice_module.stage_new_wi_snapshot(name, sid, "main", snapshot, scoped=scoped)

    stage(left)
    stage(right)
    stage(extra)
    notice_module.record_delivery(left)
    notice_module.record_delivery(right)
    assert delta(left, right, extra).example == extra
    assert delta(left, right, extra, recipient="other").example == left
    stage(right, scoped=False)
    notice_module.record_delivery(right)
    assert delta(left).example == left


def test_pending_merge_awi_repeats_every_check_including_initial_baseline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit import atk  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk import config  # pylint: disable=import-outside-toplevel
    from agent_toolkit._testing import git_repository  # pylint: disable=import-outside-toplevel
    from agent_toolkit.atk_test import (  # pylint: disable=import-outside-toplevel
        _setup_notes,
        _write_awi_file,
    )

    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes)
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    sid = _session_id()
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)

    initial_merge = _write_awi_file(notes, "20261201-130726-001.md", source="implement")
    initial_merge.write_text(
        initial_merge.read_text(encoding="utf-8").replace(
            "source: implement\n", "source: implement\nmerge_branch: feat/init\n"
        ),
        encoding="utf-8",
    )
    git_repository.commit_all(notes, "取り込み候補を確定")
    with pytest.raises(SystemExit, match="0"):
        atk.main(
            [
                "wi",
                "list",
                "--skip-pull",
                "--count",
                "--configured-repos",
                "--snapshot-output",
                str(tmp_path / "baseline.json"),
            ],
            home=tmp_path,
        )

    new_merge = _write_awi_file(notes, "20261201-173332-001.md", source="implement")
    new_merge.write_text(
        new_merge.read_text(encoding="utf-8").replace("source: implement\n", "source: implement\nmerge_branch: feat/new\n"),
        encoding="utf-8",
    )
    regular = _write_awi_file(notes, "20261201-174000-001.md", source="process-loop")
    regular_second = _write_awi_file(notes, "20261201-174001-001.md", source="process-loop")
    git_repository.commit_all(notes, "新着WIを確定")

    payload = {"session_id": sid, "cwd": str(tmp_path)}
    assert progress_self_check.claim_notice(payload, now=1.0) is None
    first = progress_self_check.claim_notice(payload, now=1801.0)
    assert first is not None
    assert initial_merge.name in first and new_merge.name in first
    assert "最初に取り込む" in first and "一時停止の対象外" in first
    assert f"新着WI: 計2件（例 {regular.name}" in first
    assert regular_second.name not in first
    notice_module.record_delivery(first)

    second = progress_self_check.claim_notice(payload, now=3601.0)
    assert second is not None
    assert initial_merge.name in second and new_merge.name in second
    assert "最初に取り込む" in second and "一時停止の対象外" in second
    assert "処理可能な新着WI: 計2件。" in second
    assert regular.name not in second and regular_second.name not in second
    notice_module.record_delivery(second)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "start-processing", new_merge.name, f"--target-repo={repo}"], home=tmp_path)
    third = progress_self_check.claim_notice(payload, now=5401.0)
    assert third is not None
    assert initial_merge.name in third
    assert f"取り込み結果待ち（再割当不要）: {new_merge.name}" in third
