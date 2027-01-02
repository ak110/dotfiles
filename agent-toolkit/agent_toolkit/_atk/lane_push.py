from __future__ import annotations

import contextlib
import dataclasses
import datetime
import functools
import json
import pathlib
import subprocess
import sys
import time
import typing
from collections.abc import Iterable

from agent_toolkit._atk import (
    git_sync,
    lane_claims,
    lane_handoff_draft,
    lane_integration_steps,
    lane_judgment,
    lane_merge_queue,
    lane_records,
    lane_treatments,
    merge_queue_settings,
    outcome,
    plans_wi_review,
)
from agent_toolkit._atk.ci_query_failures import RATE_LIMIT_NEXT_ACTION, QueryFailures
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, merge_verification, sync
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import display_time
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._git import remote
from agent_toolkit._plan import locations

_POLL_SECONDS = 20.0
_CI_SECONDS = 1800.0
_REGISTRATION_SECONDS = 300.0


def _remote_head(tree: pathlib.Path, ref: str) -> str:
    return lane_records.git(tree, "ls-remote", "--refs", "origin", ref).partition("\t")[0]


def published_base(tree: pathlib.Path, base: str) -> str:
    lane_records.git(tree, "fetch", "--no-tags", "origin", f"refs/heads/{base}")
    return lane_records.git(tree, "rev-parse", "FETCH_HEAD")


def _lane_verification(tree: pathlib.Path, head: str, queue: merge_queue_settings.Settings) -> list[str]:
    """統合先のコマンドを、レーンの作業ツリーのスクリプトで動かす。
    統合先を取り込んでいないレーンのスクリプトは、新しい指定を知らないことがある。 pyfltr: allow-comment(判断の理由)
    """
    own = lane_merge_queue.settings(tree, head)
    known = own is not None and own.lane_verification == queue.lane_verification
    return list(queue.lane_verification if known and queue.lane_verification else queue.verification)


def _publish(
    tree: pathlib.Path, ref: str, head: str, texts: Iterable[str], queue: merge_queue_settings.Settings | None
) -> tuple[str, bool]:
    if queue is not None:
        argv = _lane_verification(tree, head, queue)
        lane_merge_queue.verify(tree, argv, head)
        return f"検証コマンドに合格: {' '.join(argv)}", _send(tree, ref, head)
    results = []
    created = False
    for text in texts:
        created = _send(tree, ref, head) or created
        verified = _wait_ci(text, ref, head)
        if verified.info is not None:
            raise ActionableError(f"ブランチのCI成功が必要: {verified.message}", next_action=_unconfirmed_ci_action(ref))
        results.append(verified.message)
    return "、".join(results), created


def _send(tree: pathlib.Path, ref: str, head: str) -> bool:
    created = False
    if not _remote_head(tree, ref):
        pushed = lane_records.git(
            tree, "push", "--porcelain", "--no-follow-tags", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}"
        )
        created = any(line.split("\t")[:2] == ["*", f"{head}:{ref}"] for line in pushed.splitlines())
    if _remote_head(tree, ref) != head:
        raise ValueError("ブランチの先端がレビュー済みのOIDと異なる。上書きせずに由来を確認する")
    return created


