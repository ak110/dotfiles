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
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.loop import place_status as _place_status
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._common.rejection import Check

REMOTE_OPERATION = "atk wi list --count"
"""所有者のホストで照合を起こす操作。`atk wi list`は一覧の前に所有の照合を行い、件数だけを返す。  pyfltr: allow-comment"""
TIMEOUT_SECONDS = 180
"""所有者のホストの照合が、private-notesの同期と戻した項目のpushを終えるまでの上限。  pyfltr: allow-comment"""

type Runner = Callable[[str, str, int], subprocess.CompletedProcess[bytes]]


def other_host_items(
    private_notes: pathlib.Path, *, now: datetime.datetime, observer: _lease.Observer
) -> dict[_place.Place, list[str]]:
    """別の場所が所有する処理中の項目を、所有者の場所ごとに返す。  pyfltr: allow-comment"""
    owners: dict[_place.Place, list[str]] = {}
    for name, (holder, status) in sorted(_lease.statuses(private_notes, now=now, observer=observer).items()):
        if status is _lease.Status.OTHER_HOST:
            owners.setdefault(holder.place, []).append(name)
    return owners


def match_hosts(
    owners: Iterable[_place.Place], remote_hosts: Iterable[str]
) -> dict[_place.Place, list[_place_status.RemoteState]]:
    """所有者の場所ごとに、照合を頼む接続先を返す。当たる接続先がなければ空。  pyfltr: allow-comment

    `remote_hosts`の値はSSHの別名のことがあり、同じPCのWindowsとWSLは同じ名前を名乗るため、接続先へ照会し、
    相手が名乗った名前とOSの種類で当てる。旧版の記録などで1つに決まらなければ、当たる全ての接続先へ頼む。
    応答した接続先に当たらなければ、応答しない接続先を`remote_hosts`の値で当てる。
    """
    states = _place_status.remote_states(list(remote_hosts))
    answered = [state for state in states if state.state != _place_status.UNANSWERED]
    silent = [state for state in states if state.state == _place_status.UNANSWERED]
    return {
        owner: [state for state in answered if state.at(owner)] or [state for state in silent if state.at(owner)]
        for owner in owners
    }


def _default_runner(host: str, operation: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
    # pyfltr: allow-comment 接続とWindowsでの非昇格の実行は、設定画面が他のホストのatkを操作する経路と同じものを使う。
    from agent_toolkit._atk.serve import settings_routes  # noqa: PLC0415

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
    for owner, states in match_hosts(owners, remote_hosts).items():
        names = "、".join(owners[owner])
        if not states:
            failed.append(f"{owner}（{names}）: 応答した接続先の場所にも、応答しない接続先のremote_hostsの値にも当たらない")
        for state in states:
            where = f"{owner}（{names}）: {state.host}"
            try:
                result = runner(state.host, REMOTE_OPERATION, TIMEOUT_SECONDS)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failed.append(f"{where}で照合を実行できない（{type(error).__name__}: {error}）")
                continue
            if result.returncode != 0:
                failed.append(f"{where}の`{REMOTE_OPERATION}`が終了コード{result.returncode}で失敗した")
            elif state.state == _place_status.UNANSWERED:
                failed.append(f"{where}で照合したが、稼働の照会に応答せず、所有者の場所かは確かめていない")
            else:
                done.append(f"{owner}（{state.host}）")
    if done:
        _outcome.report_success(
            f"所有者のホストで照合した: {'、'.join(done)}。所有者が終わっていた項目は、そのホストがinboxへ戻した"
            "（atk wi listで結果を読む）"
        )
    if failed:
        _outcome.report_failure(
            "所有者の場所で照合できたと確かめられない（このホストからは戻していない）: " + "；".join(failed),
            next_action="接続先とremote_hostsの設定を確かめて再実行する。届かない間は戻さずに待つ",
            check=Check.OWNER,
        )
        return 1
    return 0
