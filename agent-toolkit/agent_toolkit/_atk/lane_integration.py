from __future__ import annotations

import dataclasses
import json
import pathlib
import shlex
import sys
import typing

from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_integration_legacy as _lane_integration_legacy
from agent_toolkit._atk import lane_integration_steps as _lane_integration_steps
from agent_toolkit._atk import lane_merge_preflight, lane_publication, lane_treatments, outcome, plans_wi_review
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk import lane_integration_checks, lane_merge_groups, publisher_gate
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
        _require_merge_groups(state["input"]["wis"])
    # 取り込む変更がない時も同じ排他を取る。
    # 他レーンのfast-forwardが一時的に作るロックファイルを、中断状態と誤判定しないためである。
    # pyfltr: allow-comment(判断の理由)
    with _lane_records.target_locked(record, branch):
        _lane_integration_input.assert_integration_tree(record, target, branch)
        if not no_merge:
            expected = state.get("new_base") or state.get("verified_base")
            current = _lane_records.git(target, "rev-parse", "HEAD")
            if current not in {expected, state["new_head"]}:
                return {"expected": expected or "", "actual": current}
        if not no_merge:
            if _lane_records.git(worktree, "rev-parse", "HEAD") != state["new_head"]:
                raise ValueError(Check.MISTAKE.explain("検証済みHEADが変わっている"))
            _lane_integration_input.assert_target_untracked_clear(target, state["new_head"])
            _lane_records.git(target, "merge", "--ff-only", state["new_head"])
        state.update(phase="git-integrated", integrated_head=_lane_records.git(target, "rev-parse", "HEAD"))
        _lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def _require_merge_groups(rows: typing.Iterable[lane_treatments.Row]) -> None:
    finalized = lane_treatments.of(rows, _lane_records.FINALIZED_TREATMENTS)
    lane_merge_groups.require_complete(
        _plan_locations.private_notes_root(), {wi: _lane_integration_steps.local_wi_text(wi) for wi in finalized}
    )


def _wi_trailers(tree: pathlib.Path, include: str, exclude: str) -> set[str]:
    listed = _lane_records.git(tree, "log", "--format=%(trailers:key=WI,valueonly)", include, f"^{exclude}")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def _accept_restart_from(tree: pathlib.Path, previous: str, reviewed: str, rows: typing.Iterable[lane_treatments.Row]) -> None:
    """一部の成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して 検証からやり直す。
    止めるのは、外したコミットの`WI:`が採用を指定したWIを指し、再レビューしたHEADの側に 同じWIのコミットがない場合で、統
    合先に成果のないWIを採用する誤りを防ぐ。 pyfltr: allow-comment(判断の理由)
    """
    if _lane_records.is_ancestor(tree, previous, reviewed):
        return
    adopting = {row["name"] for row in rows if row["treatment"] == "adopt" and "commit" not in row}
    if lost := sorted((_wi_trailers(tree, previous, reviewed) & adopting) - _wi_trailers(tree, reviewed, previous)):
        raise ValueError(
            Check.MISTAKE.explain(
                f"再レビューしたHEADが、採用するWIの成果を前回検証したHEAD（{previous}）から外している: {lost}。"
                "外した成果を戻して再レビューするか、`--leave <WI>`を付けて同じ`atk lane submit`を再実行する"
            )
        )


