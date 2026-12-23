from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import json
import pathlib
import re
import typing
import uuid

import yaml

from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_deferred, lane_publication, plans_wi_review, selection_validation
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_integration_steps as _lane_integration_steps
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.help_workflow import REVIEWED_HEAD_RULE
from agent_toolkit._atk.wi import lease as _wi_lease
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk import lane_integration_checks, lane_merge_groups, publisher_gate
lazy from agent_toolkit._git.commit_format import verify_publication_candidate


def _update_target(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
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
        _require_merge_groups(manifest)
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


def _require_merge_groups(manifest: dict[str, typing.Any]) -> None:
    """同じmerge_branchの組を、延期adoptを含めて今回最終化するWIで数える。  pyfltr: allow-comment"""
    finalized = _lane_integration_input.finalization_wis(manifest)
    lane_merge_groups.require_complete(
        _plan_locations.private_notes_root(), {wi: _lane_integration_steps.local_wi_text(wi) for wi in finalized}
    )


def _wi_trailers(tree: pathlib.Path, include: str, exclude: str) -> set[str]:
    listed = _lane_records.git(tree, "log", "--format=%(trailers:key=WI,valueonly)", include, f"^{exclude}")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def _accept_restart_from(tree: pathlib.Path, previous: str, reviewed: str, manifest: dict[str, typing.Any]) -> None:
    """前回検証したHEADを祖先に持たない再レビューも受け付け、最終化するWIの成果を外した場合だけ止める。  pyfltr: allow-comment

    合成候補から一部のレーンの成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して
    検証からやり直す。止めるのは、外したcommitの`WI:`が今回最終化するWIを指し、再レビューしたHEADの側に
    同じWIのcommitがない場合で、統合先に成果のないWIを採用する誤りを防ぐ。
    """
    if _lane_records.is_ancestor(tree, previous, reviewed):
        return
    lost = sorted(
        (_wi_trailers(tree, previous, reviewed) & _lane_integration_input.finalization_wis(manifest))
        - _wi_trailers(tree, reviewed, previous)
    )
    if lost:
        raise ValueError(
            Check.MISTAKE.explain(
                f"再レビューしたHEADが、今回最終化するWIの成果を前回検証したHEAD（{previous}）から外している: {lost}。"
                "外した成果を候補へ戻して再レビューするか、そのWIを今回の最終化から外して"
                "（manifestの該当行のcommandsを空にし、processed_wisからも除く）同じ--restart-reviewを再実行する"
            )
        )


def _reviewed_in_target(worktree: pathlib.Path, target: pathlib.Path, reviewed: str) -> bool:
    """--no-mergeで、レビュー済みHEADがレーンの履歴にあり統合先にも統合済みかを返す。  pyfltr: allow-comment"""
    return all(_lane_records.is_ancestor(tree, reviewed, "HEAD") for tree in (worktree, target))


def _selection_mark_skipped(current: dict[str, typing.Any], manifest: dict[str, typing.Any], no_merge: bool) -> str | None:
    """最終化で選定原本への記録を省く理由を返す。記録するなら`None`。  pyfltr: allow-comment"""
    if current["source"] is None:
        return "選定原本が無い"
    if current.get("unlisted") and not manifest["plans"] and not manifest["wis"] and not no_merge:
        return "選定に当レーンの割当がない"
    return None


def _check_selection_before_merge(
    record: dict[str, typing.Any], manifest: dict[str, typing.Any], target: pathlib.Path, *, no_merge: bool
) -> None:
    """最終化の選定原本への記録と同じ構造の検査を、Git統合の前にかける。  pyfltr: allow-comment"""
    if _selection_mark_skipped(_lane_records.allocation(record), manifest, no_merge) is not None:
        return
    selection_file = pathlib.Path(record["selection_file"])
    selection = yaml.safe_load(selection_file.read_text(encoding="utf-8"))
    selection_validation.drop_deprecated_fields(selection)
    errors, model_errors = selection_validation.saved_structure_errors(selection, require_bound=False)
    if errors or model_errors:
        raise ValueError(
            Check.MISTAKE.explain(
                f"選定原本の構造が最終化の記録の検査を通らないため、Git統合を始めない: {selection_file}: "
                + "; ".join([*model_errors, *errors])
                + f"。選定原本を直し、`atk run-script pick-wi-check -- {selection_file} --work-dir {target}`が"
                "終了0になってから同じlane integrateを再実行する"
            )
        )


def _missing_trailers(
    record: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
    worktree: pathlib.Path,
    reviewed: str,
    target_head: str,
    adoptions: set[str],
) -> None:
    """採用するWIと延期WIの`WI:` trailerが統合範囲にあるかを確かめる。

    統合範囲にtrailerを持つ`commands: []`の行のWIは、報告の受理と同じ延期WIの条件でも照合する。
    処置済みWIに無く、最新の再開記録が反映後の観測だけを残すものでもないWIは、部分統合の後も処理を続けるWIとして延期とは別の理由で拒否する。
    割当に依らず、範囲の未公開のcommitのtrailerが示すinbox・holdのWIは、公開前の照合と同じ判定で処置済みとならず、
    この統合でも処置しないなら拒否する。  pyfltr: allow-comment
    """
    assigned = set(_lane_records.allocation(record)["lane_wis"])
    published = lane_publication.published_heads(worktree, record["base_branch"])
    required = adoptions | lane_deferred.integrating_deferred_wis(
        manifest, assigned, worktree, target_head, reviewed, published
    )
    present = _wi_trailers(worktree, reviewed, target_head)
    if missing := sorted(required - present):
        raise ValueError(
            Check.MISTAKE.explain(
                f"統合前の承認HEADにWI: trailerが無い: {', '.join(missing)}。"
                "commitメッセージに該当するWI: <ファイル名>を付け、treeが同じなら現在HEADをそのまま--reviewed-headに渡す"
            )
        )
    processed = set(_lane_integration_input.processed_wis(manifest))
    continuing, problems = lane_deferred.integrating_deferred_problems(
        manifest, assigned, processed, worktree, target_head, reviewed, published
    )
    if continuing:
        raise ValueError(
            Check.MISTAKE.explain(
                f"{lane_deferred.CONTINUING_PROBLEMS_REASON}: {'、'.join(continuing)}"
                f"\n次の操作: {lane_deferred.CONTINUING_PROBLEMS_NEXT_ACTION}。"
            )
        )
    if problems:
        raise ValueError(
            Check.MISTAKE.explain(
                "\n".join((lane_deferred.DEFERRED_PROBLEMS_REASON, *(f"- {line}" for line in problems)))
                + f"\n次の操作: {lane_deferred.DEFERRED_PROBLEMS_NEXT_ACTION}。"
                "統合の前は、実装commitに承認HEADまでの未公開のcommitを書いて保存し、同じlane integrateを再実行する"
            )
        )
    planned = {row["name"]: _lane_integration_steps.planned_disposition(row) for row in manifest["wis"]}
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
                "レーンの割当（`atk lane create --wi`）へ加えて、manifestの行で処置する"
                "（公開後の確認だけが残るなら、`atk wi check-after-release <AWI>`で分けてから採用する）。"
                "扱わないWIのcommitは承認HEADの統合範囲から外して再レビューする。いずれも同じlane integrateを再実行する"
            )
        )


