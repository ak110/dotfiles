"""`atk wi process-loop tell --status <ID> --wait <秒数>`が、配達の印か取り下げまで待ち、結果を4つに分けて返すこと。

2026-12-10、/interveneの担当が`--status`を手製のループで呼び、文面の推測を誤って印が付いた後も照会し続けた。
pyfltr: allow-comment
"""

# pylint: disable=protected-access,unused-import

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk.loop import cli, message_box
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step, message_id  # noqa: F401
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import storage_locations
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository

pytestmark = [
    pytest.mark.cpu_limit(
        2.0, reason="実Gitの複製とbareのremoteで、送り手とスーパーバイザーの取得・commit・pushを順に確かめる"
    ),
]


@pytest.fixture(autouse=True)
def _short_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_WAIT_INTERVAL_SECONDS", 0.01)


def _ahead(notes: pathlib.Path) -> int:
    return int(git_repository.run_git(notes, "rev-list", "--count", "@{u}..HEAD").stdout.strip())


def test_returns_the_mark_written_by_the_supervisor_between_queries(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """照会の間は排他を持たず、その間にスーパーバイザーが書いた印を次の照会で返して終わる。  pyfltr: allow-comment"""
    sender, receiver = hosts("circe", "euryale")
    supervisor = receiver.start()
    sent = message_id(sender.tell("lane-01を先に統合する")[1])
    real_sleep = cli.time.sleep
    delivered: list[str | None] = []

    def deliver_while_waiting(seconds: float) -> None:
        if not delivered:
            delivered.append(receiver.deliver(NOW + 10))
        real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(cli.time, "sleep", deliver_while_waiting)
    code, out = sender.tell("--status", sent, "--wait", "60")

    assert delivered and delivered[0] is not None and "lane-01を先に統合する" in delivered[0]
    assert code == cli.WAIT_DELIVERED
    lines = out.splitlines()
    assert lines[0] == "結果: 配達の印あり"
    assert "euryaleのスーパーバイザー" in out and supervisor.supervisor_id in out


def test_reports_undelivered_only_after_confirming_the_shared_history(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-02を止める")[1])
    # 取り下げの印はスーパーバイザーの取得で付く。取り消しただけの間は未配達で、取り消しのIDを添える。  # pyfltr: allow-comment
    release = re.search(r"取り消し(release-\S+?)を受け付けた", sender.tell("--release", sent)[1])
    # 上限は照会の同期を含むため、負荷が高くても最初の照会が終わる長さにし、照会の回数は間隔で抑える。  # pyfltr: allow-comment
    monkeypatch.setattr(cli, "_WAIT_INTERVAL_SECONDS", 1.0)

    code, out = sender.tell("--status", sent, "--wait", "3")

    assert code == cli.WAIT_UNDELIVERED
    assert out.splitlines()[0] == "結果: 上限まで未配達"
    assert release and f"取り消し・置き換え: {release.group(1)}" in out
    # 非0の終了は標準エラーへ失敗行と次の操作を書く（tellのヘルプの約束）。  # pyfltr: allow-comment
    assert "失敗: " in out and "次の操作: 未配達と報告する" in out


def test_reports_withdrawn(hosts) -> None:
    sender, receiver = hosts("circe", "euryale")
    receiver.start()
    sent = message_id(sender.tell("lane-03を見直す")[1])
    sender.tell("--release", sent)
    receiver.deliver(NOW + 10)

    code, out = sender.tell("--status", sent, "--wait", "60")

    assert code == cli.WAIT_WITHDRAWN
    assert out.splitlines()[0] == "結果: 取り下げ"
    assert "失敗: " in out and "次の操作: " in out


def test_a_failed_sync_is_unconfirmed_not_undelivered(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-04を見直す")[1])

    def fail(*_args: object, **_kwargs: object) -> message_box.Observation:
        raise OSError("remoteへ接続できない")

    monkeypatch.setattr(message_box, "observe", fail)
    code, out = sender.tell("--status", sent, "--wait", "0.2")

    assert code == cli.WAIT_UNCONFIRMED
    assert out.splitlines()[0] == "結果: 確認不能" and "remoteへ接続できない" in out
    assert "失敗: " in out and "未配達とは報告しない" in out


def test_unpushed_local_history_is_unconfirmed_and_waiting_does_not_push_it(hosts) -> None:
    """手元に未送信のcommitがあると共有側の印の有無を確かめられず確認不能になり、待つ間もそのcommitをpushしない。

    pyfltr: allow-comment
    """
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-05を見直す")[1])
    (sender.notes / "local.txt").write_text("未送信\n", encoding="utf-8")
    git_repository.run_git(sender.notes, "add", "local.txt")
    git_repository.run_git(sender.notes, "commit", "-q", "-m", "local")
    assert _ahead(sender.notes) == 1

    code, out = sender.tell("--status", sent, "--wait", "0.2")

    assert code == cli.WAIT_UNCONFIRMED
    assert out.splitlines()[0] == "結果: 確認不能"
    assert _ahead(sender.notes) == 1, "待つための照会は未送信のcommitをpushしない"


def test_unknown_id_and_wait_without_status_keep_the_usage_error(hosts) -> None:
    sender = hosts("circe")[0]
    code, out = sender.tell("--status", "msg-1765000000000000000-circe-1", "--wait", "1")
    assert code == cli.USAGE_ERROR and "共有の受付に無い" in out

    code, out = sender.tell("lane-06を見直す", "--wait", "1")
    assert code == cli.USAGE_ERROR and "--waitは--statusと一緒に渡す" in out


class _Clock:
    """`time.monotonic`と`time.sleep`を置き換える固定の時計。眠った分だけ進む。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _observation(mark: message_box.Mark | None, *, confirmed: bool = True) -> message_box.Observation:
    return message_box.Observation({"text": "伝言"}, mark, [], confirmed)


def test_a_short_wait_queries_again_just_before_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限が照会の間隔より短くても、上限の手前でもう一度照会し、その間に付いた印を返す。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    queried: list[float] = []
    mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", "euryale", NOW)

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        queried.append(clock.now)
        clock.now += 0.1
        return _observation(mark if clock.now >= 1001.0 else None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5) == cli.WAIT_DELIVERED
    assert len(queried) == 2 and queried[-1] < 1005.0


def test_no_finished_query_before_the_deadline_is_unconfirmed(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", cli.time.monotonic() - 1)
    out = capsys.readouterr().out
    assert code == cli.WAIT_UNCONFIRMED and out.splitlines()[0] == "結果: 確認不能" and "照会を終えられなかった" in out


def test_a_query_cut_off_by_the_deadline_keeps_the_last_finished_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """上限で打ち切られた最後の照会は数えず、前に共有側の履歴で印が無いと確かめた結果を未配達として返す。

    pyfltr: allow-comment
    """
    clock = _Clock()
    monkeypatch.setattr(cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    calls: list[float] = []

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        calls.append(clock.now)
        if len(calls) == 1:
            clock.now += 0.1
            return _observation(None)
        clock.now = 1005.0
        raise subprocess.TimeoutExpired(["git", "fetch"], 0.2)

    monkeypatch.setattr(message_box, "observe", observe)
    code = cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5)
    out = capsys.readouterr().out
    assert code == cli.WAIT_UNDELIVERED and len(calls) == 2
    assert "確認時刻: " in out


def test_a_remote_without_an_upstream_is_unconfirmed(hosts) -> None:
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-07を見直す")[1])
    git_repository.run_git(sender.notes, "branch", "--unset-upstream")

    code, out = sender.tell("--status", sent, "--wait", "1")

    assert code == cli.WAIT_UNCONFIRMED and out.splitlines()[0] == "結果: 確認不能"


def test_an_unknown_id_is_a_usage_error_only_when_the_history_is_confirmed(hosts) -> None:
    """未知のIDは、確認できる履歴に無いと確かめた時だけ使用法の誤りにする。

    remoteとupstreamがあれば共有側、remoteが無ければ手元が確認できる履歴で、どちらも終了コード2。
    remoteがあるのにupstreamが無い時は共有側を確かめられないため、同じ未知IDでも確認不能にする。
    pyfltr: allow-comment
    """
    sender = hosts("circe")[0]
    unknown = "msg-1765000000000000000-circe-1"
    assert sender.tell("--status", unknown, "--wait", "1")[0] == cli.USAGE_ERROR

    git_repository.run_git(sender.notes, "branch", "--unset-upstream")
    code, out = sender.tell("--status", unknown, "--wait", "1")
    assert code == cli.WAIT_UNCONFIRMED and "共有の受付に無い" not in out, "共有側を確かめずに不在と断定しない"

    git_repository.run_git(sender.notes, "remote", "remove", "origin")
    assert sender.tell("--status", unknown, "--wait", "1")[0] == cli.USAGE_ERROR, "remoteが無ければ手元で確かめる"


def test_waiting_does_not_run_the_legacy_migrations_and_an_actionable_sync_error_is_unconfirmed(
    hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待つ照会は旧形式の移行（commitとpushを伴う）を呼ばず、同期の対処を求める失敗は確認不能として返す。

    この試験は照会の反復の中の移行を観測する。待つ入口が保存先の準備（`ensure_environment`）を呼ばないことは
    `test_the_waiting_entry_does_not_prepare_the_storage_while_another_holds_the_locks`が観測する。
    pyfltr: allow-comment
    """
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-08を見直す")[1])
    migrations: list[str] = []
    in_query = [False]
    for name, owner in (("migrate_legacy_reservations", wi_sync), ("migrate_legacy_layout", wi_sync._atk_wi_legacy)):
        original = getattr(owner, name)

        def watched(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            if in_query[0]:
                migrations.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)
    query = message_box.observe

    def watched_query(*args: Any, **kwargs: Any) -> message_box.Observation:
        in_query[0] = True
        try:
            return query(*args, **kwargs)
        finally:
            in_query[0] = False

    monkeypatch.setattr(message_box, "observe", watched_query)
    code, out = sender.tell("--status", sent, "--wait", "3")
    assert code == cli.WAIT_UNDELIVERED, out
    assert migrations == [], "待つ照会で旧形式の移行を呼んだ"

    def conflicting(*_args: object, **_kwargs: object) -> None:
        raise ActionableError("取り込みが競合した", next_action="競合を解消する")

    monkeypatch.setattr(wi_sync, "pull_remote", conflicting)
    code, out = sender.tell("--status", sent, "--wait", "1")
    assert code == cli.WAIT_UNCONFIRMED and "取り込みが競合した" in out


def test_the_wait_limit_counts_from_the_command_entry(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """上限は保存先の解決を含めて入口から数え、解決で上限を過ぎたら照会せずに確認不能で終える。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-09を見直す")[1])
    locate = wi_sync.existing_environment

    def slow_locate(home: pathlib.Path) -> pathlib.Path | None:
        cli.time.sleep(0.3)
        return locate(home)

    monkeypatch.setattr(wi_sync, "existing_environment", slow_locate)
    began = cli.time.monotonic()
    code, out = sender.tell("--status", sent, "--wait", "0.2")
    assert code == cli.WAIT_UNCONFIRMED and "照会を終えられなかった" in out
    assert "上限を延ばして" in out and "同期の失敗を解消" not in out, "観測していない同期の失敗へ誘導しない"
    assert cli.time.monotonic() - began < 2.0


def test_a_slow_first_query_still_leaves_a_query_within_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """初回の照会が上限の4割を要しても、残りで照会し、その間に付いた印を返す。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(cli, "_WAIT_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", "euryale", NOW)
    calls: list[float] = []

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        calls.append(clock.now)
        clock.now += 4.0 if len(calls) == 1 else 0.1
        return _observation(mark if clock.now >= 1005.0 else None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 10) == cli.WAIT_DELIVERED
    assert all(at < 1010.0 for at in calls)


def test_a_query_finished_after_the_deadline_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限を過ぎてから終えた照会は、正常に終えても結果に数えない。  pyfltr: allow-comment"""
    clock = _Clock()
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)

    def observe(*_args: object, **_kwargs: object) -> message_box.Observation:
        clock.now += 6.0
        return _observation(None)

    monkeypatch.setattr(message_box, "observe", observe)
    assert cli._tell_wait(pathlib.Path("notes"), "msg-1-x-1", clock.now + 5) == cli.WAIT_UNCONFIRMED


def test_the_waiting_entry_does_not_prepare_the_storage_while_another_holds_the_locks(
    hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待つ入口は保存先の準備（初期化・計画ロックの除外の登録・旧配置の移行）をせず、排他の保持中も上限で確認不能を返す。

    単発の照会の入口は従来どおり準備する。照会の反復の中の移行は
    `test_waiting_does_not_run_the_legacy_migrations_and_an_actionable_sync_error_is_unconfirmed`が観測する。
    pyfltr: allow-comment
    """
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-10を見直す")[1])
    legacy = sender.notes / "inbox"
    legacy.mkdir()
    prepared: list[pathlib.Path] = []
    prepare = wi_sync.ensure_environment

    def watched_prepare(home: pathlib.Path) -> pathlib.Path:
        prepared.append(home)
        return prepare(home)

    monkeypatch.setattr(wi_sync, "ensure_environment", watched_prepare)
    monkeypatch.setattr(wi_sync, "migrate_legacy_layout", lambda *_args, **_kwargs: None)
    began = cli.time.monotonic()
    with wi_sync.repo_lock(sender.notes):
        code, out = sender.tell("--status", sent, "--wait", "0.3")
    assert code == cli.WAIT_UNCONFIRMED, out
    assert prepared == [] and legacy.is_dir(), "待つ入口は保存先の準備をしない"
    assert cli.time.monotonic() - began < 2.0
    sender.tell("--status", sent)
    assert len(prepared) == 1, "単発の照会の入口は従来どおり準備する"


@pytest.mark.parametrize("unreadable", ["missing", "file"])
def test_an_unreadable_explicit_private_notes_is_unconfirmed_not_an_unknown_id(hosts, unreadable: str) -> None:
    """明示した保存先が消えたかディレクトリでない時は、実在する伝言でも受付に無いと断定せず確認不能を返す。

    共有側の履歴を読んでいないため、使用法の誤り（確認済みの不在）にせず、保存先を直す次の操作を出し、保存先を作らない。
    pyfltr: allow-comment
    """
    sender = hosts("circe")[0]
    sent = message_id(sender.tell("lane-11を見直す")[1])
    target = sender.root / "unmounted-private-notes"
    if unreadable == "file":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("not a repository", encoding="utf-8")
    sender.notes = target

    code, out = sender.tell("--status", sent, "--wait", "1")

    assert code == cli.WAIT_UNCONFIRMED, out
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
    cli.build_tell_parser(parser)

    code = cli.cmd_tell(parser.parse_args(["--status", "msg-1765000000000000000-circe-1", "--wait", "1"]), home)

    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert code == cli.WAIT_UNCONFIRMED, out
    assert out.splitlines()[0] == "結果: 確認不能" and "このホストにprivate-notesが無い" in out
    assert not storage.exists() and not any(home.iterdir())


def test_sending_keeps_the_legacy_migrations_of_the_full_pull(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    """送信（`post`）は従来どおり旧形式の移行を含む取得を使う。  pyfltr: allow-comment"""
    sender = hosts("circe")[0]
    called: list[str] = []
    original = wi_sync.migrate_legacy_reservations

    def watched(*args: Any, **kwargs: Any) -> Any:
        called.append("reservations")
        return original(*args, **kwargs)

    monkeypatch.setattr(wi_sync, "migrate_legacy_reservations", watched)
    code, _out = sender.tell("lane-11を見直す")
    assert code == 0 and called
