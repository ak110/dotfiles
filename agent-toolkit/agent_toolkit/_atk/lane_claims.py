"""割り当ての登録はその場所にしか無く、別の場所からは未割当に見える。
着手（`processing`と所有）は全部の場所へ同期されるため、割り当てる操作の中で着手し、同じWIを別の場所が取らな
いようにする。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections.abc
import dataclasses
import datetime
import pathlib
import subprocess
import types
import typing

from agent_toolkit._atk import git_sync, lane_handoff_draft, lane_merge_groups, outcome
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.wi import branches, entries, frontmatter, readiness
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import private_notes
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

_ATTEMPTS = 3

_STARTABLE_WAITS = frozenset({"dependency-unmet-internal"})
_HANDED_OFF = "このレーンが渡した変更の取り込み待ち"


@dataclasses.dataclass(frozen=True)
class Claims:
    started: tuple[str, ...] = ()
    not_started: tuple[tuple[str, str], ...] = ()
    taken: tuple[tuple[str, str], ...] = ()

    def result(self) -> dict[str, typing.Any]:
        return {
            "started_wis": list(self.started),
            "not_started_wis": [{"wi": name, "reason": reason} for name, reason in self.not_started],
            "dropped_wis": [{"wi": name, "reason": reason} for name, reason in self.taken],
        }


def handed_off(record: dict[str, typing.Any]) -> dict[str, str]:
    """このレーンがブランチで渡したか、渡したことがありうるWIと、そのブランチの名前の頭を返す。

    渡したWIは処置の記録を持たず、割当では未処置に見える。
    着手すると、マージキューが、渡したブランチを取り込めなくなる。
    記録には最後の受け渡しだけが残るため、それより前に渡したWIは、その時の割当とブランチの名前の形で見分ける。
    pyfltr: allow-comment(判断の理由)
    """
    handoffs = [handoff for key in ("handoff", "handoff_pending") if (handoff := record.get(key))]
    earlier = {name: lane_handoff_draft.branch_prefix(record) for handoff in handoffs for name in handoff.get("wis", ())}
    return earlier | {
        name: handoff["merge_branch"] for handoff in handoffs if handoff.get("merge_branch") for name in handoff["finished"]
    }


def _queued_branch(text: str, prefix: str | None) -> str | None:
    branch = (frontmatter.parse_frontmatter(text) or ({}, ""))[0].get("merge_branch")
    return str(branch) if prefix is not None and branch and str(branch).startswith(prefix) else None


def waiting(record: dict[str, typing.Any]) -> dict[str, str]:
    """渡して取り込みを待つWIと、渡したブランチを返す。統合先に入っても、取り込み担当が採否を終えるまで含む。
    pyfltr: allow-comment(判断の理由)
    """
    handed = handed_off(record)
    names = [(name, name) for name in _lane_records.allocation(record)["remaining_wis"] if name in handed]
    if not names:
        return {}
    found, _ = entries.read_named_entries(private_notes.default_private_notes(), names, target_repo=None)
    return {path.name: branch for path, _, text, _, _ in found if (branch := _queued_branch(text, handed[path.name]))}


def active(record: dict[str, typing.Any]) -> set[str]:
    """このレーンが今も担当するWIを返す。所有・扱い・返却・割り当て直しの判定は、どれもこれで決める。
    処置を終えたWIと、渡して取り込みを待つWIは、別のレーンか会話が処理していることがある。 pyfltr: allow-comment(判断の理由)
    """
    return _lane_records.held_wis(record) - waiting(record).keys()


def _plan(notes: pathlib.Path, names: list[str], callers: frozenset[str], handed: collections.abc.Mapping[str, str]) -> Claims:
    with _wi_sync.repo_lock(notes):
        _wi_sync.pull(notes)
        return _snapshot(notes, names, callers, handed)


def _snapshot(
    notes: pathlib.Path,
    names: list[str],
    callers: frozenset[str],
    handed: collections.abc.Mapping[str, str] = types.MappingProxyType({}),
) -> Claims:
    found, _ = entries.read_named_entries(notes, [(name, name) for name in names], target_repo=None)
    queued = {path.name for path, _, text, _, _ in found if _queued_branch(text, handed.get(path.name))}
    foreign = _lane_records.foreign_holders([name for name in names if name not in queued], callers)
    available = {path.name: text for path, _, text, _, _ in found if path.name not in foreign}
    lane_merge_groups.require_complete(notes, available)
    states = {path.name: state for path, _repo, _text, state, _kind in found}
    inbox = {name for name in names if states.get(name) == WI_STATE_INBOX}
    waits = readiness.calculate_readiness(notes, None, branch_settings=branches.registry()).blocked_reasons if inbox else {}
    started, not_started = [], []
    for name in names:
        if name in foreign or states.get(name) == WI_STATE_PROCESSING:
            continue
        if name in queued and name in inbox:
            not_started.append((name, _HANDED_OFF))
            continue
        reason = waits.get(name) if name in inbox else states.get(name, "キューに無い")
        if reason is None or (name in inbox and reason in _STARTABLE_WAITS):
            started.append(name)
        else:
            not_started.append((name, reason))
    return Claims(tuple(started), tuple(not_started), tuple(sorted(foreign.items())))


def _inherit(notes: pathlib.Path, names: list[str], callers: frozenset[str]) -> None:
    for name, holder in _lease.current_leases(notes, names).items():
        if _lease.inherited(holder, callers):
            _lease.remember(notes, (name,), holder.id)


def _require_available(plan: Claims, targets: list[str], requested: collections.abc.Set[str]) -> None:
    taken = {name for name, _reason in plan.taken}
    if taken and (requested or set(targets)) <= taken:
        raise ValueError(
            Check.OWNER.explain(
                f"割り当てるWIを別の会話か場所が処理中: {'、'.join(reason for _name, reason in plan.taken)}。"
                "そのWIを除いて選び直し、同じ操作を再実行する"
            )
        )


def preview(
    names: collections.abc.Iterable[str],
    callers: frozenset[str],
    *,
    handed: collections.abc.Mapping[str, str] = types.MappingProxyType({}),
) -> Claims:
    notes = private_notes.default_private_notes()
    targets = sorted(set(names))
    if not targets or not notes.is_dir():
        return Claims()
    plan = _plan(notes, targets, callers, handed)
    _require_available(plan, targets, frozenset())
    if plan.started:
        drain.require_assignable(plan.started)
    return plan


def claim(
    names: collections.abc.Iterable[str],
    callers: frozenset[str],
    *,
    validate: collections.abc.Callable[[Claims], None] | None = None,
    requested: collections.abc.Set[str] = frozenset(),
    handed: collections.abc.Mapping[str, str] = types.MappingProxyType({}),
) -> Claims:
    notes = private_notes.default_private_notes()
    targets = sorted(set(names))
    if not targets or not notes.is_dir():
        return Claims()
    for attempt in range(1, _ATTEMPTS + 1):
        starting = False
        try:
            # 選んでから着手を送るまで排他を手放さない。別の場所の更新は送信の拒否で分かり、同期からやり直す。
            # 未送信の着手を先に送ると、送信だけができない間のやり直しが、自分の着手を読む前に失敗する。
            # pyfltr: allow-comment(判断の理由)
            with _wi_sync.DEFAULT_STORAGE.mutation(notes) as mutation:
                plan = _snapshot(notes, targets, callers, handed)
                _require_available(plan, targets, requested)
                if validate is not None:
                    validate(plan)
                _inherit(notes, targets, callers)
                if not plan.started:
                    return plan
                drain.require_assignable(plan.started)
                now = datetime.datetime.now()
                owner = _lease.acquire(now)
                starting = True
                transitions.transition_entries(
                    notes,
                    action="start-processing",
                    filenames=list(plan.started),
                    now=now,
                    actor_is_agent=is_agent_environment(),
                    lease=owner,
                    held=mutation,
                )
        except _wi_sync.ClaimEditConflict:
            raise
        except (subprocess.CalledProcessError, ValueError, SystemExit) as error:
            if not starting:
                raise
            if attempt == _ATTEMPTS:
                if isinstance(error, git_sync.ClaimRefusedError):
                    _git_command.forward_output(error)
                raise ValueError(f"割り当てるWIに着手できない: {error}。`atk wi list`で状態を確かめて再実行する") from error
            continue
        _lease.remember(notes, plan.started, owner.id)
        return plan
    raise AssertionError("到達しない")


def release(names: collections.abc.Iterable[str], callers: frozenset[str]) -> list[str]:
    notes = private_notes.default_private_notes()
    targets = sorted(set(names))
    if not targets or not notes.is_dir():
        return []
    _inherit(notes, targets, callers)
    holders = _lease.current_leases(notes, targets)
    held = set(holders) - set(_lane_records.foreign_holders(targets, callers))
    found, _ = entries.read_named_entries(notes, [(name, name) for name in targets], target_repo=None)
    returning = sorted(path.name for path, *_ in found if path.name in held)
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
                next_action=for_error(error, known=f"`atk wi return-to-inbox {' '.join(names_to_return)}`を実行してください"),
                source="lane-claim-release",
            )
            continue
        returned.extend(names_to_return)
    return sorted(returned)
