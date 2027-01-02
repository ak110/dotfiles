from __future__ import annotations

import dataclasses
import json
import pathlib
import shlex
import typing

from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_integration_legacy as _lane_integration_legacy
from agent_toolkit._atk import lane_integration_steps as _lane_integration_steps
from agent_toolkit._atk import lane_judgment, lane_publication, lane_treatments, plans_wi_review
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
lazy from agent_toolkit._atk import publisher_gate
lazy from agent_toolkit._git.commit_format import verify_publication_candidate


@dataclasses.dataclass(frozen=True)
class Request:
    record: pathlib.Path
    chosen: typing.Mapping[str, lane_treatments.Row] = dataclasses.field(default_factory=dict)
    answers: typing.Mapping[str, object] = dataclasses.field(default_factory=dict)
    confirmed: bool = False
    check_only: bool = False
    writer_sessions: tuple[str, ...] = ()
    run_verification: str | None = None
    force: bool = False
    reason: str | None = None


def _update_target(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    target: pathlib.Path,
    worktree: pathlib.Path,
) -> dict[str, str] | None:
    """検証と人の判断は区間の外で終えておき、統合先単位の排他は統合先HEADの確認と更新の間だけ保持する。
    pyfltr: allow-comment(判断の理由)
    """
    no_merge, branch = state["input"]["no_merge"], state["input"]["branch"]
    if not no_merge and (repo := git_remote.resolve_repo_identifier(str(target))) is not None:
        try:
            publisher_gate.require_publisher(repo)
        except RuntimeError as error:
            raise ValueError(str(error)) from error
    if not no_merge:
        lane_judgment.require_merge_groups(state["input"]["wis"])
    # 取り込む変更がない時も同じ排他を取る。
    # 他レーンのfast-forwardが一時的に作るロックファイルを、中断状態と誤判定しないためである。
    # pyfltr: allow-comment(判断の理由)
    with _lane_records.target_locked(record, branch):
        _lane_integration_input.assert_lane_tree(record)
        _lane_integration_input.assert_target_tree(record, target, branch)
        if not no_merge:
            expected = state.get("new_base") or state.get("verified_base")
            current = _lane_records.git(target, "rev-parse", "HEAD")
            if current not in {expected, state["new_head"]}:
                return {"expected": expected or "", "actual": current}
        # 検証の間に足されたコミットを残して、WIを終えない。 pyfltr: allow-comment(判断の理由)
        _lane_records.require_head(worktree, state["old_head"] if no_merge else state["new_head"])
        if not no_merge:
            _lane_integration_input.assert_target_untracked_clear(target, state["new_head"])
            _lane_records.git(target, "merge", "--ff-only", state["new_head"])
        state.update(phase="git-integrated", integrated_head=_lane_records.git(target, "rev-parse", "HEAD"))
        _lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def settled(
    record: typing.Mapping[str, typing.Any],
    head: str,
    chosen: typing.Mapping[str, lane_treatments.Row],
    names: typing.Iterable[str],
) -> dict[str, typing.Any] | None:
    state = record.get("integration")
    if state is None or state["phase"] != "finalized" or head != (state.get("new_head") or state["old_head"]):
        return None
    saved = {row["name"]: row for row in state["input"]["wis"]}
    same = all(lane_treatments.same_choice(row, saved.get(name)) for name, row in chosen.items())
    return state if same and saved.keys() >= set(names) else None


def _start_of(state: dict[str, typing.Any]) -> str:
    return state.get("target_head") or state["verified_base"]


def _amended(
    state: dict[str, typing.Any],
    requested: dict[str, lane_treatments.Row],
    record: dict[str, typing.Any],
    tree: pathlib.Path,
) -> tuple[list[lane_treatments.Row], dict[str, lane_treatments.Facts]]:
    rows = {row["name"]: row for row in state["input"]["wis"]}
    changed = {name: row for name, row in requested.items() if not lane_treatments.same_choice(row, rows.get(name))}
    requested = {name: row for name, row in lane_treatments.combined(rows, changed).items() if name in changed}
    lane_treatments.require(
        [f"{name}: この取り込みに含まれないWIには扱いを指定できない" for name in sorted(requested.keys() - rows.keys())]
        + [
            f"{name}: 取り込み後の操作の一部を済ませたため、扱いを変えられない。指定を外す"
            for name in sorted(requested.keys() & rows.keys())
            if f"partial-record:{name}" in state["completed"]
            or any(key.startswith(f"wis:{name}:") for key in state["completed"])
            or (rows[name]["treatment"] in {"continue", "return"} and _partial_recorded(name, state["old_head"]))
        ]
    )
    target_head, reviewed, no_merge = _start_of(state), state["input"]["reviewed_head"], state["input"]["no_merge"]
    lane_treatments.resolve(requested, tree, reviewed, target_head, no_merge=no_merge)
    facts, _ = lane_treatments.read_facts(
        list(rows), tree, record["initial_head"], target_head, reviewed, (), no_merge=no_merge
    )
    decision = lane_treatments.decide(list(requested), requested, facts)
    lane_treatments.require(decision.problems)
    return list((rows | {row["name"]: row for row in decision.rows}).values()), facts


