from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import json
import pathlib
import re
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
from agent_toolkit._atk.help_workflow import REVIEWED_HEAD_RULE
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import lease as _wi_lease
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk import lane_integration_checks, lane_merge_groups, lane_merge_queue, publisher_gate
lazy from agent_toolkit._git.commit_format import verify_publication_candidate


def _update_target(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    args: argparse.Namespace,
    target: pathlib.Path,
    worktree: pathlib.Path,
    candidate: dict[str, typing.Any],
) -> dict[str, str] | None:
    """統合先を更新する短い区間。統合先が準備の前提から進んでいれば更新せず、前提と現在のHEADを返す。

    この統合の検証済みHEADまで進んでいれば、更新の直後に止まった統合の再実行として続ける。
    検証と人の判断は区間の外で終えておき、統合先単位の排他は統合先HEADの確認と更新の間だけ保持する。
    前進を検出した場合は工程を変えずに返し、既存の`--restart-review`による追加merge・検証へ戻す。  pyfltr: allow-comment
    """
    if not args.no_merge and (repo := git_remote.resolve_repo_identifier(str(target))) is not None:
        try:
            publisher_gate.require_publisher(repo)
        except RuntimeError as error:
            raise ValueError(str(error)) from error
    if not args.no_merge:
        _require_merge_groups(state["input"]["wis"])
    # --no-mergeも統合先を書かないが同じ排他を取る。他レーンのfast-forwardが一時的に作るロックファイルを
    # 中断状態と誤判定せず、その更新の終了を待ってから統合先の作業ツリーと中断状態を確かめるためである。
    with _lane_records.target_locked(record, args.target_branch):
        _lane_integration_input.assert_integration_tree(candidate, target, args.target_branch)
        if not args.no_merge:
            expected = state.get("new_base") or state.get("verified_base")
            current = _lane_records.git(target, "rev-parse", "HEAD")
            if current not in {expected, state["new_head"]}:
                return {"expected": expected or "", "actual": current}
        if not args.no_merge:
            if _lane_records.git(worktree, "rev-parse", "HEAD") != state["new_head"]:
                raise ValueError(Check.MISTAKE.explain("検証済みHEADが変わっている"))
            _lane_integration_input.assert_target_untracked_clear(target, state["new_head"])
            _lane_records.git(target, "merge", "--ff-only", state["new_head"])
        state.update(phase="git-integrated", integrated_head=_lane_records.git(target, "rev-parse", "HEAD"))
        _lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def _require_no_queue(target: pathlib.Path, reviewed: str) -> None:
    """列を使うリポジトリの変更は、列の検証を通さずに統合先へ入れない。  pyfltr: allow-comment"""
    if lane_merge_queue.settings(target, "HEAD") is not None and not _lane_records.is_ancestor(target, reviewed, "HEAD"):
        raise ActionableError(
            "このリポジトリの変更は、列（マージキュー）が統合先へ入れる",
            next_action="同じ所有登録とレビュー済みHEADを`atk lane handoff`へ渡し、レーンを終える。"
            "取り込むだけのマージ用AWIを割り当てたレーンは、`atk wi return-to-inbox <WI>`で戻せば、列が入れる",
        )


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

    合成候補から一部のレーンの成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して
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
                "外した成果を候補へ戻して再レビューするか、`--leave <WI>`を付けて同じ--restart-reviewを再実行する"
            )
        )


def _reviewed_in_target(worktree: pathlib.Path, target: pathlib.Path, reviewed: str) -> bool:
    """--no-mergeで、レビュー済みHEADがレーンの履歴にあり統合先にも統合済みかを返す。  pyfltr: allow-comment"""
    return all(_lane_records.is_ancestor(tree, reviewed, "HEAD") for tree in (worktree, target))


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
                "commitメッセージに該当するWI: <ファイル名>を付け、treeが同じなら現在HEADをそのまま--reviewed-headに渡す"
            )
        )
    if problems := lane_deferred.integrating_deferred_problems(observing, worktree, target_head, reviewed, published):
        raise ValueError(
            Check.MISTAKE.explain(
                "\n".join((lane_deferred.DEFERRED_PROBLEMS_REASON, *(f"- {line}" for line in problems)))
                + "\n次の操作: `atk wi record-observation <AWI>`で、承認HEADまでの未公開のcommitを"
                "実装commitとした再開記録を保存し、同じlane integrateを再実行する"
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
                "扱わないWIのcommitは承認HEADの統合範囲から外して再レビューする。いずれも同じlane integrateを再実行する"
            )
        )