def _record_partial_results(record: dict[str, typing.Any], state: dict[str, typing.Any], target: pathlib.Path) -> None:
    """処理を続けるWIと、未公開のcommitを残して戻すWIの本文へ、統合した承認HEADを途中成果の統合記録として追記する。

    差し戻しの後は別の担当が着手できるため、WIの状態を変える操作より先に行う。  pyfltr: allow-comment
    """
    rows = state["input"]["manifest"]["wis"]
    if not any(row.get("partial_continue") is True or _lane_integration_steps.returns_wi(row) for row in rows):
        return
    head = state["old_head"]
    published = lane_publication.published_heads(target, record["base_branch"])
    base = published[0] if published else record["initial_head"]
    traced = {wi.name for wi in lane_publication.trailer_wis(target, base, head, published)}
    for row in rows:
        name = row["name"]
        if row.get("partial_continue") is not True and not (_lane_integration_steps.returns_wi(row) and name in traced):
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
            _lane_integration_steps.atk_script("wi", "edit", name, "--append", "--body-file", str(draft)),
            target,
            timeout=record["procedure_timeout"],
        )


_SKIPPED_REVIEWED_IN_TARGET = "レビュー済みHEADは統合先へ統合済みのため、manifestのverificationを実行しなかった"


def _record_verification_skipped(state: dict[str, typing.Any], reason: str) -> None:
    """コマンドが検証を実行せずに進めたことと理由を、結果の`verification-skipped`へ1件残す。  pyfltr: allow-comment"""
    if "verification-skipped" not in state["completed"]:
        state["completed"].append("verification-skipped")
        state.setdefault("results", {})["verification-skipped"] = {"skipped": reason}