def _partial_recorded(name: str, head: str) -> bool:
    return head in partial_record.heads(_lane_integration_steps.local_wi_text(name))


def _record_partial_results(record: dict[str, typing.Any], state: dict[str, typing.Any], target: pathlib.Path) -> None:
    rows = state["input"]["wis"]
    if not lane_treatments.of(rows, {"continue", "return"}):
        return
    head = state["old_head"]
    published = lane_publication.published_heads(target, record["base_branch"])
    base = published[0] if published else record["initial_head"]
    traced = {wi.name for wi in lane_publication.trailer_wis(target, base, head, published)}
    for row in rows:
        name = row["name"]
        if row["treatment"] != "continue" and not (row["treatment"] == "return" and name in traced):
            continue
        key = f"partial-record:{name}"
        if key in state["completed"]:
            continue
        if _partial_recorded(name, head):
            state["completed"].append(key)
            continue
        draft = _lane_records.integration_directory(record) / f"partial-record-{head}.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(partial_record.body(head), encoding="utf-8")
        _lane_integration_steps.integration_command(
            record,
            state,
            key,
            atk_script("wi", "edit", name, "--append", "--body-file", str(draft)),
            target,
            timeout=record["procedure_timeout"],
        )


_RESUME_AFTER_CONFLICT = "検証してから、解消した先端を--reviewed-headへ渡して`atk lane submit`をやり直す。"
_PREPARE_AFTER_CONFLICT = (
    "解消した先端を--reviewed-headへ渡し、{option}を足して`atk lane submit`をやり直す"
    "（準備コマンドを実行してから検証する。その前に手で行った検証は、古い依存での結果のため使わない）。"
)
_REVIEW_AFTER_CONFLICT = (
    "解消が統合先の変更への追随だけなら再レビューしない。レーン自身の変更の意味を変えた時だけ、"
    "変えた箇所を再レビューしてからやり直す"
)


def _verification_option(*, configured: bool) -> str:
    return "`--run-verification`" if configured else "`--run-verification '<コマンド>'`"


def _conflicting(base: str, names: typing.Iterable[str]) -> str:
    return f"統合先（{base}）のレーンへのマージが競合した: {'、'.join(names)}"


def _merge_target(worktree: pathlib.Path, head: str, base: str, *, prepares: bool, configured: bool) -> str:
    """ほかの担当がマージの前後に足したコミットは、確かめていないため取り込まない。 pyfltr: allow-comment(判断の理由)"""
    try:
        _lane_records.git(worktree, "-c", "submodule.recurse=false", "merge", "--no-edit", base)
    except ValueError as error:
        conflicts = _lane_records.git(worktree, "-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U")
        if not conflicts:
            raise
        prepare = _PREPARE_AFTER_CONFLICT.format(option=_verification_option(configured=configured))
        raise ActionableError(
            f"{_conflicting(base, conflicts.splitlines())}。競合はレーンの作業ツリーに残した: {worktree}",
            next_action=(
                "レーンの作業ツリーで競合を解消してコミットし、"
                f"{prepare if prepares else _RESUME_AFTER_CONFLICT}{_REVIEW_AFTER_CONFLICT}"
                f"{'' if configured else f'。{lane_judgment.VERIFICATION_SCOPE}'}"
            ),
        ) from error
    merged = _lane_records.git(worktree, "rev-parse", "HEAD")
    if _lane_records.git(worktree, "rev-list", "--parents", "-n1", merged).split()[1:] != [head, base]:
        raise _lane_records.changed_while_checking(head, merged)
    return merged


_PREPARE_KEY = "prepare_required"
"""統合先を取り込み、準備コマンドがまだ成功していない。途中で止まっても、次の実行が引き継ぐ。
pyfltr: allow-comment(判断の理由)
"""


