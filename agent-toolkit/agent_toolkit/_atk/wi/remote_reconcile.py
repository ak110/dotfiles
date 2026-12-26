from __future__ import annotations

import argparse
import datetime
import pathlib
import subprocess
from collections.abc import Callable, Iterable

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.loop_state import place_status as _place_status
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.ssh import config_access

REMOTE_OPERATION = "atk wi list --count"
TIMEOUT_SECONDS = 180
CONFIRM_SECONDS = 60.0
_CONNECTION_ACTION = "接続先とremote_hostsの設定を確かめて再実行する"
_UNKNOWN_PROBLEM = ("理由は不明", _CONNECTION_ACTION)

type Runner = Callable[[str, str, int], subprocess.CompletedProcess[bytes]]


def other_host_items(
    private_notes: pathlib.Path, *, now: datetime.datetime, observer: _lease.Observer
) -> dict[_place.Place, list[str]]:
    owners: dict[_place.Place, list[str]] = {}
    for name, (holder, status) in sorted(_lease.statuses(private_notes, now=now, observer=observer).items()):
        if status is _lease.Status.OTHER_HOST:
            owners.setdefault(holder.place, []).append(name)
    return owners


def match_hosts(
    owners: Iterable[_place.Place], remote_hosts: Iterable[str]
) -> tuple[dict[_place.Place, list[_place_status.RemoteState]], list[_place_status.RemoteState]]:
    """所有者ごとの当たる接続先（なければ空）と、最後まで答えなかった接続先を返す。
    `remote_hosts`の値はSSHの別名のことがあり、同じPCのWindowsとWSLは同じ名前を名乗るため、接続先へ照会し、相手が名乗
    った名前とOSの種類で当てる。 pyfltr: allow-comment(外部制約)
    """
    owners = list(owners)
    states = _place_status.remote_states(list(remote_hosts))
    answered = [state for state in states if state.state != _place_status.UNANSWERED]
    silent = [state for state in states if state.state == _place_status.UNANSWERED]
    if silent and any(not any(state.at(owner) for state in answered) for owner in owners):
        # 最初の照会は画面にも使う短い上限で、混んだ場所では間に合わない。別名の接続先は、名前を聞くまで当てられない。
        # pyfltr: allow-comment(判断の理由)
        states = _place_status.remote_states([state.host for state in silent], timeout=CONFIRM_SECONDS)
        answered += [state for state in states if state.state != _place_status.UNANSWERED]
        silent = [state for state in states if state.state == _place_status.UNANSWERED]
    matched = {
        owner: [state for state in answered if state.at(owner)] or [state for state in silent if state.at(owner)]
        for owner in owners
    }
    return matched, silent


def _default_runner(host: str, operation: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
    return config_access.run_remote_atk(host, operation, timeout=timeout)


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
            f"remote_hostsの設定を読めない（{error}）",
            next_action=for_error(error, known="atk config get remote_hostsで値を確かめる"),
        )
        return 1
    failed: list[tuple[str, str]] = []
    done: list[str] = []
    matched, silent = match_hosts(owners, remote_hosts)
    for owner, states in matched.items():
        names = "、".join(owners[owner])
        if not states and silent:
            for state in silent:
                reason, action = state.problem or _UNKNOWN_PROBLEM
                failed.append(
                    (f"{owner}（{names}）: 答えた接続先には当たらず、{state.host}の場所の名前の照会は{reason}", action)
                )
        elif not states:
            failed.append((f"{owner}（{names}）: どの接続先の場所にも当たらない", _CONNECTION_ACTION))
        for state in states:
            where = f"{owner}（{names}）: {state.host}"
            try:
                result = runner(state.host, REMOTE_OPERATION, TIMEOUT_SECONDS)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failed.append((f"{where}で照合を実行できない（{type(error).__name__}: {error}）", _CONNECTION_ACTION))
                continue
            if result.returncode != 0:
                reason = config_access.failure_reason(result)
                failed.append(
                    (f"{where}の`{REMOTE_OPERATION}`が終了コード{result.returncode}で失敗した（{reason}）", _CONNECTION_ACTION)
                )
                continue
            if state.state == _place_status.UNANSWERED:
                reason, action = state.problem or _UNKNOWN_PROBLEM
                failed.append((f"{where}で照合したが、場所の名前の照会は{reason}ため、所有者の場所かは確かめていない", action))
            else:
                done.append(f"{owner}（{state.host}）")
    if done:
        _outcome.report_success(
            f"所有者のホストで照合した: {'、'.join(done)}。所有者が終わっていた項目は、そのホストがinboxへ戻した"
            "（atk wi listで結果を読む）"
        )
    if failed:
        _outcome.report_failure(
            "所有者の場所で照合できたと確かめられない（このホストからは戻していない）: "
            + "；".join(text for text, _ in failed),
            next_action="。".join(dict.fromkeys(action for _, action in failed)) + "。確かめられない間は戻さずに待つ",
            check=Check.OWNER,
        )
        return 1
    return 0
