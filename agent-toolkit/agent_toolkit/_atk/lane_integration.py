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


def _wi_trailers(tree: pathlib.Path, include: str, exclude: str) -> set[str]:
    listed = _lane_records.git(tree, "log", "--format=%(trailers:key=WI,valueonly)", include, f"^{exclude}")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def _accept_restart_from(tree: pathlib.Path, previous: str, reviewed: str, manifest: dict[str, typing.Any]) -> None:
    """前回検証したHEADを祖先に持たない再レビューも受け付け、最終化するWIの成果を外した場合だけ止める。  pyfltr: allow-comment

    合成候補から一部のレーンの成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して
    検証からやり直す。止めるのは、外したcommitの`WI:`が今回最終化するWIを指し、再レビューしたHEADの側に
    同じWIのcommitが無い場合で、統合先に成果の無いWIを採用する誤りを防ぐ。
    """
    result = git_command.run(
        ["merge-base", "--is-ancestor", previous, reviewed], tree, check=False, capture_output=True, text=True
    )
    ancestor = result.returncode
    if ancestor == 0:
        return
    if ancestor != 1:
        raise ValueError(
            f"前回検証したHEAD（{previous}）と再レビューしたHEAD（{reviewed}）の祖先判定が終了{ancestor}で失敗した:"
            f" {result.stderr.strip() or '診断なし'}。両方のOIDがレーンの作業ツリー{tree}にあるかを"
            "`git cat-file -e <OID>`で確かめ、無ければ前回の候補を取得し直してから同じ--restart-reviewを再実行する"
        )
    lost = sorted(
        (_wi_trailers(tree, previous, reviewed) & _lane_integration_input.finalization_wis(manifest))
        - _wi_trailers(tree, reviewed, previous)
    )
    if lost:
        raise ValueError(
            f"再レビューしたHEADが、今回最終化するWIの成果を前回検証したHEAD（{previous}）から外している: {lost}。"
            "外した成果を候補へ戻して再レビューするか、そのWIを今回の最終化から外して"
            "（manifestの該当行のcommandsを空にし、processed_wisからも除く）同じ--restart-reviewを再実行する"
        )


def _reviewed_in_target(worktree: pathlib.Path, target: pathlib.Path, reviewed: str) -> bool:
    """--no-mergeで、レビュー済みHEADがレーンの履歴にあり統合先にも統合済みかを返す。  pyfltr: allow-comment"""
    for tree in (worktree, target):
        result = git_command.run(
            ["merge-base", "--is-ancestor", reviewed, "HEAD"], tree, check=False, capture_output=True, text=True
        )
        ancestor = result.returncode
        if ancestor not in {0, 1}:
            raise ValueError(
                f"レビュー済みHEAD（{reviewed}）と{tree}のHEADの祖先判定が終了{ancestor}で失敗した:"
                f" {result.stderr.strip() or '診断なし'}。--reviewed-headに実際にレビューしたHEADの完全なOIDを渡し、"
                "そのOIDが作業ツリーにあるかを`git cat-file -e <OID>`で確かめて同じ操作を再実行する"
            )
        if ancestor:
            return False
    return True


def _missing_trailers(worktree: pathlib.Path, reviewed: str, target_head: str, manifest: dict[str, typing.Any]) -> None:
    if missing := sorted(
        _lane_integration_input.implementation_adoptions(manifest) - _wi_trailers(worktree, reviewed, target_head)
    ):
        raise ValueError(
            f"統合前の承認HEADにWI: trailerが無い: {', '.join(missing)}。"
            "追加commitかrebaseで該当するWI: <ファイル名>を付け、再レビューし、"
            "新しいHEADの統合許可を取り直して--reviewed-headにそのOIDを渡す"
        )