def _prepare_merged(record: dict[str, typing.Any], state: dict[str, typing.Any]) -> None:
    """取り込みで変わった依存を、検証の前に作業ツリーへ反映する。 pyfltr: allow-comment(判断の理由)"""
    if not state.get(_PREPARE_KEY):
        return
    try:
        _lane_records.procedure(record, "prepare")
    except ValueError as error:
        raise ActionableError(
            f"統合先を取り込んだ後の準備コマンドが失敗したため、検証も統合先の更新もしていない: {error}",
            next_action="示した記録で原因を直し、同じ`atk lane submit`を再実行する（準備コマンドから続ける）",
        ) from error
    del state[_PREPARE_KEY]
    _lane_records.save(pathlib.Path(record["record_path"]), record)


def _record_verification_skipped(state: dict[str, typing.Any], reason: str) -> None:
    if "verification-skipped" not in state["completed"]:
        state["completed"].append("verification-skipped")
        state.setdefault("results", {})["verification-skipped"] = {"skipped": reason}


@dataclasses.dataclass(frozen=True)
class _Judged:
    target: pathlib.Path
    worktree: pathlib.Path
    target_head: str
    rows: list[lane_treatments.Row]
    described: list[str]
    settled: dict[str, typing.Any] | None = None
    landed: dict[str, typing.Any] | None = None
    no_merge: bool = False
    merging: bool = False
    awaits_verification: bool = False
    configured: bool = False
    needs_command: bool = False
    unprepared: bool = False
    publication: dict[str, typing.Any] = dataclasses.field(
        default_factory=lambda: {"status": "not_applicable", "reason": "取り込む変更なし"}
    )


def _checked(
    request: Request, record: dict[str, typing.Any], judged: _Judged, head: str, bypass_warnings: list[str]
) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {"check_only": True, "treatments": judged.described}
    if judged.settled is not None or judged.landed is not None:
        result["route"] = "取り込み済み"
        result["next_action"] = "指定の検査に合格した。変更は統合先に入っている。--check-onlyを外すと残る採否を終える"
        return result
    result["route"] = lane_judgment.Route.DIRECT.value
    worktree, target_head = judged.worktree, judged.target_head
    project = (
        []
        if judged.no_merge or judged.merging
        else [argv for argv, _ in _lane_integration_steps.project_verification(worktree, target_head, head)]
    )
    if judged.merging:
        action = "統合先が先に進んでいるため、先に統合先をマージして検証するか、--check-onlyを外してコマンドに取り込みを任せる"
    elif judged.needs_command:
        action = "統合先を取り込んだ先端が検証待ちである。" + (
            "準備コマンドを実行してから検証するため、検証はコマンドに任せる"
            if judged.unprepared
            else f"検証して`--reviewed-head {head}`を足すか、コマンドに検証を任せる"
        )
    else:
        action = (
            "この合格はproject_verificationの検査の合格を含まない。"
            "project_verificationの各argvをレーンの作業ツリーで実行し、成功してから--check-onlyを外す"
        )
    if judged.needs_command:
        action += (
            f"。任せる時は、実行する検証のコマンドを{_verification_option(configured=False)}で渡す"
            "（プロジェクトの設定（[tool.agent-toolkit.lane-integration]のverification）がないため、"
            f"コマンドを省いた`--run-verification`は断られる）。{lane_judgment.VERIFICATION_SCOPE}"
        )
    result |= {
        "target_contained": not judged.merging,
        "project_verification": project,
        "publication_commit_format": judged.publication,
        "next_action": f"指定の検査に合格した。{action}",
    }
    if bypass_warnings:
        result.update(bypass_warnings=bypass_warnings, bypass_reason=request.reason)
    return result


def _landed(state: dict[str, typing.Any], worktree: pathlib.Path, target_head: str) -> bool:
    """やり直すと、入った変更を二重に扱う。 pyfltr: allow-comment(判断の理由)"""
    return state["phase"] == "verified" and _lane_records.is_ancestor(worktree, state["new_head"], target_head)


def in_progress(record: dict[str, typing.Any], worktree: pathlib.Path) -> bool:
    state = record.get("integration")
    if state is None:
        return False
    _lane_integration_legacy.convert(state)
    if state["phase"] == "git-integrated":
        return True
    ref = f"refs/heads/{record['base_branch']}"
    return state["phase"] == "verified" and _landed(state, worktree, _lane_records.git(worktree, "rev-parse", ref))


