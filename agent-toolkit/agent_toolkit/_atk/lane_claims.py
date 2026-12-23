"""レーンへ割り当てたWIの着手と、割り当てをやめたWIの返却。  pyfltr: allow-comment

割り当ての登録はその場所にしか無く、別の場所からは未割当に見える。
着手（`processing`と所有）は全部の場所へ同期されるため、割り当てる操作の中で着手し、同じWIを別の場所が取らないようにする。
担当は`atk wi start-processing`で所有を引き継ぐ。
"""

from __future__ import annotations

import collections.abc
import dataclasses
import datetime
import pathlib
import subprocess
import typing

from agent_toolkit._atk import lane_merge_groups, outcome
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop import drain
from agent_toolkit._atk.wi import branches, deferred_merge, entries, readiness
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import private_notes
from agent_toolkit._common.rejection import Check

_ATTEMPTS = 3
"""他の場所の着手と競合した時に、状態を読み直して選び直す回数。  pyfltr: allow-comment"""

_STARTABLE_WAITS = frozenset({"dependency-unmet-internal"})
"""割り当てれば着手してよい待ち。同じリポジトリの先行を待つ項目を指す。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Claims:
    """割り当てたWIごとの着手の結果。

    `taken`は別の会話か場所が所有していて割り当てから外すWI、`not_started`は待ちや終了などで着手せずに割り当てへ残すWI、
    `held`は操作する側が既に処理中にしているWIである。
    pyfltr: allow-comment
    """

    started: tuple[str, ...] = ()
    not_started: tuple[tuple[str, str], ...] = ()
    taken: tuple[tuple[str, str], ...] = ()
    held: tuple[str, ...] = ()

    def result(self) -> dict[str, typing.Any]:
        return {
            "started_wis": list(self.started),
            "not_started_wis": [{"wi": name, "reason": reason} for name, reason in self.not_started],
            "dropped_wis": [{"wi": name, "reason": reason} for name, reason in self.taken],
        }


def _plan(
    notes: pathlib.Path, names: list[str], callers: frozenset[str], returned: collections.abc.Set[str] = frozenset()
) -> Claims:
    with _wi_sync.repo_lock(notes):
        _wi_sync.pull(notes)
        return _snapshot(notes, names, callers, returned)


def _snapshot(
    notes: pathlib.Path, names: list[str], callers: frozenset[str], returned: collections.abc.Set[str] = frozenset()
) -> Claims:
    """呼び出し側の排他区間内で所有・状態・待ちを同じ版から読む。

    待ちは`atk wi process-loop candidates`と同じく系統の登録も読んで求め、未登録の系統を指すWIは同じ理由で着手しない。
    pyfltr: allow-comment
    """
    found, _ = entries.read_named_entries(notes, [(name, name) for name in names], target_repo=None)
    foreign = _lane_records.foreign_holders(names, callers)
    available = {path.name: text for path, _, text, _, _ in found if path.name not in foreign}
    states = {path.name: state for path, _repo, _text, state, _kind in found}
    inbox = {name for name in names if states.get(name) == WI_STATE_INBOX}
    waits = readiness.calculate_readiness(notes, None, branch_settings=branches.registry()).blocked_reasons if inbox else {}
    started, not_started = [], []
    for name in names:
        if name in foreign or states.get(name) == WI_STATE_PROCESSING:
            continue
        reason = waits.get(name) if name in inbox else states.get(name, "キューに無い")
        if reason is None or (name in inbox and name not in returned and reason in _STARTABLE_WAITS):
            started.append(name)
        else:
            not_started.append((name, reason))
    untouched = {name for name, _reason in not_started if name in returned}
    lane_merge_groups.require_complete(notes, {name: text for name, text in available.items() if name not in untouched})
    held = tuple(name for name in names if name not in foreign and states.get(name) == WI_STATE_PROCESSING)
    return Claims(tuple(started), tuple(not_started), tuple(sorted(foreign.items())), held)


def _inherit(notes: pathlib.Path, names: list[str], callers: frozenset[str]) -> None:
    """終わった担当から操作する会話が引き継ぐ所有のidを控え、割り当てた後の担当の着手と返却を通す。  pyfltr: allow-comment"""
    for name, holder in _lease.current_leases(notes, names).items():
        if _lease.inherited(holder, callers):
            _lease.remember(notes, (name,), holder.id)


def claim(
    names: collections.abc.Iterable[str],
    callers: frozenset[str],
    *,
    requested: collections.abc.Set[str] = frozenset(),
    returned: collections.abc.Set[str] = frozenset(),
) -> Claims:
    """割り当てるWIのうち`inbox`で着手できるものを`processing`にする。

    `requested`は今回新しく割り当てるWIで、その全てを他が所有していれば割り当てる意味が無いため失敗する。
    `returned`は前の統合で処置を終えたWIで、上流を待って戻したものに早く着手しないよう、待ちがあれば着手しない。
    pyfltr: allow-comment
    """
    notes = private_notes.default_private_notes()
    targets = sorted(set(names))
    if not targets or not notes.is_dir():
        return Claims()
    for attempt in range(1, _ATTEMPTS + 1):
        plan = _plan(notes, targets, callers, returned)
        taken = {name for name, _reason in plan.taken}
        if taken and (needed := requested or set(targets) - returned) and needed <= taken:
            raise ValueError(
                Check.OWNER.explain(
                    f"割り当てるWIを別の会話か場所が処理中: {'、'.join(reason for _name, reason in plan.taken)}。"
                    "そのWIを除いて選び直し、同じ操作を再実行する"
                )
            )
        _inherit(notes, targets, callers)
        if not plan.started:
            return plan
        drain.require_assignable(plan.started)
        now = datetime.datetime.now()
        owner = _lease.acquire(now)
        try:
            transitions.transition_entries(
                notes,
                action="start-processing",
                filenames=list(plan.started),
                now=now,
                actor_is_agent=is_agent_environment(),
                lease=owner,
                validate_start=lambda expected=plan: _snapshot(notes, targets, callers, returned) == expected,
            )
        except (subprocess.CalledProcessError, ValueError, SystemExit) as error:
            # 読んだ後に他の場所が着手したか同期が進んだ時は、状態を読み直して選び直す。  # pyfltr: allow-comment
            if attempt == _ATTEMPTS:
                raise ValueError(f"割り当てるWIに着手できない: {error}。`atk wi list`で状態を確かめて再実行する") from error
            continue
        _lease.remember(notes, plan.started, owner.id)
        return plan
    raise AssertionError("到達しない")


def release(names: collections.abc.Iterable[str], callers: frozenset[str]) -> list[str]:
    """割り当てをやめたWIのうち、操作する会話が所有する`processing`の項目を`inbox`へ戻し、戻した名前を返す。

    統合を終えて公開後の観測だけを待つ項目は、観測の担当が所有を使うため戻さない。
    担当が引き継いだ項目は試して戻したものとして、通常の差し戻しと同じ記録を残す。
    割り当ての変更は済んでいるため、戻せなくても警告だけを出す。  pyfltr: allow-comment
    """
    notes = private_notes.default_private_notes()
    targets = sorted(set(names))
    if not targets or not notes.is_dir():
        return []
    _inherit(notes, targets, callers)
    holders = _lease.current_leases(notes, targets)
    held = set(holders) - set(_lane_records.foreign_holders(targets, callers))
    found, _ = entries.read_named_entries(notes, [(name, name) for name in targets], target_repo=None)
    returning = sorted(
        path.name for path, _, text, _, _ in found if path.name in held and not deferred_merge.observation_only(text)
    )
    returned: list[str] = []
    for unassigned in (True, False):
        names_to_return = [name for name in returning if (holders[name].session in callers) is unassigned]
        if not names_to_return:
            continue
        try:
            transitions.transition_entries(
                notes,
                action="return-to-inbox",
                filenames=names_to_return,
                now=datetime.datetime.now(),
                actor_is_agent=is_agent_environment(),
                unassigned=unassigned,
            )
        except (subprocess.CalledProcessError, OSError, ValueError, SystemExit) as error:
            outcome.report_warning(
                f"割り当てから外したWIをinboxへ戻せなかった（{'、'.join(names_to_return)}: {error}）",
                next_action=f"`atk wi return-to-inbox {' '.join(names_to_return)}`を実行してください",
                source="lane-claim-release",
            )
            continue
        returned.extend(names_to_return)
    return sorted(returned)
