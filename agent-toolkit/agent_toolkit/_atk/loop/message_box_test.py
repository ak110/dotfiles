"""private-notesの共有の受付で、別々の場所の`tell`とスーパーバイザーが伝言を届ける振る舞い。  pyfltr: allow-comment

ホストは、同じbareのremoteを共有するprivate-notesの複製と、別々の状態ディレクトリで模す。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re

import pytest

from agent_toolkit._atk import config, place
from agent_toolkit._atk.loop import message_box, runner, supervisor_inbox, supervisor_lines, supervisor_records, tell_cli
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.serve import process_loop_remote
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
        user, _, host = name.rpartition("@")
        self.place = place.Place(host, user or "user", "Linux")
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
        tell_cli.build_tell_parser(parser)
        with self.monkeypatch.context() as patch:
            patch.setattr(place, "current", lambda: self.place)
            code = tell_cli.cmd_tell(parser.parse_args(list(argv)), self.root)
        captured = self.capsys.readouterr()
        return code, captured.out + captured.err

    def start(self) -> sv.Supervisor:
        self.supervisor = sv.Supervisor(self.directory, self.ops, box=self.notes)
        with self.monkeypatch.context() as patch:
            patch.setattr(place, "current", lambda: self.place)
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
            patch.setattr(place, "current", lambda: self.place)
            self.supervisor.step(at, "gen-1")
        return self.ops.sent[-1][1] if len(self.ops.sent) > count else None


@pytest.fixture(autouse=True)
def _poll_every_step(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_inbox, "MESSAGE_POLL_SECONDS", 0.0)
    for name in (
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
        *tell_cli.delegated_session.CURRENT_CONVERSATION_ENVS,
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


def test_a_kept_instruction_and_its_followers_reach_every_place_once(hosts) -> None:
    """続けて守る指示・置き換え・取り消しは、同じホスト名の別のOSユーザーにも1回ずつ届く。  pyfltr: allow-comment"""
    sender, first, second = hosts("circe", "aki@euryale", "eco@euryale")
    places = [first, second]
    for host in places:
        host.start()

    def poll(at: float) -> None:
        for host in places:
            host.deliver(at)
            host.deliver(at + 1)

    _, out = sender.tell("指示A", "--keep")
    original = message_id(out)
    assert "動いている全部の場所" in out
    poll(NOW + 10)
    assert [_deliveries([host], "指示A") for host in places] == [1, 1]
    _, out = sender.tell("--status", original)
    assert "aki@euryaleのスーパーバイザー" in out and "eco@euryaleのスーパーバイザー" in out

    code, out = sender.tell("指示B", "--replace", original)
    assert code == 0
    replacement = message_id(out)
    poll(NOW + 20)
    assert [_deliveries([host], f"[{replacement}]は[{original}]を置き換える") for host in places] == [1, 1]

    code, out = sender.tell("--release", replacement)
    assert code == 0 and f"伝言{replacement}の取り消しrelease-" in out
    poll(NOW + 40)
    assert [_deliveries([host], f"[{replacement}]を取り消した") for host in places] == [1, 1]
    assert all(not host.supervisor.state.kept for host in places)
    assert sender.tell("--release", replacement)[0] == tell_cli.USAGE_ERROR, "取り消し済みのIDは別のホストからも拒否する"


def test_a_place_started_later_receives_only_instructions_still_in_force(hosts) -> None:
    """後から動かした場所は、別の場所が受け取った有効な指示だけを受け取り、取り消し済みと1回限りは受け取らない。

    pyfltr: allow-comment
    """
    sender, first, late = hosts("circe", "euryale", "stheno")
    first.start()
    released = message_id(sender.tell("取り消す指示", "--keep")[1])
    old = message_id(sender.tell("古い指示", "--keep")[1])
    sender.tell("今回だけの依頼")
    first.deliver(NOW + 10)
    sender.tell("--release", released)
    current = message_id(sender.tell("新しい指示", "--replace", old)[1])
    first.deliver(NOW + 20)

    late.start()
    body = late.deliver(NOW + 30)
    assert body is not None and "新しい指示" in body
    assert not any(text in body for text in ("取り消す指示", "古い指示", "今回だけの依頼", "取り消した", "置き換える")), body
    assert [row["id"] for row in late.supervisor.state.kept] == [current]
    assert late.deliver(NOW + 40) is None


@pytest.mark.parametrize("keep", [False, True])
def test_an_addressed_message_reaches_only_the_named_place(hosts, keep: bool) -> None:
    """`--to`の伝言と、その取り消しは、同じホスト名の別のOSユーザーへも届かない。  pyfltr: allow-comment"""
    sender, other, named = hosts("circe", "aki@euryale", "eco@euryale")
    other.start()
    named.start()
    sent = message_id(sender.tell("この場所だけ", *(["--keep"] if keep else []), "--to", "eco@EURYALE")[1])
    assert other.deliver(NOW + 10) is None
    _, out = sender.tell("--status", sent)
    assert "未配達" in out and "宛先: eco@EURYALE" in out
    body = named.deliver(NOW + 10)
    assert body is not None and "この場所だけ" in body
    assert sender.tell("--release", sent)[0] == 0
    assert other.deliver(NOW + 20) is None
    body = named.deliver(NOW + 20)
    assert body is not None and f"[{sent}]を取り消した" in body


@pytest.mark.parametrize("arguments", [("本文", "--replace", "msg-1-x-1"), ("--release", "msg-1-x-1")])
def test_a_follower_takes_the_place_of_its_target_and_rejects_an_address(hosts, arguments: tuple[str, ...]) -> None:
    sender = hosts("circe")[0]
    code, out = sender.tell(*arguments, "--to", "euryale")
    assert code == tell_cli.USAGE_ERROR and "対象が届いた場所へ届く" in out


def test_releasing_a_delivered_one_shot_message_reaches_its_receiver(hosts) -> None:
    """1回限りの伝言の取り消しは、先に受付を取得した別の場所でなく、伝言を受け取った場所へ届く。  pyfltr: allow-comment"""
    sender, first, receiver = hosts("circe", "euryale", "stheno")
    first.start()
    receiver.start()
    sent = message_id(sender.tell("lane-05を止める")[1])
    assert receiver.deliver(NOW + 10) is not None
    notice = re.search(r"取り消し(release-\S+?)を", sender.tell("--release", sent)[1])
    assert notice is not None
    assert first.deliver(NOW + 20) is None
    out = sender.tell("--status", notice.group(1))[1]
    assert "未配達" in out and "宛先: user@stheno" in out
    body = receiver.deliver(NOW + 20)
    assert body is not None and f"[{sent}]を取り消した" in body


def test_marks_and_records_from_the_previous_version_are_not_delivered_again(hosts) -> None:
    """旧版が受け取った指示は更新後に届き直さず、旧版が別の場所の分として飛ばした指示は届く。  pyfltr: allow-comment"""
    sender, receiver, skipped = hosts("circe", "euryale", "stheno")
    receiver.start()
    skipped.start()
    stem = message_box.stem_of(message_id(sender.tell("指示A", "--keep")[1]))
    git_repository.run_git(receiver.notes, "pull", "--quiet", "--rebase")
    mark = receiver.notes / message_box.MARKS / stem / f"delivered-{receiver.supervisor.supervisor_id}.json"
    mark.parent.mkdir(parents=True)
    # 旧版の印はOSユーザーを持たない。  # pyfltr: allow-comment
    mark.write_text(json.dumps({"kind": "delivered", "host": "euryale", "at": NOW}), encoding="utf-8")
    git_repository.commit_all(receiver.notes, "mark")
    git_repository.run_git(receiver.notes, "push", "--quiet")
    for host in (receiver, skipped):
        host.supervisor.state.messages_done = [stem]
    assert receiver.deliver(NOW + 10) is None
    body = skipped.deliver(NOW + 10)
    assert body is not None and "指示A" in body
    assert skipped.deliver(NOW + 20) is None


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
    real = message_box._confirmed  # noqa: SLF001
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


_LATER = "上に無い場所には後から届く"


@pytest.mark.parametrize(
    ("arguments", "everywhere"), [(("--keep",), True), ((), False), (("--keep", "--to", "euryale"), False)], ids=str
)
def test_a_mark_of_one_place_does_not_look_like_delivery_to_every_place(
    hosts, arguments: tuple[str, ...], everywhere: bool
) -> None:
    """全部の場所へ届く伝言は、1か所の印だけで届き終えたと読めないよう、残る場所の確かめ方を示す。  pyfltr: allow-comment"""
    sender, first, second = hosts("circe", "euryale", "stheno")
    first.start()
    second.start()
    sent = message_id(sender.tell("どのPCでも守る", *arguments)[1])
    assert _LATER not in sender.tell("--status", sent)[1], "印が無い間は未配達だけを示す"
    first.deliver(NOW + 10)
    for wait in ((), ("--wait", "60")):
        code, out = sender.tell("--status", sent, *wait)
        assert code == 0 and "euryaleのスーパーバイザー" in out and "stheno" not in out
        assert (_LATER in out and "atk wi process-loop status" in out) is everywhere
    if everywhere:
        released = re.search(r"取り消し(release-\S+?)を", sender.tell("--release", sent)[1])
        assert released is not None
        first.deliver(NOW + 20)
        assert _LATER in sender.tell("--status", released.group(1))[1]


_PLACES: dict[str, tuple[bool | None, str | None]] = {
    "ms@circe-wsl": (True, "ms@circe"),
    "aki@euryale": (False, "aki@euryale"),
    "stheno": (None, None),
}


@pytest.mark.parametrize(
    ("target", "asked", "shown"),
    [
        ("ms@circe", tuple(_PLACES), "宛先: ms@circe（接続先 ms@circe-wsl） 稼働中"),
        ("EURYALE.local", ("aki@euryale",), "宛先: aki@euryale 停止"),
        ("ms@stheno", ("stheno",), "宛先: stheno 応答なし（稼働は不明）"),
        ("aki@circe", None, None),
        ("CIRCE", None, None),
        ("ms@circe-wsl", ("ms@circe-wsl",), "確かめた場所: ms@circe（接続先 ms@circe-wsl） 稼働中。"),
        ("eco@euryale", tuple(_PLACES), "aki@euryale 停止、stheno 応答なし（稼働は不明）。応答しない接続先は、名前も確かめ"),
        ("helios", tuple(_PLACES), "宛先heliosに当たる場所を確かめられなかった"),
    ],
)
def test_an_address_is_checked_against_the_names_places_give(
    hosts, monkeypatch: pytest.MonkeyPatch, target: str, asked: tuple[str, ...] | None, shown: str | None
) -> None:
    """保存の後に相手が名乗った名前と照合し、この場所が宛先なら接続しない。  pyfltr: allow-comment"""
    sender = hosts("aki@circe")[0]
    queried: list[tuple[str, ...]] = []

    def query(names: list[str]) -> dict[str, process_loop_remote.Answer]:
        assert len(message_box.read_messages(sender.notes)) == 1, "照会の前に伝言を保存する"
        queried.append(tuple(names))
        return {name: process_loop_remote.Answer(*_PLACES[name]) for name in names}

    monkeypatch.setattr(config, "resolve_mutable_setting", lambda _key: json.dumps(list(_PLACES)))
    monkeypatch.setattr(process_loop_remote, "query_running", query)
    code, out = sender.tell("この場所の依頼", "--to", target)
    assert code == 0 and "private-notesへpushした" in out
    assert queried == ([] if asked is None else [asked])
    assert ("このホストのスーパーバイザー" in out) is (asked is None)
    unverified = target == "ms@stheno"
    assert ("宛先の名前は確かめていない。宛先がSSHの別名なら、この伝言は届かない" in out) is unverified
    warned = f"tell --release {message_id(out)}" in out
    assert warned is (unverified or (shown is not None and not shown.startswith("宛先: ")))
    if shown is None:
        assert "宛先: " not in out
    else:
        assert shown in out


@pytest.mark.parametrize(("setting", "reason"), [("壊れた値", "remote_hostsの設定を読めず"), ("[]", "remote_hostsが空")])
def test_an_unchecked_address_does_not_stop_the_message(
    hosts, monkeypatch: pytest.MonkeyPatch, setting: str, reason: str
) -> None:
    monkeypatch.setattr(config, "resolve_mutable_setting", lambda _key: setting)
    code, out = hosts("circe")[0].tell("依頼", "--to", "euryale")
    assert code == 0 and "private-notesへpushした" in out and reason in out and "確かめていない" in out


@pytest.mark.parametrize(("keep", "reached"), [(False, False), (True, True)])
def test_a_delivery_mark_behind_a_withdrawal_counts_only_for_kept_instructions(keep: bool, reached: bool) -> None:
    """1回限りの伝言は最初の印で決まるため、取り下げの後に付いた配達の印では届いたとみなさない。  pyfltr: allow-comment"""
    marks = [message_box.Mark(message_box.WITHDRAWN, "s1"), message_box.Mark(message_box.DELIVERED, "s2")]
    messages = {"1-a-1": {"text": "x", "keep": keep}, "2-a-1": {"release": "msg-1-a-1"}}
    assert message_box.View(messages, {"1-a-1": marks}).reached_before("2-a-1") is reached


def _audit(host: Host, body: str, at: float) -> str:
    """監査役の返却を受け取り、次の監査役へ残した記録を返す。  pyfltr: allow-comment"""
    assert host.supervisor is not None
    host.ops.end("worker")
    host.deliver(at - 1)
    host.deliver(at)
    auditor = host.supervisor.state.audit_session
    assert auditor is not None
    host.ops.end(auditor)
    pathlib.Path(host.ops.entries[-1]["row"]["agent_message_path"]).write_text(body, encoding="utf-8")
    host.deliver(at + 60)
    return (host.directory / supervisor_records.AUDIT_DIRECTORY / supervisor_records.AUDIT_LAST).read_text(encoding="utf-8")


def test_an_audit_request_reaches_the_orchestrator_of_another_place_once(hosts) -> None:
    circe, euryale = hosts("eco@circe", "aki@euryale")
    circe.start()
    euryale.start()
    request = "aki@euryale: 20261221-082251-001.md — 91分残る。公開担当を起動する"
    body = f"状態: completed\nオーケストレーターへの伝言: なし\n別の場所への依頼:\n- {request}\n処理量と前進: 3件\n"
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS

    first = _audit(circe, body, NOW + interval)
    [ident] = re.findall(r"msg-\S+", first)
    delivered = euryale.deliver(NOW + interval + 120)
    assert delivered is not None and "公開担当を起動する" in delivered and supervisor_lines.NOTE_HEADING in delivered
    assert "監査役（eco@circe）の依頼" in delivered
    assert "結果: 配達の印あり" in circe.tell("--status", ident, "--wait", "30")[1]

    again = _audit(circe, body, NOW + 3 * interval)
    assert ident in again and "重ねて保存していない" in again
    assert len(message_box.read_messages(circe.notes)) == 1


def test_a_delegated_auditor_reads_the_mark_but_cannot_send(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    circe, euryale = hosts("eco@circe", "aki@euryale")
    circe.start()
    euryale.start()
    body = "状態: completed\n別の場所への依頼:\n- aki@euryale: lane-05 — 担当を起動する\n"
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    [ident] = re.findall(r"msg-\S+", _audit(circe, body, NOW + interval))
    euryale.deliver(NOW + interval + 120)

    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")

    assert "結果: 配達の印あり" in circe.tell("--status", ident, "--wait", "30")[1]
    assert circe.tell("止める", "--to", "aki@euryale")[0] == 2
    assert circe.tell("--release", ident, "--note", "取り消す")[0] == 2
    assert len(message_box.read_messages(circe.notes)) == 1


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("", None),
        ("別の場所への依頼: なし\n", None),
        ("別の場所への依頼:\n- eco@circe: lane-02 — 止める\n", "この場所のオーケストレーターへは返却がそのまま届く"),
        ("別の場所への依頼:\n- euryaleの公開担当を起動する\n", "読めない"),
    ],
)
def test_an_audit_without_a_request_for_another_place_saves_no_message(hosts, field: str, expected: str | None) -> None:
    [circe] = hosts("eco@circe")
    circe.start()
    body = f"状態: completed\nオーケストレーターへの伝言: なし\n{field}処理量と前進: 3件\n"

    last = _audit(circe, body, NOW + supervisor_records.AUDIT_INTERVAL_SECONDS)

    assert not message_box.read_messages(circe.notes)
    if expected is None:
        assert last == body
    else:
        assert expected in last