def _verify(
    request: Request, record: dict[str, typing.Any], state: dict[str, typing.Any], worktree: pathlib.Path
) -> dict[str, typing.Any] | None:
    path = pathlib.Path(record["record_path"])
    no_merge = state["input"]["no_merge"]
    pending = state.get("merge_verification_required")
    required = [] if no_merge else _lane_integration_steps.project_verification(worktree, state["new_base"], state["new_head"])
    command = shlex.split(request.run_verification or "")
    if request.run_verification is None and not (pending and required):
        if pending:
            return dict(
                state,
                record_path=str(path),
                next_action=(
                    f"統合先を取り込んだ先端（{pending}）を検証していないため、統合先を更新していない。"
                    f"レーンの作業ツリーで検証し、成功したら同じ指定に`--reviewed-head {pending}`を足して再実行する。"
                    "コマンドに検証を任せる時は`--run-verification '<コマンド>'`を足す"
                    + ("" if required else f"。{lane_judgment.VERIFICATION_SCOPE}")
                ),
            )
        _record_verification_skipped(state, "担当が先に検証した先端のため、検証を実行しなかった")
        _lane_records.save(path, record)
        return None
    if not no_merge and (scope := _lane_integration_steps.empty_range(worktree, state["new_base"], state["new_head"])):
        state[_lane_integration_steps.EMPTY_RANGE_KEY] = scope
    if command:
        _lane_integration_steps.verify(record, state, [(command, True)], worktree, prefix="verification")
    elif not required and pending:
        raise ValueError(Check.MISTAKE.explain(lane_judgment.MISSING_VERIFICATION))
    elif not required:
        _record_verification_skipped(state, "--run-verificationを指定したが、コマンドもプロジェクトの検証の設定もなかった")
    if required:
        _lane_integration_steps.verify(record, state, required, worktree, prefix="verification-project")
    state.pop("merge_verification_required", None)
    _lane_records.save(path, record)
    return None


def _check_finalization(
    request: Request, record: dict[str, typing.Any], state: dict[str, typing.Any], target: pathlib.Path
) -> None:
    rows = state["input"]["wis"]
    if not _lane_records.is_ancestor(target, state["integrated_head"], "HEAD"):
        raise ValueError(
            Check.DATA.explain(f"統合先が取り込んだHEAD（{state['integrated_head']}）を含まない。統合先の履歴を確かめる")
        )
    names = _lane_records.allocation(record)["lane_wis"]
    if missing := sorted(set(lane_treatments.of(rows, _lane_records.FINALIZED_TREATMENTS)) - set(names)):
        raise ValueError(Check.OWNER.explain(f"今回閉じるWIがレーンの割当に無い: {missing}"))
    lane_treatments.check_answers(rows, request.answers)


def _finalize(
    request: Request,
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    target: pathlib.Path,
) -> None:
    path, rows = pathlib.Path(record["record_path"]), state["input"]["wis"]
    head, no_merge = state["input"]["reviewed_head"], state["input"]["no_merge"]
    # 取り込みの後にユーザーが書き直した回答を、読まずに閉じない。 pyfltr: allow-comment(判断の理由)
    _check_finalization(request, record, state, target)
    started = record.get("lane_started_at") or state["input"].get("lane_started_at")
    if started is not None and "finalization_values" not in state:
        state["finalization_values"] = _lane_integration_input.finalization_values(
            state, _lane_integration_input.lane_started_at(started)
        )
        record["lane_started_at"] = started
        _lane_records.save(path, record)
    note = (
        f"統合先を変えずに完了した（レーンの先端 {head[:7]}）"
        if no_merge
        else f"実行レビューを通し、{record['base_branch']}へ取り込んだ（{state['integrated_head'][:7]}。"
        "プッシュはまだ含まない）"
    )
    operations = {
        row["name"]: (
            _lane_integration_legacy.commands(record, state, row)
            if "commands" in row
            else lane_treatments.commands(row, _lane_records.integration_directory(record), note, record["lane"])
        )
        for row in rows
    }
    _record_partial_results(record, state, target)
    for name, argvs in operations.items():
        for index, argv in enumerate(argvs):
            _lane_integration_steps.integration_command(
                record, state, f"wis:{name}:{index}", argv, target, timeout=record["procedure_timeout"]
            )
    settled = lane_treatments.of(rows, _lane_records.SETTLED_TREATMENTS)
    if settled and "wi-review-archive" not in state["completed"]:
        plans_wi_review.archive_lane_review(settled)
        state["completed"].append("wi-review-archive")
        _lane_records.save(path, record)
    record["treatments"] = record.get("treatments", {}) | {
        row["name"]: row["treatment"] for row in rows if row["treatment"] != "untouched"
    }
    state["phase"] = "finalized"
    if request.force and request.reason is not None:
        state["bypass_reason"] = request.reason
    _lane_records.save(path, record)


