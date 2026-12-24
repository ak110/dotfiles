"""レビュー済みのレーンを統合先へ取り込み、WIの採否まで終える。呼び出し元は`lane_submit`だけである。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import shlex
import sys
import typing
import uuid

from agent_toolkit._atk import lane_deferred, lane_publication, lane_treatments, outcome, plans_wi_review
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_integration_legacy as _lane_integration_legacy
from agent_toolkit._atk import lane_integration_steps as _lane_integration_steps
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import lease as _wi_lease
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk import lane_integration_checks, lane_merge_groups, publisher_gate
lazy from agent_toolkit._git.commit_format import verify_publication_candidate


@dataclasses.dataclass(frozen=True)
class Request:
    """担当がツールの判断に足した指定。  pyfltr: allow-comment"""

    record: pathlib.Path
    chosen: typing.Mapping[str, lane_treatments.Row] = dataclasses.field(default_factory=dict)
    answers: typing.Mapping[str, object] = dataclasses.field(default_factory=dict)
    """閉じるUWIごとの、回答の反映先か保存対象外の理由と、読んだ最後の投稿のID。  pyfltr: allow-comment"""
    confirmed: bool = False
    """担当が、検証とレビューを終えた先端だと示したか。  pyfltr: allow-comment"""
    check_only: bool = False
    writer_sessions: tuple[str, ...] = ()
    run_verification: str | None = None
    without_merge: bool = False
    force: bool = False
    reason: str | None = None


def _update_target(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    target: pathlib.Path,
    worktree: pathlib.Path,
) -> dict[str, str] | None:
    """統合先を更新する短い区間。統合先が準備の前提から進んでいれば更新せず、前提と現在のHEADを返す。

    検証と人の判断は区間の外で終えておき、統合先単位の排他は統合先HEADの確認と更新の間だけ保持する。
    前進を検出した場合は工程を変えずに返し、呼び出し元が統合先の取り込みからやり直す。  pyfltr: allow-comment
    """
    no_merge, branch = state["input"]["no_merge"], state["input"]["branch"]
    if not no_merge and (repo := git_remote.resolve_repo_identifier(str(target))) is not None:
        try:
            publisher_gate.require_publisher(repo)
        except RuntimeError as error:
            raise ValueError(str(error)) from error
    if not no_merge:
        _require_merge_groups(state["input"]["wis"])
    # 取り込む変更がない時も同じ排他を取る。  # pyfltr: allow-comment
    # 他レーンのfast-forwardが一時的に作るロックファイルを、中断状態と誤判定しないためである。  # pyfltr: allow-comment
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
    """同じmerge_branchの組を、今回最終化するWIで数える。  pyfltr: allow-comment"""
    finalized = lane_treatments.of(rows, _lane_records.FINALIZED_TREATMENTS)
    lane_merge_groups.require_complete(
        _plan_locations.private_notes_root(), {wi: _lane_integration_steps.local_wi_text(wi) for wi in finalized}
    )


def _wi_trailers(tree: pathlib.Path, include: str, exclude: str) -> set[str]:
    listed = _lane_records.git(tree, "log", "--format=%(trailers:key=WI,valueonly)", include, f"^{exclude}")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def _accept_restart_from(tree: pathlib.Path, previous: str, reviewed: str, rows: typing.Iterable[lane_treatments.Row]) -> None:
    """前回検証したHEADを祖先に持たない再レビューも受け付け、採用するWIの成果を外した場合だけ止める。  pyfltr: allow-comment

    一部の成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して
    検証からやり直す。止めるのは、外したcommitの`WI:`が採用を指定したWIを指し、再レビューしたHEADの側に
    同じWIのcommitがない場合で、統合先に成果のないWIを採用する誤りを防ぐ。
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
    """統合範囲のcommitの`WI:`の行と、WIの扱い・状態・観測の記録が合い、公開前の照合で止まらないことを確かめる。

    割当に依らず、範囲の未公開のcommitが示すinbox・holdのWIは、公開前の照合と同じ判定で処置済みとならず、
    この統合でも処置しないなら拒否する。  pyfltr: allow-comment
    """
    if unlabeled is not None:
        raise ValueError(Check.MISTAKE.explain(unlabeled))
    published = lane_publication.published_heads(worktree, record["base_branch"])
    observing = lane_treatments.observable(rows)
    required = lane_deferred.integrating_deferred_wis(observing, worktree, target_head, reviewed, published)
    if missing := sorted(required - _wi_trailers(worktree, reviewed, target_head)):
        raise ValueError(
            Check.MISTAKE.explain(
                f"統合前の承認HEADにWI: trailerが無い: {', '.join(missing)}。"
                "commitメッセージに該当するWI: <ファイル名>を付け、同じ`atk lane submit`を再実行する"
            )
        )
    if problems := lane_deferred.integrating_deferred_problems(observing, worktree, target_head, reviewed, published):
        raise ValueError(
            Check.MISTAKE.explain(
                "\n".join((lane_deferred.DEFERRED_PROBLEMS_REASON, *(f"- {line}" for line in problems)))
                + "\n次の操作: `atk wi record-observation <AWI>`で、承認HEADまでの未公開のcommitを"
                "実装commitとした再開記録を保存し、同じ`atk lane submit`を再実行する"
            )
        )
    planned = {row["name"]: lane_treatments.PLANNED.get(row["treatment"]) for row in rows}
    if idle := [
        wi
        for wi in lane_publication.trailer_wis(worktree, target_head, reviewed, published, planned=planned)
        if wi.state in {WI_STATE_INBOX, WI_STATE_HOLD} and wi.settlement is None
    ]:
        raise ValueError(
            Check.MISTAKE.explain(
                "処置を終えていないinbox・holdのWIのcommitが統合範囲にある:\n"
                + "\n".join(f"- {wi.describe()}" for wi in idle)
                + "\n次の操作: この統合で扱うWIは`atk wi start-processing`で着手し（holdのWIの着手にはユーザーの指示が要る）、"
                "レーンの割当（`atk lane create --wi`）へ加える"
                "（公開後の確認だけが残るなら、`atk wi check-after-release <AWI>`で分けてから採用する）。"
                "扱わないWIのcommitは承認HEADの統合範囲から外して再レビューする。いずれも同じ`atk lane submit`を再実行する"
            )
        )


