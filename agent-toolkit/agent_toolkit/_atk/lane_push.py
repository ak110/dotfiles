from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import subprocess
import sys
import time
import types
import typing
from collections.abc import Iterable

from agent_toolkit._atk import (
    git_sync,
    lane_claims,
    lane_integration_steps,
    lane_merge_preflight,
    lane_merge_queue,
    lane_records,
    lane_settlement,
    lane_treatments,
    merge_queue_settings,
    outcome,
    plans_wi_review,
)
from agent_toolkit._atk.ci_query_failures import RATE_LIMIT_NEXT_ACTION, QueryFailures
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, partial_record, sync
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import display_time
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import commit_format, remote
from agent_toolkit._plan import locations

_POLL_SECONDS = 20.0
_CI_SECONDS = 1800.0
_REGISTRATION_SECONDS = 300.0


def _remote_head(tree: pathlib.Path, ref: str) -> str:
    return lane_records.git(tree, "ls-remote", "--refs", "origin", ref).partition("\t")[0]


def published_base(tree: pathlib.Path, base: str) -> str:
    lane_records.git(tree, "fetch", "--no-tags", "origin", f"refs/heads/{base}")
    return lane_records.git(tree, "rev-parse", "FETCH_HEAD")


def _require_mergeable(tree: pathlib.Path, base_branch: str, base: str, head: str) -> None:
    conflicts = lane_merge_preflight.conflicting_files(tree, base, head)
    if not conflicts:
        return
    names = "\n".join(f"- {name}" for name in conflicts)
    raise ActionableError(
        f"レーンの変更が、最新の統合先（origin/{base_branch}の{base[:10]}）と競合するため、まだ渡していない。ぶつかるファイル:\n{names}",
        next_action=f"レーンの作業ツリーで`git merge {base}`を実行し、競合を解いて検証とコミットをする。"
        "解消が統合先の変更への追随だけなら、実行レビューを取り直さずに"
        "`atk lane submit --reviewed-head <解いた先端>`を実行する。"
        "レーン自身の変更の意味を変えたら、変えた箇所の実行レビューを受けてから`atk lane submit`を再実行する",
    )


def _precheck(tree: pathlib.Path, published: str, head: str) -> None:
    if lane_merge_queue.settings(tree, published) is None:
        return
    # コマンドはレーンの作業ツリーのものを動かすため、指定も同じ先端から読む。 pyfltr: allow-comment(判断の理由)
    config = lane_merge_queue.settings(tree, head)
    if config is not None and config.precheck:
        lane_merge_queue.verify(tree, list(config.precheck), head)


def _lane_verification(tree: pathlib.Path, head: str, queue: merge_queue_settings.Settings) -> list[str]:
    """統合先のコマンドを、レーンの作業ツリーのスクリプトで動かす。
    統合先を取り込んでいないレーンのスクリプトは、新しい指定を知らないことがある。 pyfltr: allow-comment(判断の理由)
    """
    own = lane_merge_queue.settings(tree, head)
    known = own is not None and own.lane_verification == queue.lane_verification
    return list(queue.lane_verification if known and queue.lane_verification else queue.verification)


def _publish(tree: pathlib.Path, ref: str, head: str, texts: Iterable[str], queue: merge_queue_settings.Settings | None) -> str:
    if queue is not None:
        argv = _lane_verification(tree, head, queue)
        lane_merge_queue.verify(tree, argv, head)
        _send(tree, ref, head)
        return f"検証コマンドに合格: {' '.join(argv)}"
    results = []
    for text in texts:
        _send(tree, ref, head)
        verified = _wait_ci(text, ref, head)
        if verified.info is not None:
            raise ActionableError(f"ブランチのCI成功が必要: {verified.message}", next_action=_unconfirmed_ci_action(ref))
        results.append(verified.message)
    return "、".join(results)


