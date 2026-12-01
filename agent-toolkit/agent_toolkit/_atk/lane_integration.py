from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import pathlib
import re
import typing

from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import plans_wi_review
from agent_toolkit._git import command as git_command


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

    検証と人の判断は区間の外で終えておき、統合先単位の排他は統合先HEADの確認と更新の間だけ保持する。
    前進を検出した場合は工程を変えずに返し、既存の`--restart-review`による追加merge・検証へ戻す。
    """
    # --no-mergeも統合先を書かないが同じ排他を取る。他レーンのfast-forwardが一時的に作るロックファイルを
    # 中断状態と誤判定せず、その更新の終了を待ってから統合先の作業ツリーと中断状態を確かめるためである。
    with _lane_records.target_locked(record, args.target_branch):
        _lane_integration_input.assert_integration_tree(candidate, target, args.target_branch)
        if not args.no_merge:
            expected = state.get("new_base") or state.get("verified_base")
            current = _lane_records.git(target, "rev-parse", "HEAD")
            if current != expected:
                return {"expected": expected or "", "actual": current}
        if not args.no_merge:
            if _lane_records.git(worktree, "rev-parse", "HEAD") != state["new_head"]:
                raise ValueError("検証済みHEADが変わっている")
            _lane_records.git(target, "merge", "--ff-only", state["new_head"])
        state.update(phase="git-integrated", integrated_head=_lane_records.git(target, "rev-parse", "HEAD"))
        _lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def integrate(args: argparse.Namespace, session_id: str) -> dict[str, typing.Any]:
    for path in (args.record, args.manifest, args.target_worktree):
        if path is not None and not path.is_absolute():
            raise ValueError("record・manifest・target-worktreeは絶対パスで指定する")
    path = args.record.resolve()
    if path.parent != _lane_records.session_directory(session_id) or not _lane_records.LANE.fullmatch(path.stem):
        raise ValueError("recordは現在の所有sessionの登録済みlane recordを指定する")
    candidate_record = getattr(args, "candidate_record", None)
    candidate_path = path
    if candidate_record is not None:
        candidate_path = candidate_record.resolve()
        if (
            not candidate_record.is_absolute()
            or candidate_path.parent != path.parent
            or candidate_path.suffix != ".json"
            or not _lane_records.LANE.fullmatch(candidate_path.stem)
            or args.no_merge
        ):
            raise ValueError("candidate-recordは同じ所有sessionの登録を絶対パスで指定し、Git統合に使う")
    # レーンと候補を相互参照する場合にも循環待ちを生まない順で排他を取る。  pyfltr: allow-comment
    with contextlib.ExitStack() as locks:
        for source in sorted({path, candidate_path}):
            locks.enter_context(_lane_records.lane_locked(source))
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["session_id"] != session_id or record["record_path"] != str(path):
            raise ValueError("統合するレーンの書込所有を確認できない")
        args.target_branch = args.target_branch or record["base_branch"]
        target = (args.target_worktree or pathlib.Path(record["repo"])).resolve()
        if args.target_branch != record["base_branch"]:
            raise ValueError("統合先branchが所有登録と異なる")
        worktree = _lane_integration_input.assert_integration_tree(record, target, args.target_branch, target_state=False)
        change_tree = worktree
        candidate = record
        if candidate_path != path:
            candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
            if (
                candidate["session_id"] != session_id
                or candidate["record_path"] != str(candidate_path)
                or candidate["common_dir"] != record["common_dir"]
                or candidate["base_branch"] != record["base_branch"]
            ):
                raise ValueError("合成候補の所有session・リポジトリ・統合先branchが一致しない")
            worktree = _lane_integration_input.assert_integration_tree(
                candidate, target, args.target_branch, target_state=False
            )
            _lane_records.git(
                worktree, "merge-base", "--is-ancestor", _lane_records.git(change_tree, "rev-parse", "HEAD"), "HEAD"
            )
        excluded: frozenset[str] = frozenset([session_id, *(args.writer_session or []), *_lane_activity.caller_chain()])
        writers = _lane_activity.unowned_writers(tuple(dict.fromkeys((change_tree, worktree))), excluded)
        if writers:
            raise ValueError(
                f"現在の書込所有に含まれない担当が稼働中: {len(writers)}件。"
                + "; ".join(writer.describe() for writer in writers)
                + "。各担当の担当範囲と統合への合意を確かめ、合意した担当は--writer-sessionへ反復指定し、"
                "合意しない担当は終了を待ってから同じlane integrateを再実行する。"
                "読み取りだけの補助の担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい"
            )
        manifest = _lane_integration_input.integration_input(args, record)
        if (
            "lane_started_at" in manifest
            and "lane_started_at" in record
            and _lane_integration_input.lane_started_at(manifest["lane_started_at"])
            != _lane_integration_input.lane_started_at(record["lane_started_at"])
        ):
            raise ValueError(
                f"lane_started_atが所有登録の最初のレーン開始時刻と異なる: {record['lane_started_at']}。"
                "担当の置換や追加統合でも最初の起点を渡す"
            )
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.reviewed_head):
            raise ValueError("reviewed-headは7文字以上の一意なcommit OIDで指定する")
        reviewed = _lane_records.git(worktree, "rev-parse", "--verify", f"{args.reviewed_head}^{{commit}}")
        identity = {
            "reviewed_head": reviewed,
            "target": str(target),
            "branch": args.target_branch,
            "manifest": manifest,
            "no_merge": args.no_merge,
        }
        if candidate_path != path:
            identity["candidate_record"] = str(candidate_path)
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        state: dict[str, typing.Any] | None = record.get("integration")
        if (
            state is not None
            and state["phase"] == "finalized"
            and not _lane_records.selection_state(record)["integrated"]
            and (state["input_digest"] != digest or state.get("selection_integrated", True))
        ):
            record["previous_integration"] = _lane_records.integration_receipt(state)
            state = None
        if state is not None and (
            state["phase"] in {"rebasing", "rebased", "awaiting-validation"}
            or (state["phase"] == "verified" and "rewrite_map" in state)
        ):
            if state.get("new_head"):
                _lane_records.git(worktree, "merge-base", "--is-ancestor", state["new_head"], reviewed)

            record["previous_integration"] = state
            state = None
        if state is not None and args.restart_review:
            if state["phase"] in {"git-integrated", "finalized"}:
                raise ValueError("Git統合後は同じ入力で未完了の最終化を再開する")
            if _lane_records.git(worktree, "rev-parse", "HEAD") != reviewed:
                raise ValueError("再レビューしたHEADが現在HEADと一致しない")
            _lane_records.git(worktree, "merge-base", "--is-ancestor", state.get("new_head", state["old_head"]), reviewed)
            record["previous_integration"] = _lane_records.integration_receipt(state)
            state = None
        if state is not None and state["input_digest"] != digest:
            if args.amend_finalization:
                _lane_integration_input.amend_finalization(state, identity, digest)
                _lane_records.save(path, record)
            elif state["phase"] != "finalized":
                raise ValueError(
                    "統合途中の入力が異なる。Git統合前の検証argv・最終化argvの是正は--restart-reviewで再開する。"
                    "現在HEADを--reviewed-headへ渡し、merge結果を再検証する。"
                    "未完了の最終化argvだけの補完は--amend-finalizationを指定する"
                )
            else:
                state = None
        if state is None:
            if _lane_records.git(worktree, "rev-parse", "HEAD") != reviewed:
                raise ValueError("現在HEADがレビュー対象HEADと一致しない")
            state = {
                "input_digest": digest,
                "input": identity,
                "phase": "prepared",
                "completed": [],
                "old_head": reviewed,
                "target_head": _lane_records.git(target, "rev-parse", "HEAD"),
            }
            record["integration"] = state
            _lane_records.save(path, record)
        if state["phase"] == "finalized" and _lane_records.git(worktree, "rev-parse", "HEAD") != state.get(
            "new_head", state["old_head"]
        ):
            raise ValueError("前回最終化後に現在HEADが変わっている。今回のレビュー対象HEADとmanifestを渡す")
        if state["phase"] in {"prepared", "merging"} and not args.no_merge:
            base = _lane_records.git(target, "rev-parse", "HEAD")
            current = _lane_records.git(worktree, "rev-parse", "HEAD")
            if candidate_path != path and current != reviewed:
                raise ValueError("合成候補の現在HEADがレビュー対象HEADと一致しない")
            if state["phase"] == "merging" and current != state["old_head"]:
                raise ValueError("merge解消後の現在HEADをレビューし、--reviewed-headと--restart-reviewで再開する")
            ancestor = git_command.run(["merge-base", "--is-ancestor", base, current], worktree, check=False).returncode
            if ancestor not in {0, 1}:
                raise ValueError("統合先との祖先判定が失敗した")
            if ancestor == 1:
                if candidate_path != path:
                    raise ValueError("合成候補が現在の統合先を含まない。候補を準備・レビューして同じ統合を再開する")
                if not manifest.get("verification"):
                    raise ValueError("merge後の検証argvがmanifestに無い")
                state.update(phase="merging", new_base=base)
                _lane_records.save(path, record)
                _lane_records.git(worktree, "-c", "submodule.recurse=false", "merge", "--no-edit", base)
                current = _lane_records.git(worktree, "rev-parse", "HEAD")
            state.update(phase="verified", new_head=current, verified_base=base, new_base=base)
            _lane_records.save(path, record)
        if state["phase"] == "verified" or (state["phase"] == "prepared" and args.no_merge):
            required = (
                []
                if args.no_merge
                else _lane_integration_input.project_verification(worktree, state["new_base"], state["new_head"])
            )
            _lane_integration_input.verify(record, state, manifest.get("verification", []), worktree)
            if required:
                _lane_integration_input.verify(record, state, required, worktree, prefix="verification-project")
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
            _lane_records.git(target, "merge-base", "--is-ancestor", state["integrated_head"], "HEAD")
            _lane_integration_input.check_finalization_ownership(record, manifest)
            if "lane_started_at" in manifest and "finalization_values" not in state:
                state["finalization_values"] = _lane_integration_input.finalization_values(
                    state, _lane_integration_input.lane_started_at(manifest["lane_started_at"])
                )
                record["lane_started_at"] = manifest["lane_started_at"]
                _lane_records.save(path, record)
            for group in ("plans", "wis"):
                for row in manifest[group]:
                    for index, argv in enumerate(row["commands"]):
                        _lane_integration_input.integration_command(
                            record,
                            state,
                            f"{group}:{row['name']}:{index}",
                            _lane_integration_input.expand(record, state.get("finalization_values"), argv),
                            worktree if group == "plans" else target,
                            timeout=record["procedure_timeout"],
                        )
            if not manifest["plans"] and "wi-review-archive" not in state["completed"]:
                plans_wi_review.archive_lane_review(record["initial_head"], [row["name"] for row in manifest["wis"]])
                state["completed"].append("wi-review-archive")
                _lane_records.save(path, record)
            processed = _lane_integration_input.processed_wis(manifest)
            selected = pathlib.Path(record["selection_file"])
            # 選定原本への記録が必要かは、他レーンの選定更新と同じ排他の中で判断する。  pyfltr: allow-comment
            with _lane_records.locked(session_id):
                _lane_integration_input.check_finalization_ownership(record, manifest)
                selection = _lane_records.read_selection(record)
                owner_only = (
                    selection is not None
                    and selection.get("unlisted")
                    and not manifest["plans"]
                    and not manifest["wis"]
                    and not args.no_merge
                )
                if selection is None or owner_only:
                    if "selection-mark" not in state["completed"]:
                        state["completed"].append("selection-mark")
                        reason = "選定原本が失効した" if selection is None else "選定に当レーンの割当がない"
                        state.setdefault("results", {})["selection-mark"] = {"skipped": f"{reason}ため所有登録へ記録した"}
                else:
                    _lane_integration_input.integration_command(
                        record,
                        state,
                        "selection-mark",
                        _lane_integration_input.atk_script(
                            "run-script",
                            "pick-wi-check",
                            "--",
                            str(selected),
                            "--mark-integrated",
                            record["lane"],
                            "--mark-integrated-wis",
                            json.dumps(processed, ensure_ascii=False),
                            "--output",
                            str(selected),
                            "--work-dir",
                            str(target),
                        ),
                        target,
                        timeout=record["procedure_timeout"],
                    )
                    selection = _lane_records.read_selection(record)
            if selection is None:
                selection = _lane_records.selection_state(record)
                known = set(selection.get("processed_wis", [])) | set(processed)
                selection["processed_wis"] = sorted(known)
                selection["integrated"] = selection["integrated"] or set(selection["lane_wis"]) <= known
            elif owner_only:
                selection["integrated"] = True
            record["selection"] = selection
            state["selection_integrated"] = selection["integrated"]
            state["phase"] = "finalized"
            _lane_records.save(path, record)
        return dict(state, record_path=str(path))