def settled(
    record: typing.Mapping[str, typing.Any],
    head: str,
    chosen: typing.Mapping[str, lane_treatments.Row],
    names: typing.Iterable[str],
) -> dict[str, typing.Any] | None:
    """同じ先端・指定・割当の取り込みを終えていれば、その結果を返す。  pyfltr: allow-comment"""
    state = record.get("integration")
    if state is None or state["phase"] != "finalized" or head != (state.get("new_head") or state["old_head"]):
        return None
    saved = {row["name"]: row for row in state["input"]["wis"]}
    same = all(lane_treatments.same_choice(row, saved.get(name)) for name, row in chosen.items())
    return state if same and saved.keys() >= set(names) else None


def _start_of(state: dict[str, typing.Any]) -> str:
    """統合を始めた時の統合先。手動の統合を整合させた記録には基点だけがある。  pyfltr: allow-comment"""
    return state.get("target_head") or state["verified_base"]


def _amended(
    state: dict[str, typing.Any],
    requested: dict[str, lane_treatments.Row],
    record: dict[str, typing.Any],
    tree: pathlib.Path,
) -> tuple[list[lane_treatments.Row], dict[str, lane_treatments.Facts]]:
    """Git統合の後の扱い。操作を済ませていないWIだけを新しい指定へ替え、同じ指定は通す。  pyfltr: allow-comment"""
    rows = {row["name"]: row for row in state["input"]["wis"]}
    requested = {name: row for name, row in requested.items() if not lane_treatments.same_choice(row, rows.get(name))}
    lane_treatments.require(
        [f"{name}: この統合に含まれないWIには扱いを指定できない" for name in sorted(requested.keys() - rows.keys())]
        + [
            f"{name}: 統合後の操作の一部を済ませたため、扱いを変えられない。指定を外す"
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
    """処理を続けるWIと、未公開のcommitを残して戻すWIの本文へ、統合した承認HEADを途中成果の統合記録として追記する。

    差し戻しの後は別の担当が着手できるため、WIの状態を変える操作より先に行う。  pyfltr: allow-comment
    """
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


_RESUME_AFTER_CONFLICT = (
    "検証してから、解消した先端を--reviewed-headへ渡して`atk lane submit`をやり直す。"
    "解消が統合先の変更への追随だけなら再レビューしない。レーン自身の変更の意味を変えた時だけ、"
    "変えた箇所を再レビューしてからやり直す"
)


def _merge_target(worktree: pathlib.Path, base: str) -> None:
    """統合先をレーンへmergeする。競合は作業ツリーに残し、対象のファイルと再開の手順を示す。  pyfltr: allow-comment"""
    try:
        _lane_records.git(worktree, "-c", "submodule.recurse=false", "merge", "--no-edit", base)
    except ValueError as error:
        conflicts = _lane_records.git(worktree, "-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U")
        if not conflicts:
            raise
        raise ActionableError(
            f"統合先（{base}）のレーンへのmergeが競合した: {'、'.join(conflicts.splitlines())}。"
            f"競合はレーンの作業ツリーに残した: {worktree}",
            next_action=f"レーンの作業ツリーで競合を解消してcommitし、{_RESUME_AFTER_CONFLICT}",
        ) from error


def _record_verification_skipped(state: dict[str, typing.Any], reason: str) -> None:
    """コマンドが検証を実行せずに進めたことと理由を、結果の`verification-skipped`へ1件残す。  pyfltr: allow-comment"""
    if "verification-skipped" not in state["completed"]:
        state["completed"].append("verification-skipped")
        state.setdefault("results", {})["verification-skipped"] = {"skipped": reason}


_MISSING_VERIFICATION = (
    "統合先の取り込みの後に動かす検証がない。プロジェクトの設定（[tool.agent-toolkit.lane-integration]のverification）に書くか、"
    "`--run-verification '<コマンド>'`で渡す"
)


def _check_input(
    request: Request,
    record: dict[str, typing.Any],
    worktree: pathlib.Path,
    target_head: str,
    head: str,
    rows: typing.Sequence[lane_treatments.Row],
    facts: typing.Mapping[str, lane_treatments.Facts],
    unlabeled: str | None,
    *,
    no_merge: bool,
    bypass_warnings: list[str],
) -> dict[str, typing.Any]:
    """`--check-only`: 取り込みと同じ判定で入力だけを確かめ、登録・統合先・レーンのbranchを変えずに返す。  pyfltr: allow-comment

    稼働中の担当の検査と、統合先の作業ツリーの静止の確認は取り込みの時点の状態に依るため、本実行に任せる。
    """
    contained = no_merge or _lane_records.is_ancestor(worktree, target_head, head)
    project: list[list[str]] = []
    publication = {"status": "not_applicable", "reason": "取り込む変更なし"}
    if not no_merge:
        _require_merge_groups(rows)
        _guard_range(request, record, rows, unlabeled, worktree, head, target_head, bypass_warnings)
        publication = verify_publication_candidate(worktree, head, record["base_branch"])
        if contained:
            project = [argv for argv, _ in _lane_integration_steps.project_verification(worktree, target_head, head)]
    result: dict[str, typing.Any] = {
        "check_only": True,
        "target_contained": contained,
        "treatments": [lane_treatments.describe(row, facts[row["name"]]) for row in rows],
        "project_verification": project,
        "project_verification_checks": lane_integration_checks.describe(worktree, target_head, head, project),
        "publication_commit_format": publication,
        "next_action": (
            "指定の検査に合格した。この合格はproject_verificationの検査の合格を含まない。"
            "project_verificationの各argvをレーンの作業ツリーで実行し、成功してから--check-onlyを外す"
            if contained
            else "指定の検査に合格した。統合先が先に進んでいるため、先に統合先をmergeして検証するか、"
            "--check-onlyを外してコマンドに取り込みを任せる"
        ),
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


_OBSERVATION_STAGE = "deferred-observation-metadata"


def _freeze_observations(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    tree: pathlib.Path,
    approved: str,
    *,
    legacy_started: datetime.datetime | None = None,
) -> None:
    candidates = lane_deferred.observed_deferred_wis(lane_treatments.observable(state["input"]["wis"]), tree, approved)
    no_merge = state["input"]["no_merge"]
    commits = {
        name: commit
        for name, (wi_state, commit) in candidates.items()
        if wi_state == WI_STATE_PROCESSING and (no_merge or not _lane_records.is_ancestor(tree, commit, state["target_head"]))
    }
    if legacy_started is not None:
        transferred = state["results"]["deferred-owner-transfer"]["transferred"]
        commits = {name: commit for name, commit in commits.items() if name in transferred}
    intents = lane_deferred.freeze_observation_intents(
        _plan_locations.private_notes_root(), commits, legacy_started=legacy_started
    )
    if intents:
        state["deferred_observations"] = {
            "operation_id": uuid.uuid4().hex,
            "intents": {name: dataclasses.asdict(intent) for name, intent in intents.items()},
            "legacy": legacy_started is not None,
        }
    else:
        state["deferred_observations"] = None
    _lane_records.save(pathlib.Path(record["record_path"]), record)


def _legacy_owner_transfer_start(state: dict[str, typing.Any]) -> datetime.datetime | None:
    if "deferred-owner-transfer" not in state.get("completed", ()) or state.get("bypass_reason"):
        return None
    transfer = (state.get("results") or {}).get("deferred-owner-transfer")
    if not isinstance(transfer, dict) or not isinstance(transfer.get("transferred"), list) or not transfer["transferred"]:
        return None
    # completed_atは確定の書込より先に採る。その後の所有移転の上限ではなく、探索の下限に使う。  # pyfltr: allow-comment
    raw = (state.get("finalization_values") or {}).get("completed_at")
    try:
        timestamp = datetime.datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return timestamp if timestamp is not None and timestamp.tzinfo is not None else None


def _finalize_observations(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    target: pathlib.Path,
    reviewed: str,
) -> None:
    if _OBSERVATION_STAGE in state["completed"]:
        return
    integrated = state.get("integrated_head")
    if (
        not isinstance(integrated, str)
        or not _lane_records.is_ancestor(target, integrated, "HEAD")
        or not _lane_records.is_ancestor(target, reviewed, integrated)
    ):
        return
    if "deferred_observations" not in state and (started := _legacy_owner_transfer_start(state)) is not None:
        _freeze_observations(record, state, target, reviewed, legacy_started=started)
    frozen = state.get("deferred_observations")
    legacy_started = _legacy_owner_transfer_start(state) if frozen is not None and frozen.get("legacy") is True else None
    if frozen is not None and frozen.get("legacy") is True and legacy_started is None:
        return
    if frozen is not None and (repository := git_remote.resolve_repo_identifier(str(target))) is not None:
        path = pathlib.Path(record["record_path"])

        def record_receipts(outputs: dict[str, str]) -> None:
            frozen["receipts"] = outputs
            _lane_records.save(path, record)

        updates = lane_deferred.finalize_observation_metadata(
            _plan_locations.private_notes_root(),
            target,
            lane_deferred.ObservationFinalization(
                repository=repository,
                integrated_head=integrated,
                base_branch=record["base_branch"],
                intents={name: lane_deferred.ObservationIntent(**raw) for name, raw in frozen["intents"].items()},
                operation_id=frozen["operation_id"],
                receipts=frozen.get("receipts", {}),
                no_merge=state["input"]["no_merge"],
                legacy_started=legacy_started,
            ),
            now=datetime.datetime.now(datetime.UTC),
            record_receipts=record_receipts,
        )
        if updates:
            state.setdefault("results", {})[_OBSERVATION_STAGE] = {"removed_merge_branches": updates}
    state["completed"].append(_OBSERVATION_STAGE)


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


def _finished_base(record: dict[str, typing.Any], tree: pathlib.Path, head: str) -> str:
    """取り込む変更がない時に、commitを数え始める位置。前の取り込みで終えた分は数えない。  pyfltr: allow-comment"""
    previous = record.get("previous_integration") or {}
    finished = (previous.get("new_head") or previous.get("old_head")) if previous.get("phase") == "finalized" else None
    if finished is not None and _lane_records.is_ancestor(tree, finished, head):
        return finished
    return record["initial_head"]


def _landed(state: dict[str, typing.Any], worktree: pathlib.Path, target_head: str) -> bool:
    """統合先を更新した直後に止まったか。やり直すと、入った変更を二重に扱う。  pyfltr: allow-comment"""
    return state["phase"] == "verified" and _lane_records.is_ancestor(worktree, state["new_head"], target_head)


def in_progress(record: dict[str, typing.Any], worktree: pathlib.Path) -> bool:
    """統合先へ入った変更の、WIの採否が残っているか。  pyfltr: allow-comment"""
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
    """設定か指定の検証を実行する。検証が要るのに実行できなければ、担当の次の操作を返す。  pyfltr: allow-comment"""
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


def _finalize(
    request: Request,
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    target: pathlib.Path,
) -> None:
    """統合先に入った変更のWIの採否と、登録の記録を終える。  pyfltr: allow-comment"""
    path, rows = pathlib.Path(record["record_path"]), state["input"]["wis"]
    head, no_merge = state["input"]["reviewed_head"], state["input"]["no_merge"]
    if not _lane_records.is_ancestor(target, state["integrated_head"], "HEAD"):
        raise ValueError(
            Check.DATA.explain(f"統合先が統合したHEAD（{state['integrated_head']}）を含まない。統合先の履歴を確かめる")
        )
    names = _lane_records.allocation(record)["lane_wis"]
    if missing := sorted(set(lane_treatments.of(rows, _lane_records.FINALIZED_TREATMENTS)) - set(names)):
        raise ValueError(Check.OWNER.explain(f"今回閉じるWIがレーンの割当に無い: {missing}"))
    # 取り込みの後にユーザーが書き直した回答を、読まずに閉じない。  # pyfltr: allow-comment
    lane_treatments.check_answers(rows, request.answers)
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
        else f"実行レビューを通した統合（{state['integrated_head'][:7]}）で完了した"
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
    if not request.force and _OBSERVATION_STAGE not in state["completed"]:
        _finalize_observations(record, state, target, head)
        _lane_records.save(path, record)
    if "deferred-owner-transfer" not in state["completed"]:
        deferred_candidates = lane_deferred.observed_deferred_wis(
            lane_treatments.observable(rows), target, state["integrated_head"]
        )
        deferred_names = sorted(
            name
            for name, (wi_state, commit) in deferred_candidates.items()
            if wi_state == WI_STATE_PROCESSING and not _lane_records.is_ancestor(target, commit, state["target_head"])
        )
        if deferred_names:
            transferred = _wi_lease.transfer_deferred_owners(
                _plan_locations.private_notes_root(),
                deferred_names,
                now=datetime.datetime.now(datetime.UTC),
            )
            state.setdefault("results", {})["deferred-owner-transfer"] = {"transferred": list(transferred)}
        state["completed"].append("deferred-owner-transfer")
        _lane_records.save(path, record)
    if lane_treatments.of(rows, _lane_records.SETTLED_TREATMENTS) and "wi-review-archive" not in state["completed"]:
        plans_wi_review.archive_lane_review(record["initial_head"], [row["name"] for row in rows])
        state["completed"].append("wi-review-archive")
        _lane_records.save(path, record)
    record["treatments"] = record.get("treatments", {}) | {
        row["name"]: row["treatment"] for row in rows if row["treatment"] != "untouched"
    }
    state["phase"] = "finalized"
    if request.force and request.reason is not None:
        state["bypass_reason"] = request.reason
    _lane_records.save(path, record)


def integrate(request: Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    """`head`（検証とレビューを確かめたレーンの先端）を統合先へ取り込む。

    統合先へ入った変更のWIの採否が残っていれば、`head`によらず、それを先に終えて返す。
    統合先へ入れる前に止まった取り込みは、前の状態から続けず、最新の統合先の取り込みからやり直す。
    pyfltr: allow-comment
    """
    path = request.record
    with _lane_records.lane_locked(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["record_path"] != str(path):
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
        bypass_warnings: list[str] = []
        # 稼働中の担当は取り込みの時点の状態なので、入力だけを確かめる事前の検査では数えない。  # pyfltr: allow-comment
        if not request.check_only:
            _check_writers(request, callers, worktree, bypass_warnings)
        state: dict[str, typing.Any] | None = record.get("integration")
        _lane_integration_legacy.convert(state)
        names = _lane_records.allocation(record)["lane_wis"]
        current = _lane_records.git(worktree, "rev-parse", "HEAD")
        target_head = _lane_records.git(target, "rev-parse", "HEAD")
        if state is not None and _landed(state, worktree, target_head):
            state.update(phase="git-integrated", integrated_head=target_head)
        if state is not None and state["phase"] == "git-integrated" and not request.check_only:
            state["input"]["target"] = str(target)
            state["input"]["wis"], _ = _amended(state, dict(request.chosen), record, worktree)
            _finalize(request, record, state, target)
            return _output(request, record, state, bypass_warnings)
        if (saved := settled(record, head, request.chosen, names)) is not None and not request.check_only:
            if _legacy_owner_transfer_start(saved) is not None and _OBSERVATION_STAGE not in saved["completed"]:
                _finalize_observations(record, saved, target, saved["input"]["reviewed_head"])
                _lane_records.save(path, record)
            return _output(request, record, saved, bypass_warnings)
        if current != head:
            raise ValueError(
                Check.MISTAKE.explain(f"確かめている間に、レーンの先端が{head}から{current}へ変わった。同じ指定で再実行する")
            )
        carried: list[lane_treatments.Row] = []
        unverified = False
        if state is not None:
            if state["phase"] != "finalized":
                carried = [row for row in state["input"]["wis"] if row.get("chosen") and row["name"] in names]
                unverified = "merge_verification_required" in state and not (request.confirmed or request.force)
            record["previous_integration"] = _lane_records.integration_receipt(state)
        no_merge = _lane_records.is_ancestor(worktree, head, target_head)
        chosen = {row["name"]: row for row in carried} | dict(request.chosen)
        lane_treatments.resolve(chosen, worktree, head, target_head, no_merge=no_merge)
        facts, orphans = lane_treatments.read_facts(
            names,
            worktree,
            _finished_base(record, worktree, head) if no_merge else record["initial_head"],
            target_head,
            head,
            _lane_publication_heads(worktree, branch),
            no_merge=no_merge,
        )
        decision = lane_treatments.decide(names, chosen, facts, orphans)
        rows = decision.rows
        if request.check_only:
            # 標準出力は結果のJSONに使う。拒否する時も扱いを見て直せるよう、検査の前に出す。  # pyfltr: allow-comment
            for row in rows:
                print(f"{outcome.INFO_PREFIX}{lane_treatments.describe(row, facts[row['name']])}", file=sys.stderr)
        lane_treatments.require(decision.problems)
        lane_treatments.check_answers(rows, request.answers)
        if (
            request.run_verification == ""
            and not no_merge
            and not request.force
            and not _lane_records.is_ancestor(worktree, target_head, head)
            and not _lane_integration_steps.project_verification(target, target_head, head)
        ):
            raise ValueError(Check.MISTAKE.explain(_MISSING_VERIFICATION))
        if request.check_only:
            return _check_input(
                request,
                record,
                worktree,
                target_head,
                head,
                rows,
                facts,
                decision.unlabeled,
                no_merge=no_merge,
                bypass_warnings=bypass_warnings,
            )
        if state is not None and state["phase"] != "finalized":
            _accept_restart_from(worktree, state.get("new_head", state["old_head"]), head, rows)
        if not no_merge:
            _guard_range(request, record, rows, decision.unlabeled, worktree, head, target_head, bypass_warnings)
        state = {
            "input": {"reviewed_head": head, "target": str(target), "branch": branch, "no_merge": no_merge, "wis": rows},
            "phase": "prepared",
            "completed": [],
            "old_head": head,
            "target_head": target_head,
        }
        if request.force and request.reason is not None:
            state["bypass_reason"] = request.reason
        record["integration"] = state
        _lane_records.save(path, record)
        if not no_merge:
            # 直前に確かめた後に統合先が進んでいても、更新の直前にもう一度照合する。  # pyfltr: allow-comment
            merging = not _lane_records.is_ancestor(worktree, target_head, head)
            if merging:
                if request.without_merge:
                    return dict(state, target_advanced={"expected": head, "actual": target_head}, record_path=str(path))
                state.update(phase="merging", new_base=target_head)
                if not request.force:
                    state["merge_verification_required"] = head
                _lane_records.save(path, record)
                _merge_target(worktree, target_head)
            new_head = _lane_records.git(worktree, "rev-parse", "HEAD")
            state.update(phase="verified", new_head=new_head, verified_base=target_head, new_base=target_head)
            if (merging or unverified) and not request.force:
                state["merge_verification_required"] = new_head
            _lane_records.save(path, record)
            if merging and request.force and request.run_verification is None:
                bypass_warnings.append(f"統合先を取り込んだ先端（{new_head}）の検証を--forceにより省いた")
            state["publication_commit_format"] = verify_publication_candidate(worktree, new_head, branch)
            _lane_records.save(path, record)
        if (waiting := _verify(request, record, state, worktree)) is not None:
            return waiting
        if not request.force:
            _freeze_observations(record, state, worktree, head)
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