def _check_input(
    args: argparse.Namespace,
    worktree: pathlib.Path,
    target: pathlib.Path,
    reviewed: str,
    manifest: dict[str, typing.Any],
    path: pathlib.Path,
) -> dict[str, typing.Any]:
    """`--check-only`: 統合と同じ判定で入力だけを確かめ、所有登録・統合先・レーンのbranchを変えずに返す。  pyfltr: allow-comment

    稼働中の担当の検査と、統合先の作業ツリーの静止の確認は統合の時点の状態に依るため、本実行に任せる。
    """
    if _lane_records.git(worktree, "rev-parse", "HEAD") != reviewed and not (
        args.no_merge and _reviewed_in_target(worktree, target, reviewed)
    ):
        raise ValueError("現在HEADがレビュー対象HEADと一致しない。レビューした現在HEADを--reviewed-headへ渡す")
    target_head = _lane_records.git(target, "rev-parse", "HEAD")
    contained = True
    project: list[list[str]] = []
    if not args.no_merge:
        _missing_trailers(worktree, reviewed, target_head, manifest)
        contained = (
            git_command.run(["merge-base", "--is-ancestor", target_head, reviewed], worktree, check=False).returncode == 0
        )
        if contained:
            project = [argv for argv, _ in _lane_integration_input.project_verification(worktree, target_head, reviewed)]
    return {
        "check_only": True,
        "passed": True,
        "record_path": str(path),
        "reviewed_head": reviewed,
        "target_head": target_head,
        "target_contained": contained,
        "wis": sorted(row["name"] for row in manifest["wis"]),
        "adoptions": sorted(_lane_integration_input.implementation_adoptions(manifest)),
        "project_verification": project,
        "next_action": (
            "入力検査に合格した。project_verificationの各argvを承認するHEADの作業ツリーで実行し、成功を統合準備の報告へ含める"
            if contained
            else "入力検査に合格したが、承認するHEADが統合先の現在HEADを含まない。統合先をmergeした候補で再検査する"
        ),
    }


def record_owner(record: pathlib.Path) -> str | None:
    """所有登録の`session_id`を返す。読めない場合は呼び出し側の既定の解決に任せる。  pyfltr: allow-comment"""
    try:
        owner = json.loads(record.read_text(encoding="utf-8")).get("session_id")
    except OSError, ValueError, AttributeError:
        return None
    return owner if isinstance(owner, str) and owner else None