def _restarts_finalized(
    record: dict[str, typing.Any], state: dict[str, typing.Any] | None, digest: str, *, amend: bool
) -> typing.Literal["reopened", "replaced"] | None:
    """最終化済みの統合を外し、今回を新しい統合として始めるかを返す。

    入力検査（merge後の検証argvの要否）と統合状態の作り直しの両方がこの判定を使い、
    `--check-only`と本実行が同じ条件で新しい統合を判定する。
    `reopened`は選定原本が処置済みのWIを未処置へ戻した再オープンで、前回の統合を`previous_integration`へ残す。
    `replaced`は入力が前回と異なる次の統合である。

    pyfltr: allow-comment
    """
    if state is None or state["phase"] != "finalized":
        return None
    allocated = _lane_records.allocation(record)
    # 統合で処置したWIを選定原本が未処置へ戻していれば、同じ入力でも再オープン後の統合とする。  pyfltr: allow-comment
    if not allocated["integrated"] and (
        state["input_digest"] != digest or set(record.get("processed_wis", [])) - set(allocated["processed_wis"])
    ):
        return "reopened"
    if state["input_digest"] != digest and not amend:
        return "replaced"
    return None


def _check_input(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    worktree: pathlib.Path,
    target: pathlib.Path,
    reviewed: str,
    manifest: dict[str, typing.Any],
    path: pathlib.Path,
    adoptions: set[str],
    *,
    verification_missing: bool = False,
    force: bool = False,
    bypass_warnings: list[str] | None = None,
) -> dict[str, typing.Any]:
    """`--check-only`: 統合と同じ判定で入力だけを確かめ、所有登録・統合先・レーンのbranchを変えずに返す。  pyfltr: allow-comment

    稼働中の担当の検査と、統合先の作業ツリーの静止の確認は統合の時点の状態に依るため、本実行に任せる。
    """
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
        _require_merge_groups(manifest)
        try:
            _missing_trailers(record, manifest, worktree, reviewed, target_head, adoptions)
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
        "record_path": str(path),
        "reviewed_head": reviewed,
        "target_head": target_head,
        "target_contained": contained,
        "wis": sorted(row["name"] for row in manifest["wis"]),
        "adoptions": sorted(adoptions),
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
        result["run_verification_rejection"] = _lane_integration_input.MISSING_MERGE_VERIFICATION
        result["next_action"] += (
            "。このままの入力で本実行に--run-verificationを付けると拒否される"
            f"（{_lane_integration_input.MISSING_MERGE_VERIFICATION}）。"
            "付ける場合は先にmanifestを直し、--check-onlyにも--run-verificationを付けて確かめる"
        )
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
    manifest: dict[str, typing.Any],
    *,
    legacy_started: datetime.datetime | None = None,
) -> None:
    candidates = lane_deferred.observed_deferred_wis(
        manifest, set(_lane_records.allocation(record)["lane_wis"]), tree, approved
    )
    processed = _lane_integration_input.processed_wis(manifest)
    no_merge = state["input"]["no_merge"]
    commits = {
        name: commit
        for name, (wi_state, commit) in candidates.items()
        if wi_state == WI_STATE_PROCESSING
        and name not in processed
        and (no_merge or not _lane_records.is_ancestor(tree, commit, state["target_head"]))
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
    manifest: dict[str, typing.Any],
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
        _freeze_observations(record, state, target, reviewed, manifest, legacy_started=started)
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
    if args.manifest is None and args.amend_finalization:
        raise ValueError(Check.MISTAKE.explain("--amend-finalizationには直した入力を--manifestで指定する"))
    for path in (args.record, args.manifest, args.target_worktree):
        if path is not None and not path.is_absolute():
            raise ValueError(Check.MISTAKE.explain("record・manifest・target-worktreeは絶対パスで指定する"))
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
        _lane_records.require_integrable_leases(record, callers)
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
        run_verification = bool(getattr(args, "run_verification", False))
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
        if args.reviewed_head is None:
            args.reviewed_head = _lane_records.git(worktree, "rev-parse", "HEAD")
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.reviewed_head):
            raise ValueError(Check.MISTAKE.explain("reviewed-headは7文字以上の一意なcommit OIDで指定する"))
        reviewed = _lane_records.git(worktree, "rev-parse", "--verify", f"{args.reviewed_head}^{{commit}}")

        def identify(candidate_manifest: dict[str, typing.Any]) -> tuple[dict[str, typing.Any], str]:
            identity = {
                "reviewed_head": reviewed,
                "target": str(target),
                "branch": args.target_branch,
                "manifest": candidate_manifest,
                "no_merge": args.no_merge,
            }
            if candidate_path != path:
                identity["candidate_record"] = str(candidate_path)
            return identity, _lane_integration_input.integration_input_digest(identity)

        def merges_target(candidate_manifest: dict[str, typing.Any]) -> bool:
            """mergeが要る新しい統合（最終化済みの次の統合を含む）かを統合状態の保存前に判定する。  pyfltr: allow-comment"""
            if args.no_merge or candidate_path != path:
                return False
            saved = record.get("integration")
            restarted = _restarts_finalized(record, saved, identify(candidate_manifest)[1], amend=args.amend_finalization)
            phase = None if restarted is not None else (saved or {}).get("phase")
            if phase in {"git-integrated", "finalized", "verified"} and not args.restart_review:
                return False
            return not _lane_records.is_ancestor(target, "HEAD", reviewed)

        manifest = _lane_integration_input.integration_input(
            args, record, reviewed=reviewed, target=target, requires_verification=merges_target if run_verification else None
        )
        identity, digest = identify(manifest)
        identity["manifest"] = _lane_integration_input.manifest_snapshot(manifest)
        state: dict[str, typing.Any] | None = record.get("integration")
        if state is not None:
            saved_input = state["input"]
            saved_input["manifest"] = _lane_integration_input.manifest_snapshot(saved_input["manifest"])
            if "previous_manifest" in state:
                state["previous_manifest"] = _lane_integration_input.manifest_snapshot(state["previous_manifest"])
        restart = _restarts_finalized(record, state, digest, amend=args.amend_finalization)
        prior = (
            state if restart is not None else (state or {}).get("prior_finalization", record.get("previous_integration"))
        ) or {}
        used_plans, used_wis = {}, {}
        if prior.get("phase") == "finalized" and (state is None or state.get("phase") != "finalized" or restart is not None):
            attempted = set()
            if state is not None and state.get("phase") == "git-integrated":
                attempted.update(state.get("completed", []), state.get("results", {}), state.get("plan_saves", {}))
            used_plans, used_wis = _lane_integration_steps.prior_finalization(record, prior, manifest, attempted=attempted)
        adoptions = _lane_integration_input.implementation_adoptions(manifest, reused=used_wis)
        if state is None or restart is not None or (state["phase"] not in {"git-integrated", "finalized"}):
            _lane_integration_input.check_initial_plan_paths(manifest, reused=used_plans)
        if check_only:
            return _check_input(
                args,
                record,
                worktree,
                target,
                reviewed,
                manifest,
                path,
                adoptions,
                # 合否は変えず、本実行だけに--run-verificationを付けた時の拒否を先に知らせる。  # pyfltr: allow-comment
                verification_missing=not run_verification and not manifest.get("verification") and merges_target(manifest),
                force=force,
                bypass_warnings=bypass_warnings,
            )
        if state is not None and restart is not None:
            if restart == "reopened" or used_plans or used_wis:
                record["previous_integration"] = _lane_records.integration_receipt(state)
            state = None
        if state is not None and args.restart_review:
            if state["phase"] in {"git-integrated", "finalized"}:
                resume = _lane_integration_steps.RESUME_WITHOUT_RESTART_REVIEW
                raise ValueError(Check.MISTAKE.explain(f"Git統合後は同じ入力で未完了の最終化を再開する。{resume}"))
            current_head = _lane_records.git(worktree, "rev-parse", "HEAD")
            if current_head != reviewed and not (args.no_merge and _reviewed_in_target(worktree, target, reviewed)):
                if force:
                    bypass_warnings.append(
                        f"再レビューしたHEAD（{reviewed}）が現在HEAD（{current_head}）と一致しないが--forceにより続行した"
                    )
                else:
                    raise ValueError(Check.MISTAKE.explain(f"再レビューしたHEADが現在HEADと一致しない。{REVIEWED_HEAD_RULE}"))
            try:
                _accept_restart_from(worktree, state.get("new_head", state["old_head"]), reviewed, manifest)
            except ValueError as error:
                if force:
                    bypass_warnings.append(f"{error}（--forceにより続行した）")
                else:
                    raise
            record["previous_integration"] = _lane_records.integration_receipt(state)
            state = None
        if state is not None and state["input_digest"] != digest:
            if args.amend_finalization or (force and state["phase"] in {"verified", "git-integrated"}):
                _lane_integration_input.amend_finalization(state, identity, digest, force=force)
                if force:
                    bypass_warnings.append("統合途中の入力（input_digest）が異なるが--forceにより上書きして続行した")
                _lane_records.save(path, record)
            elif force:
                bypass_warnings.append("統合途中の入力（input_digest）が異なるため--forceにより統合準備からやり直した")
                record["previous_integration"] = _lane_records.integration_receipt(state)
                state = None
            else:
                raise ValueError(
                    Check.MISTAKE.explain(
                        "統合途中の入力が異なる。Git統合前の検証argv・最終化argvの是正は--restart-reviewで再開する。"
                        "現在HEADを--reviewed-headへ渡し、merge結果を再検証する。"
                        "未完了の最終化argvだけの補完は--amend-finalizationを指定する"
                    )
                )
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
            target_head = _lane_records.git(target, "rev-parse", "HEAD")
            if not args.no_merge:
                try:
                    _missing_trailers(record, manifest, worktree, effective_old_head, target_head, adoptions)
                except ValueError as error:
                    if force:
                        bypass_warnings.append(f"{error}（--forceにより続行した）")
                    else:
                        raise
            state = {
                "input_digest": digest,
                "input": identity,
                "phase": "prepared",
                "completed": [],
                "old_head": effective_old_head,
                "target_head": target_head,
            }
            if integrated_elsewhere:
                state["reviewed_in_target"] = True
            if used_plans or used_wis:
                receipt = _lane_records.integration_receipt(prior)
                state["prior_finalization"] = {
                    "phase": receipt["phase"],
                    "plan_save_checks": receipt.get("plan_save_checks", {}),
                    "results": {key: result for key, result in receipt["results"].items() if key.startswith(("plans:", "wis:"))}
                    | {key: {"wi_transition": transition} for key, transition in used_wis.items()},
                }
            if force and force_reason is not None:
                state["bypass_reason"] = force_reason
            record["integration"] = state
            _lane_records.save(path, record)
        if (
            state["phase"] == "finalized"
            and not state.get("reviewed_in_target")
            and _lane_records.git(worktree, "rev-parse", "HEAD") != state.get("new_head", state["old_head"])
        ):
            raise ValueError(
                Check.MISTAKE.explain("前回最終化後に現在HEADが変わっている。今回のレビュー対象HEADとmanifestを渡す")
            )
        if state["phase"] in {"prepared", "merging"}:
            try:
                _check_selection_before_merge(record, manifest, target, no_merge=args.no_merge)
            except ValueError as error:
                if force:
                    bypass_warnings.append(f"{error}（--forceにより続行した）")
                else:
                    raise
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
                raise ValueError(
                    Check.MISTAKE.explain(
                        "mergeの競合を解消した現在HEADを--reviewed-headへ渡し、--restart-reviewで再開する。"
                        "解消が統合先の変更への追随だけなら再レビューしない。レーン自身の変更の意味を変えた時だけ、"
                        "変えた箇所を再レビューしてから再開する"
                    )
                )
            merged_target = False
            if not _lane_records.is_ancestor(worktree, base, current):
                if candidate_path != path:
                    raise ValueError(
                        Check.DATA.explain("合成候補が現在の統合先を含まない。候補を準備・レビューして同じ統合を再開する")
                    )
                if run_verification and not manifest.get("verification") and not force:
                    raise ValueError(Check.MISTAKE.explain("merge後の検証argvがmanifestに無い"))
                state.update(phase="merging", new_base=base)
                _lane_records.save(path, record)
                _lane_records.git(worktree, "-c", "submodule.recurse=false", "merge", "--no-edit", base)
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
                elif manifest.get("verification"):
                    _lane_integration_steps.verify(record, state, manifest["verification"], worktree)
                elif not required:
                    skipped.append("--run-verificationを指定したが、manifestのverificationとproject_verificationが空だった")
                if required:
                    _lane_integration_steps.verify(
                        record, state, required, worktree, prefix="verification-project", reuse_records=False
                    )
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
                    reason = (
                        "--run-verificationが無いため、manifestのverificationとproject_verificationを実行しなかった"
                        "（既定では担当が統合前に検証する）"
                    )
                    if force:
                        reason += "。--forceを指定していた"
                _record_verification_skipped(state, reason)
                _lane_records.save(path, record)
            if (used_plans or used_wis) and _lane_integration_steps.prior_finalization(record, prior, manifest) != (
                used_plans,
                used_wis,
            ):
                raise ValueError(
                    Check.DATA.explain("検証中に前回の計画保存または採否の前提が変わった。--check-onlyで入力を確認する")
                )
            if "deferred_observations" not in state and not force:
                _freeze_observations(record, state, worktree, reviewed, manifest)
            advanced = _update_target(record, state, manifest, args, target, worktree, candidate)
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
            _lane_integration_input.check_finalization_ownership(record, manifest)
            started = _lane_integration_input.integration_started_at(record, manifest)
            if started is not None and "finalization_values" not in state:
                state["finalization_values"] = _lane_integration_input.finalization_values(state, started)
                record.setdefault("lane_started_at", manifest.get("lane_started_at"))
                _lane_records.save(path, record)
            _record_partial_results(record, state, target)
            for group in ("plans", "wis"):
                for row in manifest[group]:
                    for index, argv in enumerate(row["commands"]):
                        key = f"{group}:{row['name']}:{index}"
                        if key in used_wis:
                            state.setdefault("results", {})[key] = {
                                "wi_transition": used_wis[key],
                                "skipped": "同じレーンの前回の採否を確認済み",
                            }
                            state["completed"].append(key)
                            _lane_records.save(path, record)
                            continue
                        if key in used_plans:
                            _lane_integration_steps.finish_prior_plan(record, state, key, argv, used_plans[key])
                            continue
                        expanded = _lane_integration_steps.expand(record, state.get("finalization_values"), argv, key=key)
                        cwd = worktree if group == "plans" else target
                        _lane_integration_steps.integration_command(
                            record,
                            state,
                            key,
                            expanded,
                            cwd,
                            timeout=record["procedure_timeout"],
                        )
            processed = _lane_integration_input.processed_wis(manifest)
            if not force and _OBSERVATION_STAGE not in state["completed"]:
                _finalize_observations(record, state, target, reviewed, manifest)
                _lane_records.save(path, record)
            if "deferred-owner-transfer" not in state["completed"]:
                deferred_candidates = lane_deferred.observed_deferred_wis(
                    manifest,
                    set(_lane_records.allocation(record)["lane_wis"]),
                    target,
                    state["integrated_head"],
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
            if processed and not manifest["plans"] and "wi-review-archive" not in state["completed"]:
                plans_wi_review.archive_lane_review(record["initial_head"], [row["name"] for row in manifest["wis"]])
                state["completed"].append("wi-review-archive")
                _lane_records.save(path, record)
            # 選定原本への記録が必要かは、同じ統合先の他レーンの選定更新と同じ排他の中で判断する。  pyfltr: allow-comment
            with _lane_records.target_locked(record, record["base_branch"]):
                _lane_integration_input.check_finalization_ownership(record, manifest)
                allocated = _lane_records.allocation(record)
                reason = _selection_mark_skipped(allocated, manifest, args.no_merge)
                if reason is not None:
                    if "selection-mark" not in state["completed"]:
                        state["completed"].append("selection-mark")
                        state.setdefault("results", {})["selection-mark"] = {"skipped": f"{reason}ため登録へ記録した"}
                else:
                    _lane_integration_steps.integration_command(
                        record,
                        state,
                        "selection-mark",
                        _lane_integration_steps.atk_script(
                            "run-script",
                            "pick-wi-check",
                            "--",
                            record["selection_file"],
                            "--mark-integrated",
                            record["lane"],
                            "--mark-integrated-wis",
                            json.dumps(processed, ensure_ascii=False),
                            "--output",
                            record["selection_file"],
                            "--work-dir",
                            str(target),
                        ),
                        target,
                        timeout=record["procedure_timeout"],
                    )
            record["processed_wis"] = sorted({*record.get("processed_wis", []), *processed})
            state["phase"] = "finalized"
            state.pop("prior_finalization", None)
            if force and force_reason is not None:
                state["bypass_reason"] = force_reason
            _lane_records.allocation(record)
            _lane_records.save(path, record)
        if (
            not force
            and state["phase"] == "finalized"
            and _OBSERVATION_STAGE not in state["completed"]
            and _legacy_owner_transfer_start(state) is not None
        ):
            _finalize_observations(record, state, target, reviewed, manifest)
            _lane_records.save(path, record)
        output = dict(state, record_path=str(path))
        if bypass_warnings:
            output["bypass_warnings"] = bypass_warnings
            output["bypass_reason"] = force_reason
        return output
