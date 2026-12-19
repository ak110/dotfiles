"""伝言の配達を待つ照会が4種類の結果を返す。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess

import pytest

from agent_toolkit._atk.loop import message_box, tell_cli
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step, message_id  # noqa: F401
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import storage_locations
from agent_toolkit._testing import git_repository

pytestmark = [
    pytest.mark.cpu_limit(
        2.0, reason="実Gitの複製とbareのremoteで、送り手とスーパーバイザーの取得・commit・pushを順に確かめる"
    ),
]


@pytest.fixture(autouse=True)
def _short_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 0.01)


def _ahead(notes: pathlib.Path) -> int:
    return int(git_repository.run_git(notes, "rev-list", "--count", "@{u}..HEAD").stdout.strip())


def test_returns_the_mark_written_by_the_supervisor_between_queries(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """照会の間は排他を持たず、その間にスーパーバイザーが書いた印を次の照会で返して終わる。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    supervisor = receiver.start()
    sent = message_id(sender.tell("lane-01を先に統合する")[1])
    real_sleep = tell_cli.time.sleep
    delivered: list[str | None] = []

    def deliver_while_waiting(seconds: float) -> None:
        if not delivered:
            delivered.append(receiver.deliver(NOW + 10))
        real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(tell_cli.time, "sleep", deliver_while_waiting)
    code, out = sender.tell("--status", sent, "--wait", "60")

    assert delivered and delivered[0] is not None and "lane-01を先に統合する" in delivered[0]
    assert code == tell_cli.WAIT_DELIVERED
    lines = out.splitlines()
    assert lines[0] == "結果: 配達の印あり"
    assert "euryaleのスーパーバイザー" in out and supervisor.supervisor_id in out


def test_reports_undelivered_only_after_confirming_the_shared_history(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-02を止める")[1])
    # 上限は照会の同期を含むため、負荷が高くても最初の照会が終わる長さにし、照会の回数は間隔で抑える。  # pyfltr: allow-comment
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 1.0)

    code, out = sender.tell("--status", sent, "--wait", "3")

    assert code == tell_cli.WAIT_UNDELIVERED
    assert out.splitlines()[0] == "結果: 上限まで未配達"
    # 非0の終了は標準エラーへ失敗行と次の操作を書く（tellのヘルプの約束）。  # pyfltr: allow-comment
    assert "失敗: " in out and "次の操作: 未配達と報告する" in out


def test_reports_withdrawn(hosts) -> None:
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    sent = message_id(sender.tell("lane-03を見直す")[1])
    sender.tell("--release", sent)
    receiver.deliver(NOW + 10)

    code, out = sender.tell("--status", sent, "--wait", "60")

    assert code == tell_cli.WAIT_WITHDRAWN
    assert out.splitlines()[0] == "結果: 取り下げ"
    assert "失敗: " in out and "次の操作: " in out