def _send(tree: pathlib.Path, ref: str, head: str) -> None:
    if not _remote_head(tree, ref):
        lane_records.git(tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    if _remote_head(tree, ref) != head:
        raise ValueError("ブランチの先端がレビュー済みのOIDと異なる。上書きせずに由来を確認する")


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
    force: bool = False
    bypass_warnings: list[str] = dataclasses.field(default_factory=list)


class Plan(typing.NamedTuple):
    rows: list[lane_treatments.Row]
    described: list[str]
    finished: list[str]
    returned: list[str]


def _head_line(head: str) -> str:
    return f"先端: {head}"


def _texts(names: Iterable[str], notes: pathlib.Path) -> dict[str, str]:
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        return {wi: entries.entry_path(notes, wi).read_text(encoding="utf-8") for wi in names}


def _completed(pending: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    """返却は全件を1つのコミットで行い、取り込む担当は後で`state`と`merge_branch`を変えるため、本文に残る先端だけ
    で判定する。
    その後にマージキューから戻された先端は、前の受け渡しのものである。 pyfltr: allow-comment(判断の理由)
    """
    head, branch = pending["head"], pending["merge_branch"]
    texts = _texts(pending["finished"], notes)
    return bool(texts) and all(
        _head_line(head) in text.splitlines() and not lane_merge_queue.was_returned(text, branch, head)
        for text in texts.values()
    )


def _same_request(saved: dict[str, typing.Any], request: Request, head: str) -> bool:
    rows = {row["name"]: row for row in saved.get("chosen", ())}
    return saved["head"] == head and all(
        lane_treatments.same_choice(row, rows.get(name)) for name, row in request.chosen.items()
    )


def _was_returned(previous: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    texts = _texts(previous["finished"], notes).values()
    return any(lane_merge_queue.was_returned(text, previous["merge_branch"], previous["head"]) for text in texts)


def _plan(
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    head: str,
    handed: frozenset[str] = frozenset(),
    published: tuple[str] | tuple[()] = (),
) -> Plan:
    base = request.base
    names = lane_records.allocation(json.loads(json.dumps(record)))["remaining_wis"]
    chosen = dict(request.chosen)
    # ブランチはまだ統合先に入らないため、採用の根拠に示せるのは公開済みのコミットだけである。
    # pyfltr: allow-comment(判断の理由)
    lane_treatments.resolve(chosen, tree, head, *(published or (base,)), no_merge=True)
    facts, orphans = lane_treatments.read_facts(names, tree, record["initial_head"], base, head, published, no_merge=False)
    names = [name for name in names if name not in handed or name in chosen or facts[name].commits]
    decision = lane_treatments.decide(names, chosen, facts, orphans)
    described = [lane_treatments.describe(row, facts[row["name"]]) for row in decision.rows]
    if request.check_only:
        for line in described:
            print(f"{outcome.INFO_PREFIX}{line}", file=sys.stderr)
    problems = list(decision.problems)
    if decision.unlabeled is not None:
        if request.force:
            request.bypass_warnings.append(f"{decision.unlabeled}（--forceにより続行した）")
        else:
            problems.append(decision.unlabeled)
    finished, returned = [], []
    for row in decision.rows:
        name, treatment, fact = row["name"], row["treatment"], facts[row["name"]]
        if treatment == "continue":
            # `inbox`へ戻してから着手し直すと、その間に別の場所が着手できる。 pyfltr: allow-comment(判断の理由)
            if fact.commits:
                problems.append(
                    f"{name}: ブランチで渡す時は、コミットのあるWIを途中のまま続けられない。"
                    f"残りを終えて`--adopt {name}`で渡すか、そのコミットを除いて再レビューする"
                )
        elif fact.commits and treatment == "adopt":
            finished.append(name)
            if (frontmatter.parse_frontmatter(fact.text) or ({}, ""))[0].get("type") == WI_TYPE_UWI:
                problems.append(
                    f"{name}: UWIのコミットはブランチで渡せない。コミットの`WI:`の行を、このUWIから一緒に渡す通常のAWIへ替え、"
                    f"`--adopt {name}`を足して再実行する（UWIはブランチと別に閉じる）。"
                    "割当にAWIがなければ、変更のAWIを起票し、割当の全件と並べて`atk lane create`の`--wi`へ渡して足す"
                )
        elif fact.commits:
            problems.append(
                f"{name}: 渡さないWIのコミットがブランチにある。そのコミットを除いて再レビューするか、`--adopt {name}`で渡す"
            )
        elif fact.state == WI_STATE_PROCESSING and treatment == "untouched":
            # 手放すと決めた場合と、足された割当を担当がまだ知らない場合を見分けられない。 pyfltr: allow-comment(判断の理由)
            if not row.get("chosen"):
                problems.append(
                    f"{name}: 割当にあるが、`WI:`の行を持つコミットも指定もない。このレーンで続けるなら`--continue {name}`、"
                    f"手放して`inbox`へ戻すなら`--leave {name}`、コミットなしで終えたなら`--adopt {name}`を足す"
                )
            returned.append(name)
    traced = lane_settlement.wi_commits(tree, base, head, published)
    outside = {name: commits for name, commits in traced.items() if name not in {*names, *handed}}
    if unrecorded := lane_merge_queue.unrecorded(tree, outside):
        problems.append(
            f"割当で扱わないWIのコミットがブランチにある: {'、'.join(unrecorded)}。"
            f"{lane_settlement.RECORD_PARTIAL}"
            f"別のレーンが渡した変更を意図して含めたなら、そのコミットが統合先（origin/{record['base_branch']}）に入るまで待つ。"
            f"誤って含めたなら、そのコミットを除いて再レビューする\n\n{partial_record.body(head)}"
        )
    # `atk`は会話のGitフックを外して動くため、`atk`の中のプッシュではフックの書式の検査が働かない。
    # pyfltr: allow-comment(判断の理由)
    if malformed := commit_format.candidate_violations(tree, head, base, *published):
        problems.append(
            f"渡すコミットの本文の書式に誤りがある（基点: origin/{record['base_branch']}の{base[:10]}）:\n"
            + "\n".join(f"  {line}" for line in malformed)
            + "\n  先端なら`git commit --amend`、ほかは`git rebase -i <最も古い該当コミット>^`の`reword`で本文を直す"
        )
    excluded = (f"^{commit}" for commit in (base, *published))
    if not finished and lane_records.git(tree, "rev-list", "-n1", *(["--no-merges"] if handed else []), head, *excluded):
        problems.append("未公開のコミットがあるのに、渡すWIがない。コミットに`WI: <ファイル名>`の行を付けるか、コミットを除く")
    lane_treatments.require(problems)
    if not handed and not finished and not lane_treatments.of(decision.rows, {"adopt", "reject", "return"}):
        raise ValueError(Check.MISTAKE.explain(f"渡す変更も、終えるWIもない。{lane_treatments.CHOICES}"))
    lane_treatments.check_answers(decision.rows, request.answers)
    return Plan(decision.rows, described, finished, returned)


def _summary(tree: pathlib.Path, base: str, head: str) -> str:
    subjects = lane_records.git(tree, "log", "--no-merges", "--reverse", "--format=- %s", f"{base}..{head}")
    return f"変更の要点:\n{subjects}"


def _merge_texts(
    plan: Plan, record: dict[str, typing.Any], texts: dict[str, str], tree: pathlib.Path, branch: str, report: str
) -> dict[str, str]:
    target = remote.resolve_repo_identifier(str(tree))
    if not target:
        raise ValueError("originから対象リポジトリを確定できない")
    checks: dict[str, str] = {}
    problems: list[lane_merge_preflight.Problem] = []
    for wi in plan.finished:
        data, body = frontmatter.parse_frontmatter(texts[wi]) or ({}, "")
        if (
            data.get("state") != WI_STATE_PROCESSING
            or data.get("target_repo") != target
            or data.get("type") != WI_TYPE_AWI
            or "merge_branch" in data
        ):
            raise ValueError(f"ブランチで渡せるのは、同じリポジトリで処理中の通常のAWIだけである: {wi}")
        text = frontmatter.serialize_frontmatter({**data, "merge_branch": branch}, body)
        problem = lane_merge_preflight.problem(wi, f"{text}\n\n{report}\n", tree, record["base_branch"])
        if problem is not None:
            problems.append(problem)
            continue
        inputs = merge_verification.merge_input(text)
        assert inputs is not None
        _, _, local, workflow = merge_verification.validate_input(inputs)
        if local is not None:
            raise ValueError("ブランチで渡す時は、手元の検証でCIを代替できない")
        checks[workflow] = text
    if problems:
        raise ActionableError(
            "\n".join(problem.reason for problem in problems),
            next_action="\n".join(
                [*(problem.next_action for problem in problems), "直したら、同じ`atk lane submit`を再実行する"]
            ),
        )
    return checks


def _settle(
    record: dict[str, typing.Any], state: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], tree: pathlib.Path
) -> None:
    for row in rows:
        if row["name"] in state["finished"]:
            continue
        note = f"レーンの変更を渡さずに終えた（レーンの先端 {state['head'][:7]}）"
        for index, argv in enumerate(
            lane_treatments.commands(row, lane_records.integration_directory(record), note, record["lane"])
        ):
            key = f"wis:{row['name']}:{index}"
            lane_integration_steps.integration_command(record, state, key, argv, tree, timeout=record["procedure_timeout"])


class _Judged(typing.NamedTuple):
    plan: Plan | None = None
    branch: str = ""
    ref: str = ""
    report: str = ""
    texts: typing.Mapping[str, str] = types.MappingProxyType({})
    checks: typing.Mapping[str, str] = types.MappingProxyType({})
    completed: tuple[str, ...] = ()
    handed: dict[str, typing.Any] | None = None
    returned: dict[str, typing.Any] | None = None
    waiting: ActionableError | None = None


def _judge(
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    callers: frozenset[str],
    head: str,
    notes: pathlib.Path,
) -> _Judged:
    lane_records.validate_repository(record, tree)
    if (
        not record["ready"]
        or lane_records.git(tree, "symbolic-ref", "HEAD") != f"refs/heads/{record['branch']}"
        or lane_records.git(tree, "rev-parse", "HEAD") != head
        or lane_records.git(tree, "status", "--porcelain")
    ):
        raise ValueError(
            Check.DATA.explain(
                f"レーンの作業ツリー（{tree}）が、{record['branch']}をチェックアウトして未コミットの変更がない状態でない。"
                "変更をコミットするか除いてから、同じ`atk lane submit`を再実行する"
            )
        )
    published = request.base
    previous = record.get("handoff")
    if previous and not _was_returned(previous, notes):
        if _same_request(previous, request, head) and lane_records.allocation(json.loads(json.dumps(record)))[
            "lane_wis"
        ] == previous.get("wis", sorted({*previous["finished"], *previous["unfinished"]})):
            _require_continuable(record, previous.get("chosen", []), callers)
            return _Judged(handed=previous)
        if not lane_records.is_ancestor(tree, previous["head"], published):
            return _judge_next(request, record, tree, head, previous, callers)
    pending = record.get("handoff_pending")
    resumed = pending if pending and _same_request(pending, request, head) else None
    if resumed is not None and _completed(resumed, notes):
        return _Judged(returned=resumed)
    lane_records.require_integrable_leases(record, callers)
    if resumed is not None and resumed.get("completed"):
        # 採否の一部を終えた後の再実行では、変わった状態から扱いを決め直さない。 pyfltr: allow-comment(判断の理由)
        plan = Plan(resumed["rows"], resumed["treatments"], resumed["finished"], resumed["unfinished"])
        lane_treatments.check_answers(plan.rows, request.answers)
    else:
        plan = _plan(request, record, tree, head)
    branch, ref, report, texts, checks = _prepare(plan, request, record, tree, head, notes)
    if plan.finished:
        for check in _branch_checks(record, tree, published, head):
            check()
    _require_continuable(record, plan.rows, callers)
    # 更新の前のバージョンが残した受け渡しは、WIごとの扱いを持たない。 pyfltr: allow-comment(判断の理由)
    completed = tuple(resumed.get("completed", [])) if resumed is not None else ()
    return _Judged(plan, branch, ref, report, texts, checks, completed)


def push(request: Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    path = request.record
    record = json.loads(path.read_text(encoding="utf-8"))
    tree = lane_records.require_worktree(record)
    notes = locations.private_notes_root()
    judged = _judge(request, record, tree, callers, head, notes)
    if request.check_only:
        return _checked(judged, head)
    if judged.waiting is not None:
        raise judged.waiting
    if judged.handed is not None:
        _continue(record, judged.handed.get("chosen", []), callers)
        return judged.handed
    if judged.returned is not None:
        return _finish(path, record)
    assert judged.plan is not None
    # 判定の後に足されたコミットは、WIの扱いに反映していない。 pyfltr: allow-comment(判断の理由)
    lane_records.require_head(tree, head)
    return _hand_off(judged, judged.plan, request, record, tree, callers, head, notes)


def _checked(judged: _Judged, head: str) -> dict[str, typing.Any]:
    if (saved := judged.handed or judged.returned) is not None:
        return saved
    assert judged.plan is not None
    checked = {
        "head": head,
        "merge_branch": judged.branch if judged.plan.finished and judged.waiting is None else None,
        "treatments": judged.plan.described,
    }
    return checked | ({} if judged.waiting is None else {"waiting": judged.waiting.message})


def _hand_off(
    judged: _Judged,
    plan: Plan,
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    callers: frozenset[str],
    head: str,
    notes: pathlib.Path,
) -> dict[str, typing.Any]:
    path, branch, ref = request.record, judged.branch, judged.ref
    _continue(record, plan.rows, callers)
    state = {
        "phase": "submitting",
        "head": head,
        "merge_branch": branch if plan.finished else None,
        "finished": plan.finished,
        "unfinished": plan.returned,
        "wis": lane_records.allocation(record)["lane_wis"],
        "chosen": [row for row in plan.rows if row.get("chosen") or "note" in row],
        "rows": plan.rows,
        "treatments": plan.described,
        "completed": list(judged.completed),
    }
    record["handoff_pending"] = state
    # 統合先へ取り込む前に止まった取り込みは、ブランチで渡せば続きが要らない。 pyfltr: allow-comment(判断の理由)
    if (record.get("integration") or {}).get("phase", "finalized") != "finalized":
        del record["integration"]
    lane_records.save(path, record)
    queue = lane_merge_queue.settings(tree, request.base) if plan.finished else None
    ci = _publish(tree, ref, head, judged.checks.values(), queue) if plan.finished else ""
    if plan.finished:
        # CIを待つ間に統合先が進む。採否を実行した後に止めると、渡さないWIだけが先に終わる。 pyfltr: allow-comment(判断の理由)
        _require_mergeable(tree, record["base_branch"], published_base(tree, record["base_branch"]), head)
    # CIを待つ間に書き直された回答を、読まずに閉じない。 pyfltr: allow-comment(判断の理由)
    lane_treatments.check_answers(plan.rows)
    _settle(record, state, plan.rows, tree)
    record["treatments"] = record.get("treatments", {}) | {
        row["name"]: row["treatment"]
        for row in plan.rows
        if row["treatment"] in lane_records.SETTLED_TREATMENTS and row["name"] not in plan.finished
    }
    lane_records.save(path, record)
    _return(plan, tree, ref, head, branch, f"{judged.report}\n\n{_head_line(head)}\nCI: {ci}\n", judged.texts, notes)
    return _finish(path, record)


def _prepare(
    plan: Plan, request: Request, record: dict[str, typing.Any], tree: pathlib.Path, head: str, notes: pathlib.Path
) -> tuple[str, str, str, dict[str, str], dict[str, str]]:
    branch = f"handoff/{record['lane']}-{head}"
    ref = f"refs/heads/{branch}"
    report = (request.result or "").strip() or _summary(tree, request.base, head)
    texts = _texts([*plan.finished, *plan.returned], notes)
    for wi in plan.returned:
        if (frontmatter.parse_frontmatter(texts[wi]) or ({}, ""))[0].get("state") != WI_STATE_PROCESSING:
            del texts[wi]
    checks = _merge_texts(plan, record, texts, tree, branch, report)
    lane_records.git(tree, "check-ref-format", ref)
    return branch, ref, report, texts, checks


def _branch_checks(
    record: dict[str, typing.Any], tree: pathlib.Path, published: str, head: str
) -> tuple[typing.Callable[[], None], ...]:
    return (
        lambda: _require_mergeable(tree, record["base_branch"], published, head),
        lambda: _precheck(tree, published, head),
    )


def _judge_next(
    request: Request,
    record: dict[str, typing.Any],
    tree: pathlib.Path,
    head: str,
    previous: dict[str, typing.Any],
    callers: frozenset[str],
) -> _Judged:
    """渡せない理由で終わると続きの変更の誤りに気付くのがレビューの後になるため、全部の判定を集めてから返す。
    pyfltr: allow-comment(判断の理由)
    """
    waiting = ActionableError(
        f"前に渡したブランチ（{previous['merge_branch']}）がまだ取り込まれていない",
        next_action="取り込まれた後に、同じ`atk lane submit`を再実行する",
    )
    handed = frozenset(previous["finished"])
    published = request.base
    if lane_records.is_ancestor(tree, previous["head"], head):
        request = dataclasses.replace(request, base=previous["head"])
    plans: list[Plan] = []
    problems: list[ValueError] = []

    def attempt(*checks: typing.Callable[[], None]) -> None:
        for check in checks:
            try:
                check()
            except ValueError as error:
                problems.append(error)

    def decide() -> None:
        plan = _plan(request, record, tree, head, handed, (published,))
        plans.append(plan)
        _prepare(plan, request, record, tree, head, locations.private_notes_root())
        _require_continuable(record, plan.rows, callers)

    own = {**record, "wis": [wi for wi in record.get("wis", []) if wi not in handed]}
    attempt(lambda: lane_records.require_integrable_leases(own, callers), decide)
    if not plans or plans[0].finished:
        attempt(*_branch_checks(record, tree, published, head))
    if problems:
        raise ActionableError(
            "\n".join(map(str, [*problems, waiting])),
            next_action="。".join(dict.fromkeys([*map(for_error, problems), waiting.next_action])),
        )
    return _Judged(plans[0], waiting=waiting)


def _require_continuable(record: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], callers: frozenset[str]) -> None:
    _require_claimed(
        lane_claims.preview(lane_treatments.of(rows, {"continue"}), callers, handed=lane_claims.handed_off(record))
    )


def _continue(record: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], callers: frozenset[str]) -> None:
    _require_claimed(lane_claims.claim(lane_treatments.of(rows, {"continue"}), callers, handed=lane_claims.handed_off(record)))


def _require_claimed(claims: lane_claims.Claims) -> None:
    if blocked := [*(reason for _, reason in claims.taken), *(f"{name}（{reason}）" for name, reason in claims.not_started)]:
        raise ValueError(
            Check.OWNER.explain(
                f"`--continue`のWIをこのレーンで続けられない: {'、'.join(blocked)}。"
                "`--leave <WI>`へ替えて、同じ`atk lane submit`を再実行する"
            )
        )


def _return(
    plan: Plan,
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
                next_action="atk wi showで変わった内容を読み、成果を変えずに済むなら同じ`atk lane submit`を再実行する。"
                "プッシュとCIの待ちは繰り返さない",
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
    lane_records.save(path, record)
    _archive_review(pending)
    return record["handoff"]


def _archive_review(pending: dict[str, typing.Any]) -> None:
    """ブランチがマージキューから戻された時に、別のホストの担当もレビューの続きを始められるようにする。
    受け渡しは済んでいるので、保存の失敗では止めない。 pyfltr: allow-comment(判断の理由)
    """
    settled = lane_treatments.of(pending.get("rows", ()), lane_records.SETTLED_TREATMENTS)
    try:
        plans_wi_review.archive_lane_review([*pending["finished"], *settled])
    except (ValueError, OSError, subprocess.SubprocessError, git_sync.RebaseInProgressError) as error:
        outcome.report_warning(
            f"変更は渡したが、レビュー指摘管理表を保存できなかった: {error}",
            next_action=for_error(
                error,
                hint="作業先に残る表は`atk review-records list`で確かめ、"
                "`atk review-records commit <表の絶対パス>`で保存してください",
            ),
        )