_IDENTITY = ("reviewed_head", "target", "branch", "no_merge", "candidate_record")


def _starts_next(
    state: dict[str, typing.Any],
    identity: dict[str, typing.Any],
    requested: typing.Mapping[str, lane_treatments.Row],
    names: typing.Iterable[str],
) -> bool:
    """最終化済みの統合の結果を返さず、次の統合を始めるか。  pyfltr: allow-comment"""
    saved = {row["name"]: row for row in state["input"]["wis"]}
    return state["phase"] == "finalized" and (
        not _same_input(state, identity)
        or any(not lane_treatments.same_choice(row, saved.get(name)) for name, row in requested.items())
        or not saved.keys() >= set(names)
    )


def _same_input(state: dict[str, typing.Any], identity: dict[str, typing.Any]) -> bool:
    return all(state["input"].get(key) == identity.get(key) for key in _IDENTITY)


def _resume_saved_input(saved: dict[str, typing.Any], *, same_result: bool) -> str:
    """Git統合の後に前回と違う入力を受けた時の案内。  pyfltr: allow-comment"""
    options = [
        f"--reviewed-head {saved['reviewed_head']}",
        f"--target-worktree {saved['target']}",
        *(["--no-merge"] if saved["no_merge"] else []),
        *([f"--candidate-record {saved['candidate_record']}"] if "candidate_record" in saved else []),
    ]
    return (
        f"Git統合の後は、先に前回の入力で未完了の最終化を終える: {' '.join(options)}"
        "（--no-mergeと--candidate-recordはこの通りに付けるか外す）。"
        + (
            "前回の統合先の作業ツリーか合成候補が無くなっていれば、今回の入力に--force --reason <理由>を付ける"
            if same_result
            else "新しいHEADは、その後に同じlane integrateで統合する"
        )
    )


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
    "mergeの競合を解消した現在HEADを--reviewed-headへ渡し、--restart-reviewで再開する。"
    "解消が統合先の変更への追随だけなら再レビューしない。レーン自身の変更の意味を変えた時だけ、"
    "変えた箇所を再レビューしてから再開する"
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


_SKIPPED_REVIEWED_IN_TARGET = "レビュー済みHEADは統合先へ統合済みのため、検証を実行しなかった"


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
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    worktree: pathlib.Path,
    target: pathlib.Path,
    reviewed: str,
    rows: typing.Sequence[lane_treatments.Row],
    facts: typing.Mapping[str, lane_treatments.Facts],
    unlabeled: str | None,
    *,
    verification_missing: bool = False,
    force: bool = False,
    bypass_warnings: list[str] | None = None,
) -> dict[str, typing.Any]:
    """`--check-only`: 統合と同じ判定で入力だけを確かめ、所有登録・統合先・レーンのbranchを変えずに返す。  pyfltr: allow-comment

    稼働中の担当の検査と、統合先の作業ツリーの静止の確認は統合の時点の状態に依るため、本実行に任せる。
    """
    treatments = [lane_treatments.describe(row, facts[row["name"]]) for row in rows]
    warnings = bypass_warnings if bypass_warnings is not None else []
    current_head = _lane_records.git(worktree, "rev-parse", "HEAD")
    if current_head != reviewed and not (args.no_merge and _reviewed_in_target(worktree, target, reviewed)):
        if force:
            warnings.append(f"現在HEAD（{current_head}）がレビュー対象HEAD（{reviewed}）と一致しないが--forceにより続行した")
        else:
            raise ValueError(Check.MISTAKE.explain(f"現在HEADがレビュー対象HEADと一致しない。{REVIEWED_HEAD_RULE}"))
    target_head = _lane_records.git(target, "rev-parse", "HEAD")
    contained = True
    project: list[list[str]] = []
    publication = {"status": "not_applicable", "reason": "マージなし"}
    if not args.no_merge:
        _require_merge_groups(rows)
        try:
            _check_range(record, rows, unlabeled, worktree, reviewed, target_head)
        except ValueError as error:
            if force:
                warnings.append(f"{error}（--forceにより続行した）")
            else:
                raise
        contained = _lane_records.is_ancestor(worktree, target_head, reviewed)
        publication = verify_publication_candidate(worktree, reviewed, args.target_branch)
        if contained:
            project = [argv for argv, _ in _lane_integration_steps.project_verification(worktree, target_head, reviewed)]
    result: dict[str, typing.Any] = {
        "check_only": True,
        "passed": True,
        "record_path": record["record_path"],
        "reviewed_head": reviewed,
        "target_head": target_head,
        "target_contained": contained,
        "treatments": treatments,
        "project_verification": project,
        "project_verification_checks": lane_integration_checks.describe(
            worktree, target_head, reviewed, project, skip=getattr(args, "omit_check_names", False)
        ),
        "publication_commit_format": publication,
        "next_action": (
            "入力検査に合格した。この合格はproject_verificationの検査の合格を含まない。"
            "project_verificationの各argvを`--reviewed-head`に渡したHEADの作業ツリーで実行し、成功を統合準備の報告へ含める"
            if contained
            else "入力検査に合格したが、`--reviewed-head`に渡したHEADが統合先の現在HEADを含まない。"
            "統合先をmergeした候補で再検査する"
        ),
    }
    if verification_missing:
        result["run_verification_rejection"] = _MISSING_VERIFICATION
        result["next_action"] += f"。本実行に--run-verificationだけを付けると拒否される（{_MISSING_VERIFICATION}）"
    if warnings:
        result["bypass_warnings"] = warnings
        result["bypass_reason"] = (getattr(args, "reason", None) or "").strip() or None
    return result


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


