"""別の複製で付いたUWIへの回答を、スーパーバイザーが受付の取得で取り込み、次のturnの区切りで届けること。

095347の完成条件1を、既存の取得（`message_box.claim`のpull）を通して確かめる。定期の`queue`やpullを新たに起動しない。
ホストは、同じbareのremoteを共有するprivate-notesの複製と、別々の状態ディレクトリで模す。
pyfltr: allow-comment
"""

# pylint: disable=unused-import

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.loop.supervisor_uwi_test import _REPO, _put
from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._testing import git_repository

pytestmark = [
    pytest.mark.usefixtures("agents_server_isolation"),
    pytest.mark.cpu_limit(2.0, reason="実Gitの複製2つとbareのremoteで、回答の公開と受付の取得を順に確かめる"),
]


def _publish(notes: pathlib.Path, name: str, message: str) -> None:
    git_repository.run_git(notes, "add", "--", f"2026/12/{name}")
    git_repository.run_git(notes, "commit", "-q", "-m", message)
    git_repository.run_git(notes, "push", "-q")


def test_an_answer_pushed_from_another_clone_reaches_the_next_turn_boundary_through_the_claim_pull(hosts) -> None:
    user, host = hosts("circe", "euryale")
    supervisor = host.start()
    sid = supervisor.supervisor_id
    name = _put(user.notes, 1, sid)
    _publish(user.notes, name, "UWIを投入する")
    assert uwi_watch.add(sid, [name])

    host.deliver(NOW + 5)
    assert (host.notes / "2026" / "12" / name).exists(), "受付の取得で未回答のUWIを取り込む"
    assert not any(item["id"] == f"uwi-{name}" for item in supervisor.state.pending), "未回答は届けない"

    _put(user.notes, 1, sid, answer="異議なし\n")
    _publish(user.notes, name, "UWIに回答する")
    assert "異議なし" not in (host.notes / "2026" / "12" / name).read_text(encoding="utf-8")

    sent = host.deliver(NOW + 10)
    assert sent is not None and f"UWI {name}（{_REPO}）に回答した" in sent
    assert uwi_watch.awaiting(session_state.read_state(sid)) == []
    assert host.deliver(NOW + 20) is None, "同じ回答を二度届けない"