def _judge(
    request: Request, record: dict[str, typing.Any], callers: frozenset[str], head: str, bypass_warnings: list[str]
) -> tuple[_Judged, list[ValueError]]:
    worktree = lane_judgment.require_lane(record, request.record)
    branch = record["base_branch"]
    target = _lane_integration_input.default_target_worktree(pathlib.Path(record["repo"]), branch)
    _lane_integration_input.assert_target_tree(record, target, branch, target_state=False)
    state: dict[str, typing.Any] | None = record.get("integration")
    _lane_integration_legacy.convert(state)
    allocation = _lane_records.allocation(record)
    names = allocation["lane_wis"]
    target_head = _lane_records.git(target, "rev-parse", "HEAD")
    if state is not None and _landed(state, worktree, target_head):
        state.update(phase="git-integrated", integrated_head=target_head)
    closing: dict[str, lane_treatments.Row] = {}
    if state is not None and state["phase"] == "git-integrated":
        lane_judgment.require_owned(record, callers)
        state["input"]["target"] = str(target)
        state["input"]["wis"], _ = _amended(state, dict(request.chosen), record, worktree)
        _check_finalization(request, record, state, target)
        rows = state["input"]["wis"]
        if not request.check_only or _lane_records.is_ancestor(worktree, head, target_head):
            dropped = lane_judgment.dropped_continued(record, rows, request.chosen, callers)
            shown = [row for row in rows if row["treatment"] != "continue" or row["name"] not in dropped]
            return _Judged(target, worktree, target_head, shown, lane_treatments.describe(shown), landed=state), []
        # 本実行は、入った変更の採否を終えてから、その後に足したコミットを判定する。 pyfltr: allow-comment(判断の理由)
        closing = {row["name"]: row for row in rows if row["treatment"] in _lane_records.SETTLED_TREATMENTS}
        names = [name for name in names if name not in closing]
    if (saved := settled(record, head, request.chosen, allocation["remaining_wis"])) is not None:
        lane_judgment.require_owned(record, callers)
        dropped = lane_judgment.dropped_continued(record, saved["input"]["wis"], request.chosen, callers)
        rows = [row for row in saved["input"]["wis"] if row["treatment"] != "continue" or row["name"] not in dropped]
        effective = {**saved, "input": {**saved["input"], "wis": rows}} if dropped else saved
        return _Judged(target, worktree, target_head, rows, lane_treatments.describe(rows), settled=effective), []
    unverified = unprepared = False
    interrupted = state if state is not None and state["phase"] not in {"git-integrated", "finalized"} else None
    if interrupted is not None:
        unprepared = _PREPARE_KEY in interrupted
        unverified = "merge_verification_required" in interrupted and not (request.confirmed or request.force)
    no_merge = _lane_records.is_ancestor(worktree, head, target_head)
    merging = not no_merge and not _lane_records.is_ancestor(worktree, target_head, head)
    awaits_verification = not no_merge and (merging or unverified or unprepared)
    configured = awaits_verification and bool(_lane_integration_steps.project_verification(target, target_head, head))
    needs_command = awaits_verification and not configured and not request.run_verification and not request.force
    judgment = lane_judgment.judge(
        lane_judgment.Subject(
            route=lane_judgment.Route.DIRECT,
            record=record,
            tree=worktree,
            head=head,
            callers=callers,
            names=names,
            chosen={name: row for name, row in request.chosen.items() if name not in closing},
            answers=request.answers,
            target_head=target_head,
            range_base=target_head,
            published=lane_publication.published_heads(worktree, branch),
            closing=closing,
            interrupted=interrupted["input"]["wis"] if interrupted is not None else (),
            check_only=request.check_only,
            force=request.force,
            warnings=bypass_warnings,
            verified_before=interrupted.get("new_head", interrupted["old_head"]) if interrupted is not None else None,
            verification_configured=configured,
            verification_missing=needs_command and request.run_verification is not None,
        )
    )
    judged = _Judged(
        target,
        worktree,
        target_head,
        judgment.rows,
        judgment.described,
        no_merge=no_merge,
        merging=merging,
        awaits_verification=awaits_verification,
        configured=configured,
        needs_command=needs_command,
        unprepared=unprepared,
        publication=judgment.publication,
    )
    return judged, judgment.problems