def _check_range(
    record: dict[str, typing.Any],
    rows: typing.Sequence[lane_treatments.Row],
    unlabeled: str | None,
    worktree: pathlib.Path,
    reviewed: str,
    target_head: str,
) -> None:
    if unlabeled is not None:
        raise ValueError(Check.MISTAKE.explain(unlabeled))
    published = lane_publication.published_heads(worktree, record["base_branch"])
    planned = {row["name"]: lane_treatments.PLANNED.get(row["treatment"]) for row in rows}
    if idle := [
        wi
        for wi in lane_publication.trailer_wis(worktree, target_head, reviewed, published, planned=planned)
        if wi.state in {WI_STATE_INBOX, WI_STATE_HOLD} and wi.settlement is None
    ]:
        raise ValueError(
            Check.MISTAKE.explain(
                "処置を終えていないinbox・holdのWIのコミットが取り込み範囲にある:\n"
                + "\n".join(f"- {wi.describe()}" for wi in idle)
                + "\n次の操作: この取り込みで扱うWIは`atk wi start-processing`で着手し"
                "（holdのWIの着手にはユーザーの指示が要る）、"
                "レーンの割当（`atk lane create --wi`）へ加える"
                "（公開後の確認だけが残るなら、`atk wi check-after-release <AWI>`で分けてから採用する）。"
                "扱わないWIのコミットは承認HEADの取り込み範囲から外して再レビューする。"
                "いずれも同じ`atk lane submit`を再実行する"
            )
        )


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
            for name in sorted(requested)
            if any(key.startswith(f"wis:{name}:") for key in state["completed"])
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
        if head in partial_record.heads(_lane_integration_steps.local_wi_text(name)):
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


def _changed_while_checking(head: str, current: str) -> ValueError:
    return ValueError(
        Check.MISTAKE.explain(f"確かめている間に、レーンの先端が{head}から{current}へ変わった。同じ指定で再実行する")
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
                f"{'' if configured else f'。{_VERIFICATION_SCOPE}'}"
            ),
        ) from error
    merged = _lane_records.git(worktree, "rev-parse", "HEAD")
    if _lane_records.git(worktree, "rev-list", "--parents", "-n1", merged).split()[1:] != [head, base]:
        raise _changed_while_checking(head, merged)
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


_VERIFICATION_SCOPE = (
    "検証では、レーンが変えた全ファイルを、文書とスキルも含めて調べる。"
    "チェックの設定がレーンか統合先で変わっていれば、もう一方が変えたファイルも、取り込んだ後の設定で調べる"
    "（取り込みの前の合格は代わりにならない）"
)
_MISSING_VERIFICATION = (
    "統合先の取り込みの後に動かす検証がない。プロジェクトの設定（[tool.agent-toolkit.lane-integration]のverification）に書くか、"
    f"`--run-verification '<コマンド>'`で渡す。{_VERIFICATION_SCOPE}"
)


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
    conflicts: list[str] = dataclasses.field(default_factory=list)
    publication: dict[str, typing.Any] = dataclasses.field(
        default_factory=lambda: {"status": "not_applicable", "reason": "取り込む変更なし"}
    )


def _labels(rows: typing.Iterable[lane_treatments.Row]) -> list[str]:
    return [f"{row['name']}: {lane_treatments.LABELS[row['treatment']]}" for row in rows]


def _checked(
    request: Request, record: dict[str, typing.Any], judged: _Judged, head: str, bypass_warnings: list[str]
) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {"check_only": True, "treatments": judged.described}
    if judged.settled is not None or judged.landed is not None:
        result["next_action"] = "指定の検査に合格した。変更は統合先に入っている。--check-onlyを外すと残る採否を終える"
        return result
    if judged.conflicts:
        # 本実行は、競合をレーンの作業ツリーに残して止まる。 pyfltr: allow-comment(判断の理由)
        prepare = "準備コマンドの実行と" if "prepare" in record["commands"] else ""
        raise ActionableError(
            _conflicting(judged.target_head, judged.conflicts),
            next_action=f"レーンの作業ツリーで`git merge {judged.target_head}`を実行し、"
            f"競合を解いて{prepare}検証とコミットをする。{_REVIEW_AFTER_CONFLICT}"
            f"{'' if judged.configured else f'。{_VERIFICATION_SCOPE}'}",
        )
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
            f"コマンドを省いた`--run-verification`は断られる）。{_VERIFICATION_SCOPE}"
        )
    result |= {
        "target_contained": not judged.merging,
        "project_verification": project,
        "project_verification_checks": lane_integration_checks.describe(worktree, target_head, head, project),
        "publication_commit_format": judged.publication,
        "next_action": f"指定の検査に合格した。{action}",
    }
    if bypass_warnings:
        result.update(bypass_warnings=bypass_warnings, bypass_reason=request.reason)
    return result