def integrate(args: argparse.Namespace, session_id: str) -> dict[str, typing.Any]:
    for path in (args.record, args.manifest, args.target_worktree):
        if path is not None and not path.is_absolute():
            raise ValueError("record・manifest・target-worktreeは絶対パスで指定する")
    path = args.record.resolve()
    if path.parent != _lane_records.session_directory(session_id) or not _lane_records.LANE.fullmatch(path.stem):
        owner = record_owner(path)
        hint = f"。所有登録のsession_idは{owner}（--session-idを省くとこれを使う）" if owner and owner != session_id else ""
        raise ValueError(f"recordは現在の所有sessionの登録済みlane recordを指定する{hint}")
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
        if args.target_branch != record["base_branch"]:
            raise ValueError("統合先branchが所有登録と異なる")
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
                candidate["session_id"] != session_id
                or candidate["record_path"] != str(candidate_path)
                or candidate["common_dir"] != record["common_dir"]
                or candidate["base_branch"] != record["base_branch"]
            ):
                raise ValueError("合成候補の所有session・リポジトリ・統合先branchが一致しない")
            worktree = _lane_integration_input.assert_integration_tree(
                candidate, target, args.target_branch, target_state=False
            )
            lane_head = _lane_records.git(change_tree, "rev-parse", "HEAD")
            if git_command.run(["merge-base", "--is-ancestor", lane_head, "HEAD"], worktree, check=False).returncode:
                raise ValueError(
                    f"合成候補がレーンの現在HEAD（{lane_head}）を含まない。"
                    "候補へレーンの現在HEADをmergeしてレビューし直すか、外したレーンは合成候補を使わずに統合する"
                )
        check_only = getattr(args, "check_only", False)
        excluded: frozenset[str] = frozenset([session_id, *(args.writer_session or []), *_lane_activity.caller_chain()])
        # 稼働中の担当は統合の時点の状態なので、入力だけを確かめる事前の検査では数えない。  pyfltr: allow-comment
        writers = () if check_only else _lane_activity.unowned_writers(tuple(dict.fromkeys((change_tree, worktree))), excluded)
        if writers:
            raise ValueError(
                f"現在の書込所有に含まれない担当が稼働中: {len(writers)}件。"
                + "; ".join(writer.describe() for writer in writers)
                + "。各担当の担当範囲と統合への合意を確かめ、合意した担当は--writer-sessionへ反復指定し、"
                "合意しない担当は終了を待ってから同じlane integrateを再実行する。"
                "読み取りだけの補助の担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい"
            )
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.reviewed_head):
            raise ValueError("reviewed-headは7文字以上の一意なcommit OIDで指定する")
        reviewed = _lane_records.git(worktree, "rev-parse", "--verify", f"{args.reviewed_head}^{{commit}}")
        phase = (record.get("integration") or {}).get("phase")
        requires_verification = False
        if (
            not args.no_merge
            and candidate_path == path
            and (phase not in {"git-integrated", "finalized", "verified"} or args.restart_review)
        ):
            requires_verification = (
                git_command.run(["merge-base", "--is-ancestor", "HEAD", reviewed], target, check=False).returncode == 1
            )
        manifest = _lane_integration_input.integration_input(
            args, record, reviewed=reviewed, target=target, requires_verification=requires_verification
        )
        if check_only:
            return _check_input(args, worktree, target, reviewed, manifest, path)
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
        identity["manifest"] = _lane_integration_input.manifest_snapshot(manifest)
        state: dict[str, typing.Any] | None = record.get("integration")
        if state is not None:
            saved_input = state["input"]
            saved_input["manifest"] = _lane_integration_input.manifest_snapshot(saved_input["manifest"])
            if "previous_manifest" in state:
                state["previous_manifest"] = _lane_integration_input.manifest_snapshot(state["previous_manifest"])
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
                _accept_restart_from(worktree, state["new_head"], reviewed, manifest)
            record["previous_integration"] = state
            state = None
        if state is not None and args.restart_review:
            if state["phase"] in {"git-integrated", "finalized"}:
                raise ValueError("Git統合後は同じ入力で未完了の最終化を再開する")
            if _lane_records.git(worktree, "rev-parse", "HEAD") != reviewed and not (
                args.no_merge and _reviewed_in_target(worktree, target, reviewed)
            ):
                raise ValueError("再レビューしたHEADが現在HEADと一致しない")
            _accept_restart_from(worktree, state.get("new_head", state["old_head"]), reviewed, manifest)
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
            integrated_elsewhere = False
            if _lane_records.git(worktree, "rev-parse", "HEAD") != reviewed:
                integrated_elsewhere = args.no_merge and _reviewed_in_target(worktree, target, reviewed)
                if not integrated_elsewhere:
                    raise ValueError(
                        "現在HEADがレビュー対象HEADと一致しない"
                        + (
                            "。--no-mergeでは、現在HEADと異なるレビュー済みHEADは、レーンの履歴にあり統合先にも統合済みの場合"
                            "（他レーンが統合した成果の最終化）だけ受け付ける。実際にレビューしたHEADを--reviewed-headへ渡し、"
                            "統合先へ未統合ならその成果を統合してから再実行する"
                            if args.no_merge
                            else ""
                        )
                    )
            target_head = _lane_records.git(target, "rev-parse", "HEAD")
            if not args.no_merge:
                _missing_trailers(worktree, reviewed, target_head, manifest)
            state = {
                "input_digest": digest,
                "input": identity,
                "phase": "prepared",
                "completed": [],
                "old_head": reviewed,
                "target_head": target_head,
            }
            if integrated_elsewhere:
                state["reviewed_in_target"] = True
            record["integration"] = state
            _lane_records.save(path, record)
        if (
            state["phase"] == "finalized"
            and not state.get("reviewed_in_target")
            and _lane_records.git(worktree, "rev-parse", "HEAD") != state.get("new_head", state["old_head"])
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
            if state.get("reviewed_in_target"):
                # 統合済みの成果は統合した側で検証済みで、現在HEADは次の作業を含むため再検証しない。  pyfltr: allow-comment
                if "verification-skipped" not in state["completed"]:
                    state["completed"].append("verification-skipped")
                    state.setdefault("results", {})["verification-skipped"] = {
                        "skipped": "レビュー済みHEADは統合先へ統合済みのため、manifestのverificationを実行しなかった"
                    }
            else:
                _lane_integration_input.verify(record, state, manifest.get("verification", []), worktree)
            if required:
                _lane_integration_input.verify(
                    record, state, required, worktree, prefix="verification-project", reuse_records=False
                )
            _lane_integration_input.verify_wi_revisions(record, state, manifest.get("wi_revisions", {}), worktree)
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
            started = _lane_integration_input.integration_started_at(record, manifest)
            if started is not None and "finalization_values" not in state:
                state["finalization_values"] = _lane_integration_input.finalization_values(state, started)
                record.setdefault("lane_started_at", manifest.get("lane_started_at"))
                _lane_records.save(path, record)
            for group in ("plans", "wis"):
                for row in manifest[group]:
                    for index, argv in enumerate(row["commands"]):
                        key = f"{group}:{row['name']}:{index}"
                        expanded = _lane_integration_input.expand(record, state.get("finalization_values"), argv, key=key)
                        cwd = target
                        if group == "plans":
                            expanded, cwd = _lane_integration_input.plan_check_location(
                                expanded, worktree, record["common_dir"]
                            )
                        _lane_integration_input.integration_command(
                            record,
                            state,
                            key,
                            expanded,
                            cwd,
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