def integrate(request: Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    record = json.loads(request.record.read_text(encoding="utf-8"))
    bypass_warnings: list[str] = []
    judged, problems = _judge(request, record, callers, head, bypass_warnings)
    # 競合だけなら、本実行はレーンの作業ツリーに競合を残して止まる。 pyfltr: allow-comment(判断の理由)
    if request.check_only or any(not isinstance(problem, lane_judgment.ConflictError) for problem in problems):
        lane_judgment.require(problems)
    if request.check_only:
        return _checked(request, record, judged, head, bypass_warnings)
    lane_judgment.require_no_writers(
        judged.worktree, callers, request.writer_sessions, force=request.force, warnings=bypass_warnings
    )
    if judged.settled is not None:
        return _output(request, record, judged.settled, bypass_warnings)
    if judged.landed is not None:
        _finalize(request, record, judged.landed, judged.target)
        effective = (
            {**judged.landed, "input": {**judged.landed["input"], "wis": judged.rows}}
            if len(judged.rows) != len(judged.landed["input"]["wis"])
            else judged.landed
        )
        return _output(request, record, effective, bypass_warnings)
    # 判定の後に足されたコミットは、WIの扱いに反映していない。 pyfltr: allow-comment(判断の理由)
    _lane_records.require_head(judged.worktree, head)
    return _land(request, record, judged, head, bypass_warnings)


def _land(
    request: Request, record: dict[str, typing.Any], judged: _Judged, head: str, bypass_warnings: list[str]
) -> dict[str, typing.Any]:
    path, branch = request.record, record["base_branch"]
    target, worktree, target_head, no_merge = judged.target, judged.worktree, judged.target_head, judged.no_merge
    if (previous := record.get("integration")) is not None:
        record["previous_integration"] = _lane_records.integration_receipt(previous)
    state: dict[str, typing.Any] = {
        "input": {"reviewed_head": head, "target": str(target), "branch": branch, "no_merge": no_merge, "wis": judged.rows},
        "phase": "prepared",
        "completed": [],
        "old_head": head,
        "target_head": target_head,
    }
    if request.force and request.reason is not None:
        state["bypass_reason"] = request.reason
    if judged.unprepared:
        state[_PREPARE_KEY] = True
    record["integration"] = state
    _lane_records.save(path, record)
    if not no_merge:
        # 直前に確かめた後に統合先が進んでいても、更新の直前にもう一度照合する。 pyfltr: allow-comment(判断の理由)
        prepares = "prepare" in record["commands"]
        new_head = head
        if judged.merging:
            state.update(phase="merging", new_base=target_head)
            if prepares:
                state[_PREPARE_KEY] = True
            if not request.force:
                state["merge_verification_required"] = head
            _lane_records.save(path, record)
            new_head = _merge_target(worktree, head, target_head, prepares=prepares, configured=judged.configured)
        state.update(phase="verified", new_head=new_head, verified_base=target_head, new_base=target_head)
        # 準備の前に担当が行った検証は、古い依存での結果である。 pyfltr: allow-comment(判断の理由)
        if judged.awaits_verification and not request.force:
            state["merge_verification_required"] = new_head
        _lane_records.save(path, record)
        if judged.merging and request.force and request.run_verification is None:
            bypass_warnings.append(f"統合先を取り込んだ先端（{new_head}）の検証を--forceにより省いた")
        state["publication_commit_format"] = (
            verify_publication_candidate(worktree, new_head, branch) if judged.merging else judged.publication
        )
        _lane_records.save(path, record)
        _prepare_merged(record, state)
    if (waiting := _verify(request, record, state, worktree)) is not None:
        return waiting
    advanced = _update_target(record, state, target, worktree)
    if advanced is not None:
        return dict(state, target_advanced=advanced, record_path=str(path))
    _finalize(request, record, state, target)
    return _output(request, record, state, bypass_warnings)


def _output(
    request: Request, record: dict[str, typing.Any], state: dict[str, typing.Any], bypass_warnings: list[str]
) -> dict[str, typing.Any]:
    output = dict(state, record_path=record["record_path"])
    if bypass_warnings:
        output.update(bypass_warnings=bypass_warnings, bypass_reason=request.reason)
    return output