def _guard_range(
    request: Request,
    record: dict[str, typing.Any],
    rows: typing.Sequence[lane_treatments.Row],
    unlabeled: str | None,
    worktree: pathlib.Path,
    head: str,
    target_head: str,
    bypass_warnings: list[str],
) -> None:
    try:
        _check_range(record, rows, unlabeled, worktree, head, target_head)
    except ValueError as error:
        if not request.force:
            raise
        bypass_warnings.append(f"{error}（--forceにより続行した）")


def _check_writers(request: Request, callers: frozenset[str], worktree: pathlib.Path, bypass_warnings: list[str]) -> None:
    excluded: frozenset[str] = frozenset([*callers, *request.writer_sessions, *_lane_activity.caller_chain()])
    writers = _lane_activity.unowned_writers((worktree,), excluded)
    if not writers:
        return
    message = f"レーンの作業ツリーで、ほかの担当が稼働中: {len(writers)}件。" + "; ".join(
        writer.describe() for writer in writers
    )
    if not request.force:
        raise ValueError(
            Check.MISTAKE.explain(
                message + "。各担当の担当範囲と取り込みへの合意を確かめ、合意した担当は--writer-sessionへ反復指定し、"
                "合意しない担当は終了を待ってから同じ`atk lane submit`を再実行する。"
                "読み取りだけの補助の担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい"
            )
        )
    bypass_warnings.append(f"{message}（--forceにより続行した）")