def integrate(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, typing.Any]:
    check_only = getattr(args, "check_only", False)
    if args.reviewed_head is None and not check_only:
        raise ValueError(Check.MISTAKE.explain("統合には実行レビューを通したHEADを--reviewed-headで指定する"))
    requested = lane_treatments.requested(args)
    for path in (args.record, args.target_worktree):
        if path is not None and not path.is_absolute():
            raise ValueError(Check.MISTAKE.explain("record・target-worktreeは絶対パスで指定する"))
    path = args.record.resolve()
    if path.parent.parent != _lane_records.lanes_root().resolve() or not _lane_records.LANE.fullmatch(path.stem):
        raise ValueError(Check.MISTAKE.explain("recordはatk lane createが返した登録（record_path）を指定する"))
    candidate_record = getattr(args, "candidate_record", None)
    candidate_path = path
    if candidate_record is not None:
        candidate_path = candidate_record.resolve()
        if (
            not candidate_record.is_absolute()
            or candidate_path.parent.parent != path.parent.parent
            or candidate_path.suffix != ".json"
            or not _lane_records.LANE.fullmatch(candidate_path.stem)
            or args.no_merge
        ):
            raise ValueError(
                Check.MISTAKE.explain("candidate-recordはatk lane createが返した登録を絶対パスで指定し、Git統合に使う")
            )
    # レーンと候補を相互参照する場合にも循環待ちを生まない順で排他を取る。  pyfltr: allow-comment
    with contextlib.ExitStack() as locks:
        for source in sorted({path, candidate_path}):
            locks.enter_context(_lane_records.lane_locked(source))
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["record_path"] != str(path):
            raise ValueError(Check.DATA.explain("統合するレーンの登録の所在が記録と異なる"))
        _lane_records.drop_selection_file(record)
        _lane_records.require_integrable_leases(record, callers)
        _lane_records.require_worktree(record)
        if "lane_started_at" in record:
            _lane_integration_input.check_lane_started_before_now(
                _lane_integration_input.lane_started_at(record["lane_started_at"])
            )
        args.target_branch = args.target_branch or record["base_branch"]
        if args.target_branch != record["base_branch"]:
            raise ValueError(Check.DATA.explain("統合先branchが所有登録と異なる"))
        target = (
            args.target_worktree.resolve()
            if args.target_worktree is not None
            else _lane_integration_input.default_target_worktree(pathlib.Path(record["repo"]), args.target_branch)
        )
        worktree = _lane_integration_input.assert_integration_tree(record, target, args.target_branch, target_state=False)
        change_tree = worktree
        candidate = record
        if candidate_path != path:
            candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
            if (
                candidate["record_path"] != str(candidate_path)
                or candidate["common_dir"] != record["common_dir"]
                or candidate["base_branch"] != record["base_branch"]
            ):
                raise ValueError(Check.DATA.explain("合成候補の登録の所在・リポジトリ・統合先branchが一致しない"))
            _lane_records.require_integrable_leases(candidate, callers)
            worktree = _lane_integration_input.assert_integration_tree(
                candidate, target, args.target_branch, target_state=False
            )
            lane_head = _lane_records.git(change_tree, "rev-parse", "HEAD")
            if not _lane_records.is_ancestor(worktree, lane_head, "HEAD"):
                raise ValueError(
                    Check.MISTAKE.explain(
                        f"合成候補がレーンの現在HEAD（{lane_head}）を含まない。"
                        "候補へレーンの現在HEADをmergeしてレビューし直すか、外したレーンは合成候補を使わずに統合する"
                    )
                )
        run_verification = args.run_verification is not None
        command = shlex.split(args.run_verification or "")
        force = bool(getattr(args, "force", False))
        force_reason = (getattr(args, "reason", None) or "").strip() or None
        bypass_warnings: list[str] = []
        excluded: frozenset[str] = frozenset([*callers, *(args.writer_session or []), *_lane_activity.caller_chain()])
        # 稼働中の担当は統合の時点の状態なので、入力だけを確かめる事前の検査では数えない。  pyfltr: allow-comment
        writers = () if check_only else _lane_activity.unowned_writers(tuple(dict.fromkeys((change_tree, worktree))), excluded)
        if writers:
            message = f"現在の書込所有に含まれない担当が稼働中: {len(writers)}件。" + "; ".join(
                writer.describe() for writer in writers
            )
            if force:
                bypass_warnings.append(f"{message}（--forceにより続行した）")
            else:
                raise ValueError(
                    Check.MISTAKE.explain(
                        message + "。各担当の担当範囲と統合への合意を確かめ、合意した担当は--writer-sessionへ反復指定し、"
                        "合意しない担当は終了を待ってから同じlane integrateを再実行する。"
                        "読み取りだけの補助の担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい"
                    )
                )
        # レビュー前の検査では保存を求めない。先に保存すると、レビューの記録のたびに取り直しが要る。  # pyfltr: allow-comment
        after_review = args.reviewed_head is not None
        if args.reviewed_head is None:
            args.reviewed_head = _lane_records.git(worktree, "rev-parse", "HEAD")
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.reviewed_head):
            raise ValueError(Check.MISTAKE.explain("reviewed-headは7文字以上の一意なcommit OIDで指定する"))
        reviewed = _lane_records.git(worktree, "rev-parse", "--verify", f"{args.reviewed_head}^{{commit}}")

        identity: dict[str, typing.Any] = {
            "reviewed_head": reviewed,
            "target": str(target),
            "branch": args.target_branch,
            "no_merge": args.no_merge,
        }
        if candidate_path != path:
            identity["candidate_record"] = str(candidate_path)
        state: dict[str, typing.Any] | None = record.get("integration")
        _lane_integration_legacy.convert(state)
        names = _lane_records.allocation(record)["lane_wis"]
        carried: list[lane_treatments.Row] = []
        if state is not None and state["phase"] not in {"git-integrated", "finalized"}:
            carried = state["input"]["wis"]
        restarted: dict[str, typing.Any] | None = None
        if state is not None and _starts_next(state, identity, requested, names):
            record["previous_integration"] = _lane_records.integration_receipt(state)
            state = None
        elif state is not None and args.restart_review and not check_only:
            if state["phase"] in {"git-integrated", "finalized"}:
                resume = _lane_integration_steps.RESUME_WITHOUT_RESTART_REVIEW
                raise ValueError(Check.MISTAKE.explain(f"Git統合後は未完了の最終化を再開する。{resume}"))
            current_head = _lane_records.git(worktree, "rev-parse", "HEAD")
            if current_head != reviewed and not (args.no_merge and _reviewed_in_target(worktree, target, reviewed)):
                if force:
                    bypass_warnings.append(
                        f"再レビューしたHEAD（{reviewed}）が現在HEAD（{current_head}）と一致しないが--forceにより続行した"
                    )
                else:
                    raise ValueError(Check.MISTAKE.explain(f"再レビューしたHEADが現在HEADと一致しない。{REVIEWED_HEAD_RULE}"))
            restarted, state = state, None
        elif state is not None and not _same_input(state, identity):
            if state["phase"] == "git-integrated":
                saved = state["input"]
                same_result = all(saved[key] == identity[key] for key in ("reviewed_head", "no_merge"))
                if not (same_result and force):
                    raise ValueError(Check.MISTAKE.explain(_resume_saved_input(saved, same_result=same_result)))
                # 統合先の作業ツリーや合成候補が無くなった時も、同じ成果なら最終化を続ける。  pyfltr: allow-comment
                bypass_warnings.append("統合先の場所か合成候補が前回と異なるが--forceにより最終化を続行した")
                state["input"] = {**identity, "wis": saved["wis"]}
            elif force:
                bypass_warnings.append("統合途中の入力が異なるため--forceにより統合準備からやり直した")
                restarted, state = state, None
            elif check_only:
                state = None
            else:
                raise ValueError(
                    Check.MISTAKE.explain(
                        "統合途中の入力が異なる。現在HEADを--reviewed-headへ渡し、--restart-reviewで統合準備からやり直す"
                    )
                )
        elif state is not None and args.restart_review:
            state = None
        # 統合先への取り込みを始めた後の再開だけは、列を使う設定になっていても最後まで進める。  # pyfltr: allow-comment
        if not check_only and not args.no_merge and (state is None or state["phase"] == "prepared"):
            _require_no_queue(target, reviewed)
        target_head = _lane_records.git(target, "rev-parse", "HEAD") if state is None else _start_of(state)
        unlabeled: str | None = None
        problems: list[str] = []
        if state is not None and state["phase"] in {"git-integrated", "finalized"}:
            rows, facts = _amended(state, requested, record, worktree)
        else:
            chosen = {row["name"]: row for row in carried if row.get("chosen") and row["name"] in names} | requested
            lane_treatments.resolve(chosen, worktree, reviewed, target_head, no_merge=args.no_merge)
            facts, orphans = lane_treatments.read_facts(
                names,
                worktree,
                record["initial_head"],
                target_head,
                reviewed,
                lane_publication.published_heads(worktree, record["base_branch"]),
                no_merge=args.no_merge,
            )
            decision = lane_treatments.decide(names, chosen, facts, orphans)
            rows, unlabeled, problems = decision.rows, decision.unlabeled, decision.problems
        if check_only:
            # 標準出力は結果のJSONに使う。拒否する時も扱いを見て直せるよう、検査の前に出す。  # pyfltr: allow-comment
            for row in rows:
                print(f"{outcome.INFO_PREFIX}{lane_treatments.describe(row, facts[row['name']])}", file=sys.stderr)
        lane_treatments.require(problems)
        if after_review and (unsaved := _lane_integration_input.unsaved_plans(record)):
            outcome.report_warning(
                f"レーンの計画が保存されずに残っている: {'、'.join(map(str, unsaved))}",
                next_action="統合は続くため、`atk wi-processing-lists commit <計画の絶対パス>`で計画を保存してください",
            )
        verification_missing = (
            not command
            and not args.no_merge
            and candidate_path == path
            and (state is None or state["phase"] in {"prepared", "merging"})
            and not _lane_records.is_ancestor(target, "HEAD", reviewed)
            and not _lane_integration_steps.project_verification(target, target_head, reviewed)
        )
        if verification_missing and run_verification and not force:
            raise ValueError(Check.MISTAKE.explain(_MISSING_VERIFICATION))
        if check_only:
            return _check_input(
                args,
                record,
                worktree,
                target,
                reviewed,
                rows,
                facts,
                unlabeled,
                verification_missing=verification_missing,
                force=force,
                bypass_warnings=bypass_warnings,
            )
        if restarted is not None:
            try:
                _accept_restart_from(worktree, restarted.get("new_head", restarted["old_head"]), reviewed, rows)
            except ValueError as error:
                if force:
                    bypass_warnings.append(f"{error}（--forceにより続行した）")
                else:
                    raise
            record["previous_integration"] = _lane_records.integration_receipt(restarted)
        if state is not None and state["phase"] != "finalized":
            state["input"]["wis"] = rows
        if state is None:
            integrated_elsewhere = False
            current_head = _lane_records.git(worktree, "rev-parse", "HEAD")
            effective_old_head = reviewed
            if current_head != reviewed:
                integrated_elsewhere = args.no_merge and _reviewed_in_target(worktree, target, reviewed)
                if not integrated_elsewhere:
                    if force:
                        bypass_warnings.append(
                            f"現在HEAD（{current_head}）がレビュー対象HEAD（{reviewed}）と一致しないが--forceにより現在HEADで続行した"
                        )
                        effective_old_head = current_head
                    else:
                        raise ValueError(
                            Check.MISTAKE.explain(
                                "現在HEADがレビュー対象HEADと一致しない"
                                + (
                                    "。--no-mergeでは、現在HEADと異なるレビュー済みHEADは、レーンの履歴にあり統合先にも統合済みの場合"
                                    "（他レーンが統合した成果の最終化）だけ受け付ける。実際にレビューしたHEADを--reviewed-headへ渡し、"
                                    "統合先へ未統合ならその成果を統合してから再実行する"
                                    if args.no_merge
                                    else ""
                                )
                            )
                        )
            if not args.no_merge:
                try:
                    _check_range(record, rows, unlabeled, worktree, effective_old_head, target_head)
                except ValueError as error:
                    if force:
                        bypass_warnings.append(f"{error}（--forceにより続行した）")
                    else:
                        raise
            state = {
                "input": {**identity, "wis": rows},
                "phase": "prepared",
                "completed": [],
                "old_head": effective_old_head,
                "target_head": target_head,
            }
            if integrated_elsewhere:
                state["reviewed_in_target"] = True
            if force and force_reason is not None:
                state["bypass_reason"] = force_reason
            record["integration"] = state
            _lane_records.save(path, record)
        if (
            state["phase"] == "finalized"
            and not state.get("reviewed_in_target")
            and _lane_records.git(worktree, "rev-parse", "HEAD") != (state.get("new_head") or state["old_head"])
        ):
            raise ValueError(
                Check.MISTAKE.explain("前回最終化後に現在HEADが変わっている。今回のレビュー対象HEADを--reviewed-headに渡す")
            )
        if state["phase"] in {"prepared", "merging"} and not args.no_merge:
            base = _lane_records.git(target, "rev-parse", "HEAD")
            current = _lane_records.git(worktree, "rev-parse", "HEAD")
            if candidate_path != path and current != reviewed:
                if force:
                    bypass_warnings.append(
                        f"合成候補の現在HEAD（{current}）がレビュー対象HEAD（{reviewed}）と一致しないが--forceにより続行した"
                    )
                else:
                    raise ValueError(Check.MISTAKE.explain("合成候補の現在HEADがレビュー対象HEADと一致しない"))
            if state["phase"] == "merging" and current != state["old_head"]:
                raise ValueError(Check.MISTAKE.explain(_RESUME_AFTER_CONFLICT))
            merged_target = False
            if not _lane_records.is_ancestor(worktree, base, current):
                if candidate_path != path:
                    raise ValueError(
                        Check.DATA.explain("合成候補が現在の統合先を含まない。候補を準備・レビューして同じ統合を再開する")
                    )
                if getattr(args, "without_merge", False):
                    advanced = {"expected": state["target_head"], "actual": base}
                    following = "統合先を取り込んで検証し、現在HEADを--reviewed-headへ渡して--restart-reviewで再実行する"
                    return dict(state, record_path=str(path), target_advanced=advanced, next_action=following)
                state.update(phase="merging", new_base=base)
                _lane_records.save(path, record)
                _merge_target(worktree, base)
                current = _lane_records.git(worktree, "rev-parse", "HEAD")
                merged_target = True
            state.update(phase="verified", new_head=current, verified_base=base, new_base=base)
            if merged_target and not run_verification and not force:
                state["merge_verification_required"] = current
            else:
                state.pop("merge_verification_required", None)
            _lane_records.save(path, record)
            if merged_target and not run_verification and force:
                bypass_warnings.append(f"統合先をレーンへmergeした新HEAD（{current}）の自動検証を--forceによりスキップした")
        if state["phase"] == "verified" or (state["phase"] == "prepared" and args.no_merge):
            if not args.no_merge:
                state["publication_commit_format"] = verify_publication_candidate(
                    worktree, state["new_head"], args.target_branch
                )
                _lane_records.save(path, record)
            pending_merge_head = state.get("merge_verification_required")
            if pending_merge_head and not run_verification and not force:
                return dict(
                    state,
                    record_path=str(path),
                    merge_verification_required=pending_merge_head,
                    next_action=(
                        f"統合先をレーンへmergeした新HEAD（{pending_merge_head}）が未検証のため統合先を更新していない。"
                        "必要な検証をレーンの作業ツリーで実行してから、新HEADを--reviewed-headへ渡して"
                        "--restart-reviewで再実行するか、コマンド内で自動検証する場合は--run-verificationを付けて再実行する"
                        "（検証不要と確認済みなら--forceで続行する。--run-verificationを併用すると必須検査は実行する）"
                    ),
                )
            if pending_merge_head and not run_verification and force:
                bypass_warnings.append(
                    f"統合先をレーンへmergeした新HEAD（{pending_merge_head}）の自動検証を--forceによりスキップした"
                )
                state.pop("merge_verification_required", None)
                _lane_records.save(path, record)
            if run_verification:
                required = (
                    []
                    if args.no_merge
                    else _lane_integration_steps.project_verification(worktree, state["new_base"], state["new_head"])
                )
                if not args.no_merge and (
                    scope := _lane_integration_steps.empty_range(worktree, state["new_base"], state["new_head"])
                ):
                    state[_lane_integration_steps.EMPTY_RANGE_KEY] = scope
                skipped = []
                if state.get("reviewed_in_target"):
                    # 統合済みの成果は統合した側で検証済みで、現在HEADは次の作業を含むため再検証しない。  pyfltr: allow-comment
                    skipped.append(_SKIPPED_REVIEWED_IN_TARGET)
                elif command:
                    _lane_integration_steps.verify(record, state, [(command, True)], worktree, prefix="verification")
                elif not required and pending_merge_head and not force:
                    raise ValueError(Check.MISTAKE.explain(_MISSING_VERIFICATION))
                elif not required:
                    skipped.append("--run-verificationを指定したが、コマンドもプロジェクトの検証の設定もなかった")
                if required:
                    _lane_integration_steps.verify(record, state, required, worktree, prefix="verification-project")
                if skipped:
                    _record_verification_skipped(state, "。".join(skipped))
                    _lane_records.save(path, record)
                if pending_merge_head:
                    state.pop("merge_verification_required", None)
                    _lane_records.save(path, record)
            elif "verification-skipped" not in state["completed"]:
                if state.get("reviewed_in_target"):
                    reason = _SKIPPED_REVIEWED_IN_TARGET
                else:
                    reason = "--run-verificationが無いため、検証を実行しなかった（既定では担当が統合前に検証する）"
                    if force:
                        reason += "。--forceを指定していた"
                _record_verification_skipped(state, reason)
                _lane_records.save(path, record)
            if "deferred_observations" not in state and not force:
                _freeze_observations(record, state, worktree, reviewed)
            advanced = _update_target(record, state, args, target, worktree, candidate)
            if advanced is not None:
                return dict(
                    state,
                    record_path=str(path),
                    target_advanced=advanced,
                    next_action=(
                        "統合先が準備の時点から進んだため統合先を更新していない。"
                        "同じ入力に--restart-reviewを付け、現在HEADを--reviewed-headへ渡して最新の統合先へ追随する"
                    ),
                )
        if state["phase"] == "git-integrated":
            if not _lane_records.is_ancestor(target, state["integrated_head"], "HEAD"):
                raise ValueError(
                    Check.DATA.explain(f"統合先が統合したHEAD（{state['integrated_head']}）を含まない。統合先の履歴を確かめる")
                )
            if missing := sorted(set(lane_treatments.of(rows, _lane_records.FINALIZED_TREATMENTS)) - set(names)):
                raise ValueError(Check.OWNER.explain(f"今回最終化するWIがレーンの割当に無い: {missing}"))
            started = record.get("lane_started_at") or state["input"].get("lane_started_at")
            if started is not None and "finalization_values" not in state:
                state["finalization_values"] = _lane_integration_input.finalization_values(
                    state, _lane_integration_input.lane_started_at(started)
                )
                record["lane_started_at"] = started
                _lane_records.save(path, record)
            note = (
                f"統合先を変えずに完了した（レーンの先端 {reviewed[:7]}）"
                if args.no_merge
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
            if not force and _OBSERVATION_STAGE not in state["completed"]:
                _finalize_observations(record, state, target, reviewed)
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
            if force and force_reason is not None:
                state["bypass_reason"] = force_reason
            _lane_records.save(path, record)
        if (
            not force
            and state["phase"] == "finalized"
            and _legacy_owner_transfer_start(state) is not None
            and _OBSERVATION_STAGE not in state["completed"]
        ):
            _finalize_observations(record, state, target, reviewed)
            _lane_records.save(path, record)
        output = dict(state, record_path=str(path))
        if bypass_warnings:
            output["bypass_warnings"] = bypass_warnings
            output["bypass_reason"] = force_reason
        return output
