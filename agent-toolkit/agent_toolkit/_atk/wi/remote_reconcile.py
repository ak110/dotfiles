"""`atk wi reconcile-remote`: 別ホストが所有する処理中の項目を、所有者のホストの照合で確かめさせる。  pyfltr: allow-comment

所有者の判定は所有者のホストだけが行う（`lease.judge`）。このホストからは他のホストの所有を書き換えず、
`remote_hosts`の該当するホストで`atk wi list`を実行させ、そのホストの照合（`lease.reconcile`）に戻させる。
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import subprocess
from collections.abc import Callable, Iterable

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import lease as _lease

REMOTE_OPERATION = "atk wi list --count"
"""所有者のホストで照合を起こす操作。`atk wi list`は一覧の前に所有の照合を行い、件数だけを返す。  pyfltr: allow-comment"""
TIMEOUT_SECONDS = 180
"""所有者のホストの照合が、private-notesの同期と戻した項目のpushを終えるまでの上限。  pyfltr: allow-comment"""

type Runner = Callable[[str, str, int], subprocess.CompletedProcess[bytes]]


def _host_key(name: str) -> str:
    """`user@host.example`と`host`を同じホストとして比べる。  pyfltr: allow-comment"""
    return name.rsplit("@", 1)[-1].split(".", 1)[0].lower()


def other_host_items(private_notes: pathlib.Path, *, now: datetime.datetime, observer: _lease.Observer) -> dict[str, list[str]]:
    """別のホストが所有する処理中の項目を、所有者のホスト名ごとに返す。  pyfltr: allow-comment"""
    owners: dict[str, list[str]] = {}
    for name, (holder, status) in sorted(_lease.statuses(private_notes, now=now, observer=observer).items()):
        if status is _lease.Status.OTHER_HOST:
            owners.setdefault(holder.host, []).append(name)
    return owners


def match_hosts(owners: Iterable[str], remote_hosts: Iterable[str]) -> dict[str, str | None]:
    """所有者のホスト名ごとに、接続に使う`remote_hosts`の値を返す。対応する値がなければNone。  pyfltr: allow-comment"""
    entries = list(remote_hosts)
    return {owner: next((entry for entry in entries if _host_key(entry) == _host_key(owner)), None) for owner in owners}


def _default_runner(host: str, operation: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
    # pyfltr: allow-comment 接続とWindowsでの非昇格の実行は、設定画面が他のホストのatkを操作する経路と同じものを使う。
    from agent_toolkit._atk.serve import settings_routes  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return settings_routes.run_remote_atk(host, operation, timeout=timeout)


def cmd_reconcile_remote(
    _args: argparse.Namespace,
    private_notes: pathlib.Path,
    now: datetime.datetime,
    *,
    runner: Runner = _default_runner,
) -> int:
    owners = other_host_items(private_notes, now=now, observer=_lease.observer())
    if not owners:
        _outcome.report_success("別のホストが所有する処理中の項目は無い")
        return 0
    try:
        remote_hosts = _config.parse_remote_hosts(_config.resolve_mutable_setting("remote_hosts"))
    except ValueError as error:
        _outcome.report_failure(
            f"remote_hostsの設定を読めない（{error}）", next_action="atk config get remote_hostsで値を確かめる"
        )
        return 1
    failed: list[str] = []
    done: list[str] = []
    for owner, entry in match_hosts(owners, remote_hosts).items():
        names = "、".join(owners[owner])
        if entry is None:
            failed.append(f"{owner}（{names}）: remote_hostsに対応する接続先が無い")
            continue
        try:
            result = runner(entry, REMOTE_OPERATION, TIMEOUT_SECONDS)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failed.append(f"{owner}（{names}）: {entry}で照合を実行できない（{type(error).__name__}: {error}）")
            continue
        if result.returncode != 0:
            failed.append(f"{owner}（{names}）: {entry}の`{REMOTE_OPERATION}`が終了コード{result.returncode}で失敗した")
            continue
        done.append(f"{owner}（{entry}）")
    if done:
        _outcome.report_success(
            f"所有者のホストで照合した: {'、'.join(done)}。所有者が終わっていた項目は、そのホストがinboxへ戻した"
            "（atk wi listで結果を読む）"
        )
    if failed:
        _outcome.report_failure(
            "所有者のホストで照合できなかった項目は戻していない: " + "；".join(failed),
            next_action="接続先とremote_hostsの設定を確かめて再実行する。届かない間は戻さずに待つ",
        )
        return 1
    return 0
