"""private-notesの共有の受付で、別々のホストの`tell`とスーパーバイザーが伝言を一度だけ届ける振る舞い。  pyfltr: allow-comment

ホストは、同じbareのremoteを共有するprivate-notesの複製と、別々の状態ディレクトリで模す。
"""

from __future__ import annotations

import argparse
import pathlib
import re

import pytest

from agent_toolkit._atk.loop import cli, message_box, runner, supervisor_inbox, supervisor_lines
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.message_box_support import clone

pytestmark = [
    pytest.mark.cpu_limit(
        2.0, reason="実Gitの複製3つとbareのremoteで、送り手と2つのスーパーバイザーの取得・commit・pushを順に確かめる"
    ),
]


class Host:
    """1つのホスト。状態ディレクトリ（スーパーバイザーの記録）とprivate-notesの複製を持つ。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path, name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
        self.name = name
        self.root = tmp_path / name
        self.notes = clone(tmp_path, name)
        self.directory = self.root / "supervisor"
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.ops = FakeOps(self.root)
        self.supervisor: sv.Supervisor | None = None

    def tell(self, *argv: str) -> tuple[int, str]:
        self.monkeypatch.setattr(runner, "root", lambda: self.directory)
        self.monkeypatch.setenv(_private_notes.PRIVATE_NOTES_ENV, str(self.notes))
        parser = argparse.ArgumentParser(exit_on_error=False)
        cli.build_tell_parser(parser)
        with self.monkeypatch.context() as patch:
            patch.setattr(lease, "host_name", lambda: self.name)
            code = cli.cmd_tell(parser.parse_args(list(argv)), self.root)
        captured = self.capsys.readouterr()
        return code, captured.out + captured.err

    def start(self) -> sv.Supervisor:
        self.supervisor = sv.Supervisor(self.directory, self.ops, box=self.notes)
        with self.monkeypatch.context() as patch:
            patch.setattr(lease, "host_name", lambda: self.name)
            self.supervisor.step(NOW, "gen-1")
        return self.supervisor

    def deliver(self, at: float) -> str | None:
        """オーケストレーターのturnの区切りで点検し、送った伝言を返す（送らなければNone）。  pyfltr: allow-comment"""
        assert self.supervisor is not None
        orchestrator = self.supervisor.state.orchestrator
        assert orchestrator is not None
        self.ops.status[orchestrator] = "completed"
        count = len(self.ops.sent)
        with self.monkeypatch.context() as patch:
            patch.setattr(lease, "host_name", lambda: self.name)
            self.supervisor.step(at, "gen-1")
        return self.ops.sent[-1][1] if len(self.ops.sent) > count else None


@pytest.fixture(autouse=True)
def _poll_every_step(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_inbox, "MESSAGE_POLL_SECONDS", 0.0)
    for name in (
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
        *cli.delegated_session.CURRENT_CONVERSATION_ENVS,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(name="hosts")
def _hosts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    def make(*names: str) -> list[Host]:
        return [Host(tmp_path, name, monkeypatch, capsys) for name in names]

    return make


def message_id(out: str) -> str:
    found = re.search(r"伝言(msg-\S+?)を受け付けた", out)
    assert found, out
    return found.group(1)


def _deliveries(hosts: list[Host], text: str) -> int:
    return sum(text in body for host in hosts for _, body in host.ops.sent)


def test_a_message_from_another_host_reaches_exactly_one_of_two_supervisors(hosts) -> None:
    """別のホストの`tell`が、2つのスーパーバイザーのどちらか1つだけから届き、送り手の側で配達の印を確かめられる。

    2026-12-08にcirceで送った伝言がeuryaleのprocess-loopへ届かなかった事例の再現。  pyfltr: allow-comment
    """
    sender, first, second = hosts("circe", "euryale", "stheno")
    first.start()
    second.start()
    code, out = sender.tell("lane-01を先に統合する")
    assert code == 0 and "private-notesへpushした" in out and "--status" in out
    sent = message_id(out)
    code, out = sender.tell("--status", sent)
    assert code == 0 and "未配達" in out

    bodies = [first.deliver(NOW + 10), second.deliver(NOW + 10)]
    assert _deliveries([first, second], "lane-01を先に統合する") == 1, bodies
    winner = first if any("lane-01を先に統合する" in body for _, body in first.ops.sent) else second
    assert winner.supervisor is not None
    code, out = sender.tell("--status", sent)
    assert code == 0 and "配達の印あり" in out and winner.supervisor.supervisor_id in out
    assert f"{winner.name}のスーパーバイザー" in out


def test_release_and_replace_from_another_host_are_delivered_once(hosts) -> None:
    sender, first, second = hosts("circe", "euryale", "stheno")
    first.start()
    second.start()
    _, out = sender.tell("指示A", "--keep")
    original = message_id(out)
    first.deliver(NOW + 10)
    second.deliver(NOW + 10)
    assert _deliveries([first, second], "指示A") == 1

    code, out = sender.tell("指示A2", "--replace", original)
    assert code == 0
    replacement = message_id(out)
    first.deliver(NOW + 20)
    second.deliver(NOW + 20)
    assert _deliveries([first, second], f"[{replacement}]は[{original}]を置き換える") == 1

    code, out = sender.tell("--release", replacement)
    assert code == 0 and f"伝言{replacement}の取り消しrelease-" in out
    first.deliver(NOW + 40)
    second.deliver(NOW + 40)
    assert _deliveries([first, second], f"[{replacement}]を取り消した") == 1
    assert sender.tell("--release", replacement)[0] == cli.USAGE_ERROR, "取り消し済みのIDは別のホストからも拒否する"


def test_an_undelivered_message_released_from_another_host_is_never_delivered(hosts) -> None:
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    _, out = sender.tell("lane-02を止めて")
    pending = message_id(out)
    assert sender.tell("--release", pending)[0] == 0
    receiver.ops.end("worker-a")
    body = receiver.deliver(NOW + 10)
    assert body is not None and "lane-02を止めて" not in body and "取り消した" not in body
    code, out = sender.tell("--status", pending)
    assert code == 0 and "取り下げ" in out


def test_a_message_waits_while_no_supervisor_runs_and_reaches_the_next_one(hosts) -> None:
    sender, receiver = hosts("circe", "euryale")
    code, out = sender.tell("--note", "WI 20261208-102619-001.mdに訂正を追記した")
    assert code == 0
    receiver.start()
    body = receiver.deliver(NOW + 10)
    assert body is not None and f"{supervisor_lines.NOTE_HEADING}: WI 20261208-102619-001.mdに訂正を追記した" in body
    assert "ユーザーの指示（/intervene経由）" not in body


def test_a_mark_that_cannot_be_pushed_is_not_delivered_until_confirmed(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """配達の印をpushできない間は届けず、pushの後の履歴で最初の印と確かめてから届ける。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    sender.tell("lane-03を見直す")
    real = message_box._confirmed  # noqa: SLF001  # pylint: disable=protected-access
    monkeypatch.setattr(message_box, "_confirmed", lambda notes: False)
    assert receiver.deliver(NOW + 10) is None
    monkeypatch.setattr(message_box, "_confirmed", real)
    body = receiver.deliver(NOW + 20)
    assert body is not None and "lane-03を見直す" in body


def test_only_the_first_mark_in_the_pushed_history_delivers(hosts) -> None:
    """同じ伝言に2つの配達の印がpushされても、履歴で先の印のスーパーバイザーだけが届ける。

    互いの印を見ずに両方がpushした順序を、secondの印、firstの印の順のpushで作る。  pyfltr: allow-comment
    """
    sender, first, second = hosts("circe", "euryale", "stheno")
    first.start()
    second.start()
    _, out = sender.tell("lane-04を止める")
    stem = message_box.stem_of(message_id(out))
    for host in (second, first):
        assert host.supervisor is not None
        git_repository.run_git(host.notes, "pull", "--quiet", "--rebase")
        mark = host.notes / message_box.MARKS / stem / f"delivered-{host.supervisor.supervisor_id}.json"
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("{}\n", encoding="utf-8")
        git_repository.commit_all(host.notes, "mark")
        git_repository.run_git(host.notes, "push", "--quiet")
    assert first.deliver(NOW + 10) is None, "自分の印をpushしていても、先に別の印があれば届けない"
    body = second.deliver(NOW + 10)
    assert body is not None and "lane-04を止める" in body
    assert first.deliver(NOW + 20) is None and _deliveries([first, second], "lane-04を止める") == 1
