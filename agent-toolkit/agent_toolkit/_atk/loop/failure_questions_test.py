"""実Gitの隔離したWIで、スーパーバイザーの再起動と質問の終了を確かめる。  pyfltr: allow-comment"""

import pathlib
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import failure_questions, supervisor, supervisor_records
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.wi import layout, uwi_scan
from agent_toolkit._common import quota_failure

pytestmark = [pytest.mark.usefixtures("agents_server_isolation")]


@pytest.mark.parametrize(
    ("auth", "expect_relogin", "expect_other"),
    [
        ({"kind": "all", "engines": ["codex"]}, True, False),
        ({"kind": "mixed", "engines": ["codex"]}, True, True),
        ({"kind": "none", "engines": []}, False, False),
    ],
)
def test_recovery_after_lost_save_response(
    hosts,
    monkeypatch: pytest.MonkeyPatch,
    auth: dict[str, Any],
    expect_relogin: bool,
    expect_other: bool,
) -> None:
    (host,) = hosts("local")
    ops = host.ops
    stored: list[str] = []

    def save(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        stored.append(failure_questions.open_question(host.notes, proposal, title, context=context))
        if len(stored) == 1:
            raise OSError("保存後の応答を失った")
        return stored[-1]

    monkeypatch.setattr(ops, "open_failure", save)
    monkeypatch.setattr(
        ops, "close_failure", lambda proposal, name: failure_questions.close_question(host.notes, proposal, name)
    )
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 60):
        loop._failure_continues(NOW + delta, "launch", "起動", "failed", auth=auth)
        loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    assert len(stored) == 2 and stored[0] == stored[1]
    assert loop.state.failure_streaks["launch"]["uwi"] == stored[0]
    paths = list(layout.iter_entry_paths(host.notes))
    assert len(paths) == 1
    path: pathlib.Path = paths[0]
    assert layout.entry_state_of(path) == "inbox"
    assert uwi_scan.answer_label(path.read_text(encoding="utf-8")) == "unanswered"
    body = path.read_text(encoding="utf-8")
    assert "復旧のために操作する必要はありません" not in body
    assert ("codexへ再ログインしてください" in body) is expect_relogin
    assert ("認証の失敗以外の理由も残っています" in body) is expect_other
    if not expect_relogin:
        assert "原因を特定できていません" in body
        assert "再ログインが必要です" in body
    assert "回答を待たずに自動で再試行" in body
    assert "利用制限" not in body and "伝えたいことはありますか" in body
    loop._failure_ended("launch")
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop.step(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 90, "test")
    assert layout.entry_state_of(path) == "adopted"
    assert not loop.state.recovered_failures


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("401", True),
        ("403", True),
        ("HTTP 401 Unauthorized", True),
        ("authentication_error: expired", True),
        ("invalid_api_key", True),
        ("not logged in", True),
        ("retry 40100 ms", False),
        ("exit code 4031", False),
        ("401ms elapsed", False),
        ("connection refused", False),
    ],
)
def test_authentication_reason_classification(reason: str, expected: bool) -> None:
    assert quota_failure.authentication_reason(reason) is expected


def test_launch_and_stops_auth_classification() -> None:
    launch_all = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={"excluded": [{"engine": "codex", "reason": "HTTP 401 Unauthorized"}]},
    )
    assert supervisor_records.launch_failure_auth(launch_all) == {"kind": "all", "engines": ["codex"]}

    launch_mixed = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={
            "excluded": [
                {"engine": "codex", "reason": "authentication_error"},
                {"engine": "claude", "reason": "connection refused"},
            ]
        },
    )
    assert supervisor_records.launch_failure_auth(launch_mixed) == {"kind": "mixed", "engines": ["codex"]}

    launch_none = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={"excluded": [{"engine": "codex", "reason": "retry 40100 ms"}]},
    )
    assert supervisor_records.launch_failure_auth(launch_none) == {"kind": "none", "engines": []}

    st_all = supervisor_records.State(
        supervisor_id="sup",
        failures=[100.0, 200.0, 300.0],
        auth_stops=[[100.0, "claude"], [200.0, "claude"], [300.0, "claude"]],
    )
    assert supervisor_records.stops_failure_auth(st_all) == {"kind": "all", "engines": ["claude"]}

    st_mixed = supervisor_records.State(
        supervisor_id="sup",
        failures=[100.0, 200.0, 300.0],
        auth_stops=[[200.0, "codex"]],
    )
    assert supervisor_records.stops_failure_auth(st_mixed) == {"kind": "mixed", "engines": ["codex"]}

    st_none = supervisor_records.State(supervisor_id="sup", failures=[100.0, 200.0, 300.0], auth_stops=[])
    assert supervisor_records.stops_failure_auth(st_none) == {"kind": "none", "engines": []}


def test_stops_failure_uwi_uses_auth_classification(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    (host,) = hosts("local")
    ops = host.ops
    stored: list[str] = []

    def save(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        name = failure_questions.open_question(host.notes, proposal, title, context=context)
        stored.append(name)
        return name

    monkeypatch.setattr(ops, "open_failure", save)
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop.state.failures = [NOW - 20, NOW - 10, NOW]
    loop.state.auth_stops = [[NOW - 20, "claude"], [NOW - 10, "claude"], [NOW, "claude"]]
    auth = supervisor_records.stops_failure_auth(loop.state)
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS):
        loop._failure_continues(NOW + delta, "stops", "オーケストレーター", "起動しても止まる", auth=auth)
    assert len(stored) == 1
    body = layout.entry_path(host.notes, stored[0]).read_text(encoding="utf-8")
    assert "claudeへ再ログインしてください" in body
    assert "復旧のために操作する必要はありません" not in body


def test_running_orchestrator_receives_note_instead_of_question(hosts) -> None:
    (host,) = hosts("local")
    loop = host.start()
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 30):
        loop._failure_continues(NOW + delta, "audit_query", "監査の照会", "接続できません")
    assert not host.ops.notified
    assert not list(layout.iter_entry_paths(host.notes))
    message = host.deliver(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 60)
    assert message and message.count("監査の照会が30分失敗し続けている") == 1