def _remove_unused(tree: pathlib.Path, draft: lane_handoff_draft.Draft, head: str, notes: pathlib.Path) -> None:
    try:
        with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes):
            wis = entries.iter_entries(
                notes,
                WI_STATES,
                remote.resolve_repo_identifier(str(tree)),
                indexed=True,
                archive_states=WI_STATES,
                archive_filter=lambda _, row: row.metadata.get("merge_branch") == draft.branch,
            )
            if any(draft.branch in text for _, _, text, _, _ in wis):
                return
            ref = draft.ref
            lane_records.git(tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:{head}", "origin", f":{ref}")
    except (ValueError, OSError, subprocess.SubprocessError, git_sync.RebaseInProgressError, SystemExit) as error:
        outcome.report_warning(
            f"一時ブランチを削除できなかった: origin/{draft.branch}: {error}",
            next_action=for_error(
                error, known="WIの参照とリモートの先端を確かめ、未使用で先端が変わっていない場合だけ削除する"
            ),
        )


def _unconfirmed_ci_action(ref: str) -> str:
    return (
        f"{ref}で動いたCIの実行とCIの定義を、上の理由と照らして確かめ、直せたら同じ`atk lane submit`を再実行する。"
        "ブランチでCIを動かせないリポジトリでは渡せないため、委譲元へ伝えて判断を待つ"
    )


def _wait_ci(text: str, ref: str, head: str) -> merge_verification.Verification:
    started = time.monotonic()
    failures = QueryFailures()
    announced = False
    while True:
        try:
            return merge_verification.check(text, head=head)
        except ActionableError as error:
            elapsed = time.monotonic() - started
            if isinstance(error.__cause__, RunListError):
                failures.add(str(error.__cause__))
            else:
                failures.clear()
            if isinstance(error, merge_verification.PendingCiError):
                if not error.registered and elapsed >= _REGISTRATION_SECONDS:
                    raise ActionableError(
                        f"ブランチのCIが始まらない: {error}",
                        next_action=f"CIの定義が{ref}へのプッシュで動くかと、CIサービスの障害を確かめ、"
                        "同じ`atk lane submit`を再実行する",
                    ) from error
                if elapsed >= _CI_SECONDS:
                    raise ActionableError(
                        f"ブランチのCIが時間内に終わらない: {error}",
                        next_action="同じ`atk lane submit`を再実行すると、プッシュを繰り返さずに続きを待つ",
                    ) from error
            elif not failures.count or failures.gives_up(_CI_SECONDS - elapsed):
                if failures.limited:
                    next_action = RATE_LIMIT_NEXT_ACTION
                elif failures.count:
                    next_action = "通信とCIサービスの認証（ghかglab）を直し、同じ`atk lane submit`を再実行する"
                elif isinstance(error, merge_verification.FailedCiError):
                    next_action = (
                        "失敗したジョブのログを読み、変更が原因なら直してコミットし、必要な実行レビューを受けて、"
                        "同じ`atk lane submit`を再実行する。"
                        "通信やCIサービスの一時的な失敗なら、失敗したジョブを再実行してから同じ`atk lane submit`を再実行する"
                    )
                else:
                    next_action = _unconfirmed_ci_action(ref)
                raise ActionableError(f"ブランチのCIの成功を確認できない: {error}", next_action=next_action) from error
        if not announced:
            announced = True
            print(
                f"{outcome.INFO_PREFIX}ブランチをプッシュした。CIの完了を最長{_CI_SECONDS / 60:.0f}分待つ。"
                "途中で切れたら同じ`atk lane submit`を再実行すると続きを待つ",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(failures.pause(_POLL_SECONDS, _CI_SECONDS - elapsed))


@dataclasses.dataclass(frozen=True)
class Request:
    record: pathlib.Path
    base: str
    chosen: typing.Mapping[str, lane_treatments.Row]
    answers: typing.Mapping[str, object]
    result: str | None = None
    check_only: bool = False
    writer_sessions: tuple[str, ...] = ()
    force: bool = False
    bypass_warnings: list[str] = dataclasses.field(default_factory=list)
    together: str | None = None


def _head_line(head: str) -> str:
    return f"先端: {head}"


def _completed(pending: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    """返却は全件を1つのコミットで行い、取り込む担当は後で`state`と`merge_branch`を変えるため、本文に残る先端だけ
    で判定する。
    その後にマージキューから戻された先端は、前の受け渡しのものである。 pyfltr: allow-comment(判断の理由)
    """
    head, branch = pending["head"], pending["merge_branch"]
    texts = lane_handoff_draft.read_texts(pending["finished"], notes)
    return bool(texts) and all(
        _head_line(head) in text.splitlines() and not lane_merge_queue.was_returned(text, branch, head)
        for text in texts.values()
    )


def _same_request(saved: dict[str, typing.Any], request: Request, head: str) -> bool:
    rows = {row["name"]: row for row in saved.get("chosen", ())}
    return head in {saved["head"], saved.get("settled_head")} and all(
        lane_treatments.same_choice(row, rows.get(name)) for name, row in request.chosen.items()
    )


def _was_returned(previous: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    texts = lane_handoff_draft.read_texts(previous["finished"], notes).values()
    return any(lane_merge_queue.was_returned(text, previous["merge_branch"], previous["head"]) for text in texts)


def _settle(
    record: dict[str, typing.Any], state: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], tree: pathlib.Path
) -> None:
    treatments = record.setdefault("treatments", {})
    for row in rows:
        name = row["name"]
        if name in state["finished"] or name in treatments or row["treatment"] not in lane_records.SETTLED_TREATMENTS:
            continue
        note = f"レーンの変更を渡さずに終えた（レーンの先端 {state['head'][:7]}）"
        commands = lane_treatments.commands(row, lane_records.integration_directory(record), note, record["lane"])
        for index, argv in enumerate(commands):
            key = f"wis:{name}:{index}"
            state["settling"] = key
            lane_records.save(pathlib.Path(record["record_path"]), record)
            lane_integration_steps.integration_command(record, state, key, argv, tree, timeout=record["procedure_timeout"])
        # 割当を離れると、別のレーンが同じWIの表を作れる。 pyfltr: allow-comment(判断の理由)
        _archive_review([name])
        treatments[name] = row["treatment"]
        lane_records.save(pathlib.Path(record["record_path"]), record)


def _recover(record: dict[str, typing.Any]) -> list[str]:
    pending = record.get("handoff_pending")
    if not pending:
        return []
    treatments = record.setdefault("treatments", {})
    recovered = []
    for row in pending.get("rows", ()):
        name, treatment = row["name"], row["treatment"]
        if name in treatments or name in pending["finished"] or treatment not in lane_records.FINALIZED_TREATMENTS:
            continue
        # 差し戻しの前に依存だけを追加した時は、最後のコマンドがまだ残る。 pyfltr: allow-comment(判断の理由)
        index = int(bool(row.get("upstream")))
        target = {"return": "inbox", "adopt": "adopted", "reject": "rejected"}[treatment]
        key = f"wis:{name}:{index}"
        if key in pending.get("completed", ()) or (
            pending.get("settling") == key and lane_integration_steps.local_wi_state(name) == target
        ):
            treatments[name] = treatment
            completed = pending.setdefault("completed", [])
            if key not in completed:
                completed.append(key)
            recovered.append(name)
    return recovered


class _Judged(typing.NamedTuple):
    judgment: lane_judgment.Judgment | None = None
    completed: tuple[str, ...] = ()
    handed: dict[str, typing.Any] | None = None
    returned: dict[str, typing.Any] | None = None
    waiting: ActionableError | None = None
    kept: dict[str, typing.Any] | None = None


def _judge(
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    callers: frozenset[str],
    head: str,
    notes: pathlib.Path,
) -> _Judged:
    lane_judgment.require_lane(record, request.record)
    lane_records.require_head(tree, head)
    allocation = lane_records.allocation(record)
    subject = lane_judgment.Subject(
        route=lane_judgment.Route.BRANCH,
        record=record,
        tree=tree,
        head=head,
        callers=callers,
        names=allocation["lane_wis"],
        chosen=request.chosen,
        answers=request.answers,
        target_head=request.base,
        range_base=request.base,
        check_only=request.check_only,
        force=request.force,
        warnings=request.bypass_warnings,
        result=request.result,
        together=request.together,
    )
    pending = record.get("handoff_pending")
    if pending:
        settled = {row["name"]: row for row in pending.get("chosen", ()) if row["name"] in record.get("treatments", {})}
        subject = dataclasses.replace(
            subject,
            interrupted=[row for row in pending.get("chosen", ()) if row["name"] not in settled],
            chosen={
                name: row for name, row in request.chosen.items() if not lane_treatments.same_choice(row, settled.get(name))
            },
        )
    previous = record.get("handoff")
    unlanded = None
    if previous and not _was_returned(previous, notes):
        if _same_request(previous, request, head) and allocation["lane_wis"] == previous.get(
            "wis", sorted({*previous["finished"], *previous["unfinished"]})
        ):
            lane_judgment.require_owned(record, callers)
            handed = _effective_handoff(record, previous, request.chosen, callers)
            lane_judgment.require_continuable(record, handed.get("chosen", []), callers)
            return _Judged(handed=handed)
        if previous["merge_branch"] and not lane_records.is_ancestor(tree, previous["head"], request.base):
            unlanded = previous
    resumed = pending if pending and _same_request(pending, request, head) else None
    if resumed is not None and _completed(resumed, notes):
        return _Judged(returned=_effective_handoff(record, resumed, request.chosen, callers))
    if resumed is not None and resumed.get("completed"):
        # 採否の一部を終えた後の再実行では、変わった状態から扱いを決め直さない。 pyfltr: allow-comment(判断の理由)
        dropped = lane_judgment.dropped_continued(record, resumed["rows"], request.chosen, callers)
        rows = [row for row in resumed["rows"] if row["treatment"] != "continue" or row["name"] not in dropped]
        treatments = [line for line in resumed["treatments"] if not any(line.startswith(f"{name}: ") for name in dropped)]
        decided = lane_judgment.Judgment(rows, treatments, resumed["finished"], resumed["unfinished"])
        subject = dataclasses.replace(subject, decided=decided)
    completed = tuple(resumed.get("completed", [])) if resumed is not None else ()
    if unlanded is not None:
        return _judge_next(subject, unlanded, completed)
    judgment = lane_judgment.judge(subject)
    lane_judgment.require(judgment.problems)
    # 更新の前のバージョンが残した受け渡しは、WIごとの扱いを持たない。 pyfltr: allow-comment(判断の理由)
    return _Judged(judgment, completed, kept=resumed.get("kept") if resumed is not None else None)


def push(request: Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    path = request.record
    record = json.loads(path.read_text(encoding="utf-8"))
    tree = lane_records.require_worktree(record)
    notes = locations.private_notes_root()
    recovered = _recover(record)
    judged = _judge(request, record, tree, callers, head, notes)
    if request.check_only:
        return _checked(judged, head)
    if judged.waiting is not None:
        raise judged.waiting
    lane_judgment.require_no_writers(
        tree, callers, request.writer_sessions, force=request.force, warnings=request.bypass_warnings
    )
    if recovered:
        _archive_review(recovered)
        lane_records.save(path, record)
    if judged.handed is not None:
        _continue(record, judged.handed.get("chosen", []), callers)
        return judged.handed
    if judged.returned is not None:
        return _effective_handoff(record, _finish(path, record), request.chosen, callers)
    assert judged.judgment is not None
    # 判定の後に足されたコミットは、WIの扱いに反映していない。 pyfltr: allow-comment(判断の理由)
    lane_records.require_head(tree, head)
    return _hand_off(judged.judgment, judged.completed, request, record, tree, callers, head, notes, judged.kept)


def _checked(judged: _Judged, head: str) -> dict[str, typing.Any]:
    if (saved := judged.handed or judged.returned) is not None:
        return saved
    assert judged.judgment is not None and judged.judgment.draft is not None
    checked = {
        "head": head,
        "merge_branch": judged.judgment.draft.branch if judged.judgment.finished and judged.waiting is None else None,
        "treatments": judged.judgment.described,
    }
    return checked | ({} if judged.waiting is None else {"waiting": judged.waiting.message})


def _hand_off(
    plan: lane_judgment.Judgment,
    completed: tuple[str, ...],
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    callers: frozenset[str],
    head: str,
    notes: pathlib.Path,
    kept: dict[str, typing.Any] | None,
) -> dict[str, typing.Any]:
    path, draft = request.record, plan.draft
    assert draft is not None
    branch, ref = draft.branch, draft.ref
    chosen = {
        row["name"]: row
        for row in record.get("handoff_pending", {}).get("chosen", ())
        if row["name"] in record.get("treatments", {})
    }
    chosen.update({row["name"]: row for row in plan.rows if row.get("chosen") or "note" in row})
    _continue(record, plan.rows, callers)
    state = {
        "phase": "submitting",
        "head": head,
        "merge_branch": branch if plan.finished else None,
        "finished": plan.finished,
        "unfinished": plan.returned,
        "wis": lane_records.allocation(record)["lane_wis"],
        "chosen": list(chosen.values()),
        "rows": plan.rows,
        "treatments": plan.described,
        "completed": list(completed),
        # 止まった後の再実行までに、前のブランチが取り込まれるか戻されることがある。 pyfltr: allow-comment(判断の理由)
        "kept": kept,
    }
    record["handoff_pending"] = state
    # 統合先へ取り込む前に止まった取り込みは、ブランチで渡せば続きが要らない。 pyfltr: allow-comment(判断の理由)
    if (record.get("integration") or {}).get("phase", "finalized") != "finalized":
        del record["integration"]
    lane_records.save(path, record)
    queue = lane_merge_queue.settings(tree, request.base) if plan.finished else None
    together = f"まとめて渡す理由: {request.together}\n" if request.together else ""
    with contextlib.ExitStack() as rollback:
        ci, created = _publish(tree, ref, head, draft.checks.values(), queue) if plan.finished else ("", False)
        if created:
            rollback.callback(_remove_unused, tree, draft, head, notes)
        if plan.finished:
            # CIを待つ間に統合先が進む。採否を実行した後に止めると、渡さないWIだけが先に終わる。 pyfltr: allow-comment(判断の理由)
            latest = published_base(tree, record["base_branch"])
            if (conflict := lane_judgment.conflict(record, tree, f"origin/{record['base_branch']}", latest, head)) is not None:
                lane_judgment.require([conflict])
        # CIを待つ間に書き直された回答を、読まずに閉じない。 pyfltr: allow-comment(判断の理由)
        lane_treatments.check_answers(plan.rows)
        _settle(record, state, plan.rows, tree)
        _return(
            plan, tree, ref, head, branch, f"{draft.report}\n\n{together}{_head_line(head)}\nCI: {ci}\n", draft.texts, notes
        )
        rollback.pop_all()
    return _finish(path, record)


def _effective_handoff(
    record: dict[str, typing.Any],
    previous: dict[str, typing.Any],
    chosen: typing.Mapping[str, lane_treatments.Row],
    callers: frozenset[str],
) -> dict[str, typing.Any]:
    dropped = lane_judgment.dropped_continued(record, previous.get("chosen", []), chosen, callers)
    if not dropped:
        return previous
    return {
        **previous,
        "chosen": [row for row in previous.get("chosen", []) if row["treatment"] != "continue" or row["name"] not in dropped],
        "treatments": [
            line for line in previous.get("treatments", []) if not any(line.startswith(f"{name}: ") for name in dropped)
        ],
    }


def _judge_next(subject: lane_judgment.Subject, previous: dict[str, typing.Any], completed: tuple[str, ...]) -> _Judged:
    """渡せない理由で終わると続きの変更の誤りに気付くのがレビューの後になるため、全部の判定を集めてから返す。
    pyfltr: allow-comment(判断の理由)
    """
    waiting = ActionableError(
        f"前に渡したブランチ（{previous['merge_branch']}）がまだ取り込まれていない",
        next_action="取り込まれた後に、同じ`atk lane submit`を再実行する",
    )
    continues = lane_records.is_ancestor(subject.tree, previous["head"], subject.head)
    range_base = previous["head"] if continues else subject.range_base
    judgment = lane_judgment.judge(
        dataclasses.replace(subject, previous_waits=True, range_base=range_base, published=(subject.target_head,))
    )
    # 渡すコミットもWIもなければ、前のブランチと重ならない。`WI:`の行は、統合先のマージにも付く。
    # pyfltr: allow-comment(判断の理由)
    carries = lane_records.git(
        subject.tree, "rev-list", "-n1", "--no-merges", subject.head, f"^{range_base}", f"^{subject.target_head}"
    )
    without_commits = not (carries or judgment.finished)
    settles = without_commits and any(row["treatment"] != "continue" for row in judgment.rows)
    if judgment.problems:
        ending = without_commits and (settles or any(row["treatment"] != "continue" for row in subject.chosen.values()))
        waits = [] if ending else [ActionableError(waiting.reason, next_action="取り込まれるまで待つ")]
        lane_judgment.require([*judgment.problems, *waits])
    if settles:
        return _Judged(judgment, completed, kept=previous)
    return _Judged(judgment, waiting=waiting)


def _continue(record: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], callers: frozenset[str]) -> None:
    names = lane_treatments.of(rows, {"continue"})
    returned = frozenset(lane_records.returned_at(record))
    resumed = set(names) & returned
    path = pathlib.Path(record["record_path"])
    previous = record.get(lane_records.RETURNED_KEY, [])
    if resumed:
        # 同じ会話の別レーンも着手できるため、配置を確保してからWIを更新する。 pyfltr: allow-comment(判断の理由)
        common, base = record["common_dir"], record["base_branch"]
        scope = lane_records.branch_scope(pathlib.Path(record["repo"]), base)
        with lane_records.placement_locked(common, scope):
            lane_records.require_unshared_wis(common, base, path, names)
            record[lane_records.RETURNED_KEY] = [entry for entry in previous if entry["wi"] not in resumed]
            lane_records.save(path, record)
    try:
        lane_claims.claim(
            names,
            callers,
            handed=lane_claims.handed_off(record),
            validate=functools.partial(lane_judgment.require_claimed, returned=returned),
        )
    except BaseException:
        if resumed:
            record[lane_records.RETURNED_KEY] = previous
            lane_records.save(path, record)
        raise


def _return(
    plan: lane_judgment.Judgment,
    tree: pathlib.Path,
    ref: str,
    head: str,
    branch: str,
    report: str,
    texts: typing.Mapping[str, str],
    notes: pathlib.Path,
) -> None:
    if not texts:
        return
    now = datetime.datetime.now().astimezone()
    timestamp = display_time.format_display_time_with_offset(now.replace(microsecond=0))
    section = f"## 実装と検証の結果（{timestamp}）\n\n{report}"
    notes_of = {row["name"]: row.get("note") for row in plan.rows}

    def unchanged() -> bool:
        if plan.finished and _remote_head(tree, ref) != head:
            raise ActionableError(
                f"CIを待つ間にブランチの先端が変わった: {branch}",
                next_action="上書きせずに、誰が変えたかを確かめる。先端を戻せたら同じ`atk lane submit`を再実行する",
            )
        if changed := [wi for wi, text in texts.items() if entries.entry_path(notes, wi).read_text(encoding="utf-8") != text]:
            raise ActionableError(
                f"CIを待つ間にWIの内容が変わったため、まだ渡していない: {', '.join(changed)}",
                next_action="atk wi showで変わった内容を読み、成果を変えずに済むなら同じ`atk lane submit`を再実行する",
            )
        return True

    with sync.local_save(False):
        transition_entries(
            notes,
            action="return-to-inbox",
            filenames=sorted(texts),
            now=now,
            actor_is_agent=True,
            target_repo=remote.resolve_repo_identifier(str(tree)),
            validate_start=unchanged,
            handoff={
                wi: (branch, f"{section}\n### 採用のメモ\n\n{note}\n" if (note := notes_of.get(wi)) else section)
                for wi in plan.finished
            },
        )


def _finish(path: pathlib.Path, record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    pending = record.pop("handoff_pending")
    keys = ("head", "merge_branch", "finished", "unfinished", "wis", "chosen", "treatments")
    record["handoff"] = {key: pending[key] for key in keys if key in pending}
    if kept := pending.get("kept"):
        record["handoff"] |= _merged(kept, pending)
    lane_records.save(path, record)
    _archive_review(pending["finished"])
    return record["handoff"]


def _merged(kept: dict[str, typing.Any], pending: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """取り込み待ちのブランチの記録を失うと、回収と着手し直しの判定が、渡した変更を見つけられない。
    pyfltr: allow-comment(判断の理由)
    """
    continued = set(lane_treatments.of(pending["rows"], {"continue"}))
    # 割当から外したか外で終わったWIを続けるWIに数えると、終えたレーンに実装を案内する。 pyfltr: allow-comment(判断の理由)
    carried = [row for row in kept.get("chosen", ()) if row["treatment"] != "continue" or row["name"] in continued]
    chosen = {row["name"]: row for row in (*carried, *pending["chosen"])}
    return {
        **{key: kept[key] for key in ("head", "merge_branch", "finished")},
        "unfinished": sorted({*kept["unfinished"], *pending["unfinished"]} - continued),
        "chosen": list(chosen.values()),
        "settled_head": pending["head"],
    }


def _archive_review(names: list[str]) -> None:
    """ブランチがマージキューから戻された時に、別のホストの担当もレビューの続きを始められるようにする。
    受け渡しは済んでいるので、保存の失敗では止めない。 pyfltr: allow-comment(判断の理由)
    """
    if not names:
        return
    try:
        plans_wi_review.archive_lane_review(names)
    except (ValueError, OSError, subprocess.SubprocessError, git_sync.RebaseInProgressError) as error:
        outcome.report_warning(
            f"レビュー指摘管理表を保存できなかった: {error}",
            next_action=for_error(
                error,
                hint="作業先に残る表は`atk review-records list`で確かめ、"
                "`atk review-records commit <表の絶対パス>`で保存してください",
            ),
        )