def test_a_failed_sync_is_unconfirmed_not_undelivered(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-04を見直す")[1])

    def fail(*_args: object, **_kwargs: object) -> message_box.Observation:
        raise OSError("remoteへ接続できない")

    monkeypatch.setattr(message_box, "observe", fail)
    code, out = sender.tell("--status", sent, "--wait", "0.2")

    assert code == tell_cli.WAIT_UNCONFIRMED
    assert out.splitlines()[0] == "結果: 確認不能" and "remoteへ接続できない" in out
    assert "失敗: " in out and "未配達とは報告しない" in out


def test_unpushed_local_history_is_unconfirmed_and_waiting_does_not_push_it(hosts) -> None:
    """未送信のcommitがあればpushせず確認不能を返す。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-05を見直す")[1])
    (sender.notes / "local.txt").write_text("未送信\n", encoding="utf-8")
    git_repository.run_git(sender.notes, "add", "local.txt")
    git_repository.run_git(sender.notes, "commit", "-q", "-m", "local")
    assert _ahead(sender.notes) == 1

    code, out = sender.tell("--status", sent, "--wait", "0.2")

    assert code == tell_cli.WAIT_UNCONFIRMED
    assert out.splitlines()[0] == "結果: 確認不能"
    assert _ahead(sender.notes) == 1, "待つための照会は未送信のcommitをpushしない"


def test_unknown_id_and_wait_without_status_keep_the_usage_error(hosts) -> None:
    sender = hosts("circe")[0]
    code, out = sender.tell("--status", "msg-1765000000000000000-circe-1", "--wait", "1")
    assert code == tell_cli.USAGE_ERROR and "共有の受付に無い" in out

    code, out = sender.tell("lane-06を見直す", "--wait", "1")
    assert code == tell_cli.USAGE_ERROR and "--waitは--statusと一緒に渡す" in out


class _Clock:
    """`time.monotonic`と`time.sleep`を置き換える固定の時計。眠った分だけ進む。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _observation(mark: message_box.Mark | None, *, confirmed: bool = True) -> message_box.Observation:
    return message_box.Observation(
        {"text": "伝言"},
        [mark] if mark else [],
        None,
        [],
        confirmed,
        message_box.Outcome.DELIVERED if mark else message_box.Outcome.PENDING,
    )


def test_a_short_wait_queries_again_just_before_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限が照会の間隔より短くても、上限の手前でもう一度照会し、その間に付いた印を返す。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(tell_cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(tell_cli.time, "sleep", clock.sleep)
    queried: list[float] = []
    mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", "euryale", NOW)

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        queried.append(clock.now)
        clock.now += 0.1
        return _observation(mark if clock.now >= 1001.0 else None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert tell_cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5) == tell_cli.WAIT_DELIVERED
    assert len(queried) == 2 and queried[-1] < 1005.0


def test_no_finished_query_before_the_deadline_is_unconfirmed(capsys: pytest.CaptureFixture[str]) -> None:
    code = tell_cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", tell_cli.time.monotonic() - 1)
    out = capsys.readouterr().out
    assert code == tell_cli.WAIT_UNCONFIRMED and out.splitlines()[0] == "結果: 確認不能" and "照会を終えられなかった" in out


def test_a_query_cut_off_by_the_deadline_keeps_the_last_finished_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """最後の照会が時間切れなら、その前に確認した結果を返す。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(tell_cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(tell_cli.time, "sleep", clock.sleep)
    calls: list[float] = []

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        calls.append(clock.now)
        if len(calls) == 1:
            clock.now += 0.1
            return _observation(None)
        clock.now = 1005.0
        raise subprocess.TimeoutExpired(["git", "fetch"], 0.2)

    monkeypatch.setattr(message_box, "observe", observe)
    code = tell_cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5)
    out = capsys.readouterr().out
    assert code == tell_cli.WAIT_UNDELIVERED and len(calls) == 2
    assert "確認時刻: " in out


def test_a_remote_without_an_upstream_is_unconfirmed(hosts) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-07を見直す")[1])
    git_repository.run_git(sender.notes, "branch", "--unset-upstream")

    code, out = sender.tell("--status", sent, "--wait", "1")

    assert code == tell_cli.WAIT_UNCONFIRMED and out.splitlines()[0] == "結果: 確認不能"


def test_an_unknown_id_is_a_usage_error_only_when_the_history_is_confirmed(hosts) -> None:
    """未知のIDは、確認できる履歴に無いと確かめた時だけ使用法の誤りにする。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    unknown = "msg-1765000000000000000-circe-1"
    assert sender.tell("--status", unknown, "--wait", "1")[0] == tell_cli.USAGE_ERROR

    git_repository.run_git(sender.notes, "branch", "--unset-upstream")
    code, out = sender.tell("--status", unknown, "--wait", "1")
    assert code == tell_cli.WAIT_UNCONFIRMED and "共有の受付に無い" not in out, "共有側を確かめずに不在と断定しない"

    git_repository.run_git(sender.notes, "remote", "remove", "origin")
    assert sender.tell("--status", unknown, "--wait", "1")[0] == tell_cli.USAGE_ERROR, "remoteが無ければ手元で確かめる"


def test_the_wait_limit_counts_from_the_command_entry(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """上限は保存先の解決を含めて入口から数え、解決で上限を過ぎたら照会せずに確認不能で終える。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-09を見直す")[1])
    locate = tell_cli.notes_location.default_private_notes

    def slow_locate(home: pathlib.Path) -> pathlib.Path | None:
        tell_cli.time.sleep(0.3)
        return locate(home)

    monkeypatch.setattr(tell_cli.notes_location, "default_private_notes", slow_locate)
    code, out = sender.tell("--status", sent, "--wait", "0.2")
    assert code == tell_cli.WAIT_UNCONFIRMED and "照会を終えられなかった" in out
    assert "上限を延ばして" in out and "同期の失敗を解消" not in out, "観測していない同期の失敗へ誘導しない"


def test_a_slow_first_query_still_leaves_a_query_within_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """初回の照会が上限の4割を要しても、残りで照会し、その間に付いた印を返す。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(tell_cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(tell_cli.time, "sleep", clock.sleep)
    mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", "euryale", NOW)
    calls: list[float] = []

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        calls.append(clock.now)
        clock.now += 4.0 if len(calls) == 1 else 0.1
        return _observation(mark if clock.now >= 1005.0 else None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert tell_cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 10) == tell_cli.WAIT_DELIVERED
    assert all(at < 1010.0 for at in calls)


def test_a_query_finished_after_the_deadline_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限を過ぎてから終えた照会は、正常に終えても結果に数えない。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(tell_cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(tell_cli.time, "sleep", clock.sleep)

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        clock.now += 6.0
        return _observation(None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert tell_cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5) == tell_cli.WAIT_UNCONFIRMED


@pytest.mark.parametrize("unreadable", ["missing", "file"])
def test_an_unreadable_explicit_private_notes_is_unconfirmed_not_an_unknown_id(hosts, unreadable: str) -> None:
    """保存先を読めない時はIDの誤りにせず確認不能を返す。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-11を見直す")[1])
    target = sender.root / "unmounted-private-notes"
    if unreadable == "file":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("not a repository", encoding="utf-8")
    sender.notes = target

    code, out = sender.tell("--status", sent, "--wait", "1")

    assert code == tell_cli.WAIT_UNCONFIRMED, out
    assert out.splitlines()[0] == "結果: 確認不能"
    assert "共有の受付に無い" not in out
    assert "AGENT_TOOLKIT_PRIVATE_NOTESの値を実在するprivate-notesへ直す" in out and "未配達とは報告しない" in out
    assert target.is_file() if unreadable == "file" else not target.exists()


def test_waiting_without_the_default_private_notes_is_unconfirmed_and_creates_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """省略時の保存先が未作成の時も、照会したとみなさず確認不能を返し、保存先を初期化しない。  pyfltr: allow-comment"""
    monkeypatch.delenv(wi_sync._private_notes.PRIVATE_NOTES_ENV, raising=False)
    storage = tmp_path / "storage"
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(storage))
    home = tmp_path / "home"
    home.mkdir()
    assert wi_sync._private_notes.default_private_notes(home) == storage / "private-notes"
    parser = argparse.ArgumentParser(exit_on_error=False)
    tell_cli.build_tell_parser(parser)

    code = tell_cli.cmd_tell(parser.parse_args(["--status", "msg-1765000000000000000-circe-1", "--wait", "1"]), home)

    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert code == tell_cli.WAIT_UNCONFIRMED, out
    assert out.splitlines()[0] == "結果: 確認不能" and "このホストにprivate-notesが無い" in out
    assert not storage.exists() and not any(home.iterdir())


_KEEP_CHECKING = ("待ち続ける", "スーパーバイザーが届ける", "照会し直す")


def _release_id(out: str) -> str:
    found = re.search(r"取り消し(release-\S+?)を受け付けた", out)
    assert found, out
    return found.group(1)


@pytest.fixture(name="no_waiting")
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_seconds: float) -> None:
        raise AssertionError("結果が決まった伝言を待った")

    monkeypatch.setattr(tell_cli.time, "sleep", fail)


@pytest.mark.usefixtures("no_waiting")
def test_a_release_before_any_mark_is_final_for_the_message_and_its_notice(hosts) -> None:
    """止まっている場所への伝言の取り消しは待たずに決まり、動かした後も届かない。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    sent = message_id(sender.tell("lane-12を止める", "--to", "euryale")[1])
    receipt = sender.tell("--release", sent)[1]
    notice = _release_id(receipt)
    outputs = [receipt]
    for ident, code, word in (
        (sent, tell_cli.WAIT_WITHDRAWN, "結果: 取り下げ"),
        (notice, tell_cli.WAIT_DELIVERED, "結果: 取り消し済み"),
    ):
        outputs.append(sender.tell("--status", ident)[1])
        assert "状態: 取り消し" in outputs[-1] and "未配達" not in outputs[-1] and "宛先" not in outputs[-1]
        waited, out = sender.tell("--status", ident, "--wait", "20")
        assert waited == code and out.splitlines()[0] == word
        outputs.append(out)
    assert not [(word, out) for out in outputs for word in _KEEP_CHECKING if word in out]
    assert all("確かめ直しは要らない" in out for out in (receipt, outputs[1], outputs[2], outputs[3]))

    receiver.start()
    assert receiver.deliver(NOW + 10) is None
    assert sender.tell("--status", sent, "--wait", "20")[0] == tell_cli.WAIT_WITHDRAWN
    # 動かした場所が知らせに付けた印で、決まった結果を覆さない。  # pyfltr: allow-comment
    code, out = sender.tell("--status", notice, "--wait", "20")
    assert code == tell_cli.WAIT_DELIVERED and out.splitlines()[0] == "結果: 取り消し済み"
    assert all("配達の印あり" not in text for text in (out, sender.tell("--status", notice)[1]))


def test_a_replacement_before_any_mark_points_to_the_message_that_will_arrive(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """元の伝言はすぐ取り下げで戻って最後の置き換えを示し、置き換えた伝言は印で判定する。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    sent = message_id(sender.tell("lane-12を止める", "--to", "euryale")[1])
    second = message_id(sender.tell("lane-13を止める", "--replace", sent)[1])
    last = message_id(sender.tell("lane-14を止める", "--replace", second)[1])
    for ident in (sent, second):
        code, out = sender.tell("--status", ident, "--wait", "20")
        assert code == tell_cli.WAIT_WITHDRAWN and out.splitlines()[0] == "結果: 取り下げ"
        assert f"代わりに{last}が届く" in out and f"--status {last}" in out
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 1.0)
    assert sender.tell("--status", last, "--wait", "1")[0] == tell_cli.WAIT_UNDELIVERED
    receiver.start()
    assert "lane-14を止める" in receiver.deliver(NOW + 10)
    assert sender.tell("--status", last, "--wait", "20")[0] == tell_cli.WAIT_DELIVERED


@pytest.mark.parametrize("replaced", [False, True])
def test_a_release_of_a_received_message_is_waited_for_until_it_arrives(
    hosts, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """届いた伝言の取り消しは、届いた後に未配達の置き換えを挟んでも、受け取った場所へ届くまで待てる。  pyfltr: allow-comment"""
    monkeypatch.setattr(tell_cli, "_WAIT_INTERVAL_SECONDS", 1.0)
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    sent = message_id(sender.tell("lane-12を止める")[1])
    receiver.deliver(NOW + 10)
    target = message_id(sender.tell("lane-13を止める", "--replace", sent)[1]) if replaced else sent
    receipt = sender.tell("--release", target)[1]
    notice = _release_id(receipt)
    assert "対象を受け取ったスーパーバイザーが届ける" in receipt
    code, out = sender.tell("--status", notice, "--wait", "1")
    assert code == tell_cli.WAIT_UNDELIVERED and "状態: 未配達" in out
    assert f"[{sent}]を取り消した" in receiver.deliver(NOW + 20)
    assert sender.tell("--status", notice, "--wait", "20")[0] == tell_cli.WAIT_DELIVERED


def test_the_final_wording_stays_true_when_a_release_crosses_a_mark(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """印のpushの直前に取り消しが入ると、示した文のとおり取り消しも同じ場所へ届く。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    sent = message_id(sender.tell("lane-12を止める")[1])
    real = message_box.read_messages
    shown: list[str] = []

    def read_then_release(notes: pathlib.Path) -> dict[str, dict[str, object]]:
        found = real(notes)
        if notes == receiver.notes and not shown:
            shown.append(sender.tell("--release", sent)[1])
            shown.append(sender.tell("--status", sent)[1])
        return found

    monkeypatch.setattr(message_box, "read_messages", read_then_release)
    body = receiver.deliver(NOW + 10)
    assert body is not None and "lane-12を止める" in body
    assert len(shown) == 2 and all("入れ違いに受け取った場所があれば、" in out for out in shown)
    assert f"[{sent}]を取り消した" in receiver.deliver(NOW + 20)
    assert sender.tell("--status", sent, "--wait", "20")[0] == tell_cli.WAIT_DELIVERED
