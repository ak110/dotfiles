"""実Gitの隔離したWIで、スーパーバイザーの再起動と質問の終了を確かめる。  pyfltr: allow-comment"""

import pathlib

import pytest

from agent_toolkit._atk.loop import failure_questions, supervisor, supervisor_records
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401  # pylint: disable=unused-import
from agent_toolkit._atk.wi import layout, uwi_scan

pytestmark = [pytest.mark.usefixtures("agents_server_isolation")]


@pytest.mark.parametrize("reason", ["認証の失敗", "接続できません", "起動しても止まる"])
def test_recovery_after_lost_save_response(hosts, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    (host,) = hosts("local")
    ops = host.ops
    stored: list[str] = []

    def save(proposal: str, title: str) -> str:
        stored.append(failure_questions.open_question(host.notes, proposal, title))
        if len(stored) == 1:
            raise OSError("保存後の応答を失った")
        return stored[-1]

    monkeypatch.setattr(ops, "open_failure", save)
    monkeypatch.setattr(
        ops, "close_failure", lambda proposal, name: failure_questions.close_question(host.notes, proposal, name)
    )
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 60):
        loop._failure_continues(NOW + delta, "launch", "起動", reason)  # pylint: disable=protected-access
        loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    assert len(stored) == 2 and stored[0] == stored[1]
    assert loop.state.failure_streaks["launch"]["uwi"] == stored[0]
    paths = list(layout.iter_entry_paths(host.notes))
    assert len(paths) == 1
    path: pathlib.Path = paths[0]
    assert layout.entry_state_of(path) == "inbox"
    assert uwi_scan.answer_label(path.read_text(encoding="utf-8")) == "unanswered"
    body = path.read_text(encoding="utf-8")
    assert ("再ログイン" in body) == (reason == "認証の失敗")
    assert "回答を待たずに自動で再試行" in body
    assert "利用制限" not in body and "伝えたいことはありますか" in body
    loop._failure_ended("launch")  # pylint: disable=protected-access
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop.step(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 90, "test")
    assert layout.entry_state_of(path) == "adopted"
    assert not loop.state.recovered_failures


def test_running_orchestrator_receives_note_instead_of_question(hosts) -> None:
    (host,) = hosts("local")
    loop = host.start()
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 30):
        loop._failure_continues(NOW + delta, "audit_query", "監査の照会", "接続できません")  # pylint: disable=protected-access
    assert not host.ops.notified
    assert not list(layout.iter_entry_paths(host.notes))
    message = host.deliver(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 60)
    assert message and message.count("監査の照会が30分失敗し続けている") == 1