def _finished_base(record: dict[str, typing.Any], state: dict[str, typing.Any] | None, tree: pathlib.Path, head: str) -> str:
    previous = state or record.get("previous_integration") or {}
    finished = (previous.get("new_head") or previous.get("old_head")) if previous.get("phase") == "finalized" else None
    if finished is not None and _lane_records.is_ancestor(tree, finished, head):
        return finished
    return record["initial_head"]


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
                    + ("" if required else f"。{_VERIFICATION_SCOPE}")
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
        raise ValueError(Check.MISTAKE.explain(_MISSING_VERIFICATION))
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
            else lane_treatments.commands(row, _lane_records.integration_directory(record), note)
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
) -> _Judged:
    if record["record_path"] != str(request.record):
        raise ValueError(Check.DATA.explain("レーンの登録の所在が記録と異なる"))
    _lane_records.drop_selection_file(record)
    _lane_records.require_integrable_leases(record, callers)
    _lane_records.require_worktree(record)
    if "lane_started_at" in record:
        _lane_integration_input.check_lane_started_before_now(
            _lane_integration_input.lane_started_at(record["lane_started_at"])
        )
    branch = record["base_branch"]
    target = _lane_integration_input.default_target_worktree(pathlib.Path(record["repo"]), branch)
    worktree = _lane_integration_input.assert_integration_tree(record, target, branch, target_state=False)
    state: dict[str, typing.Any] | None = record.get("integration")
    _lane_integration_legacy.convert(state)
    names = _lane_records.allocation(record)["lane_wis"]
    current = _lane_records.git(worktree, "rev-parse", "HEAD")
    target_head = _lane_records.git(target, "rev-parse", "HEAD")
    if state is not None and _landed(state, worktree, target_head):
        state.update(phase="git-integrated", integrated_head=target_head)
    closing: list[str] = []
    if state is not None and state["phase"] == "git-integrated":
        state["input"]["target"] = str(target)
        state["input"]["wis"], _ = _amended(state, dict(request.chosen), record, worktree)
        _check_finalization(request, record, state, target)
        rows = state["input"]["wis"]
        if not request.check_only or _lane_records.is_ancestor(worktree, head, target_head):
            return _Judged(target, worktree, target_head, rows, _labels(rows), landed=state)
        # 本実行は、入った変更の採否を終えてから、その後に足したコミットを判定する。 pyfltr: allow-comment(判断の理由)
        closing = lane_treatments.of(rows, _lane_records.SETTLED_TREATMENTS)
        names = [name for name in names if name not in closing]
    if (saved := settled(record, head, request.chosen, names)) is not None:
        rows = saved["input"]["wis"]
        return _Judged(target, worktree, target_head, rows, _labels(rows), settled=saved)
    if current != head:
        raise _changed_while_checking(head, current)
    carried: dict[str, lane_treatments.Row] = {}
    unverified = unprepared = False
    interrupted = state if state is not None and state["phase"] not in {"git-integrated", "finalized"} else None
    if interrupted is not None:
        carried = lane_treatments.carried(row for row in interrupted["input"]["wis"] if row["name"] in names)
        unprepared = _PREPARE_KEY in interrupted
        unverified = "merge_verification_required" in interrupted and not (request.confirmed or request.force)
    no_merge = _lane_records.is_ancestor(worktree, head, target_head)
    chosen = lane_treatments.combined(carried, {name: row for name, row in request.chosen.items() if name not in closing})
    lane_treatments.resolve(chosen, worktree, head, target_head, no_merge=no_merge)
    facts, orphans = lane_treatments.read_facts(
        names,
        worktree,
        _finished_base(record, state, worktree, head) if no_merge else record["initial_head"],
        target_head,
        head,
        _lane_publication_heads(worktree, branch),
        no_merge=no_merge,
    )
    decision = lane_treatments.decide(names, chosen, facts, orphans)
    rows = decision.rows
    described = [lane_treatments.describe(row, facts[row["name"]]) for row in rows]
    if request.check_only:
        for line in described:
            print(f"{outcome.INFO_PREFIX}{line}", file=sys.stderr)
    lane_treatments.require(decision.problems)
    lane_treatments.check_answers(rows, request.answers)
    merging = not no_merge and not _lane_records.is_ancestor(worktree, target_head, head)
    awaits_verification = not no_merge and (merging or unverified or unprepared)
    configured = awaits_verification and bool(_lane_integration_steps.project_verification(target, target_head, head))
    needs_command = awaits_verification and not configured and not request.run_verification and not request.force
    if needs_command and request.run_verification is not None:
        raise ValueError(Check.MISTAKE.explain(_MISSING_VERIFICATION))
    if interrupted is not None:
        _accept_restart_from(worktree, interrupted.get("new_head", interrupted["old_head"]), head, rows)
    judged = _Judged(
        target,
        worktree,
        target_head,
        rows,
        described,
        no_merge=no_merge,
        merging=merging,
        awaits_verification=awaits_verification,
        configured=configured,
        needs_command=needs_command,
        unprepared=unprepared,
        conflicts=lane_merge_preflight.conflicting_files(worktree, target_head, head) if merging else [],
    )
    if no_merge:
        return judged
    _require_merge_groups(rows)
    _guard_range(request, record, rows, decision.unlabeled, worktree, head, target_head, bypass_warnings)
    return dataclasses.replace(judged, publication=verify_publication_candidate(worktree, head, branch))


def integrate(request: Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    record = json.loads(request.record.read_text(encoding="utf-8"))
    bypass_warnings: list[str] = []
    judged = _judge(request, record, callers, head, bypass_warnings)
    if request.check_only:
        return _checked(request, record, judged, head, bypass_warnings)
    _check_writers(request, callers, judged.worktree, bypass_warnings)
    if judged.settled is not None:
        return _output(request, record, judged.settled, bypass_warnings)
    if judged.landed is not None:
        _finalize(request, record, judged.landed, judged.target)
        return _output(request, record, judged.landed, bypass_warnings)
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


def _lane_publication_heads(worktree: pathlib.Path, branch: str) -> tuple[str, ...]:
    return lane_publication.published_heads(worktree, branch)


def _output(
    request: Request, record: dict[str, typing.Any], state: dict[str, typing.Any], bypass_warnings: list[str]
) -> dict[str, typing.Any]:
    output = dict(state, record_path=record["record_path"])
    if bypass_warnings:
        output.update(bypass_warnings=bypass_warnings, bypass_reason=request.reason)
    return output
