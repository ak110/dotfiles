from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
from typing import Any

from agent_toolkit._atk import lane_integration_input, lane_records, outcome, run_command, trial_worktree
from agent_toolkit._atk.managed_temp import trial_registry
from agent_toolkit._git import command as git_command


def integrate(trial_id: str, target: pathlib.Path, reviewed_head: str) -> dict[str, Any]:
    reviewed = trial_registry.oid(reviewed_head)
    if not target.is_absolute():
        raise ValueError("公開準備の統合先worktreeは絶対パスで指定する")
    target = target.resolve()
    record = trial_worktree.publication_trial(trial_id)
    tree = record.trial.path
    branch = lane_records.worktrees(target).get(str(target))
    if not branch or tree == target or record.trial.ref is None:
        raise ValueError("公開準備の候補とは別の、branchをcheckoutした統合先worktreeを指定する")
    candidate = {
        "ready": True,
        "worktree": str(tree),
        "branch": record.trial.ref.removeprefix("refs/heads/"),
        "common_dir": str(record.common),
    }
    base = record.initial
    lane_integration_input.assert_integration_tree(candidate, target, branch, target_state=False)
    if lane_records.git(tree, "rev-parse", "HEAD") != reviewed:
        raise ValueError("公開準備候補のHEADが検収済みOIDと異なる")
    current = lane_records.git(target, "rev-parse", "HEAD")
    if current == reviewed:
        return {"integrated_head": reviewed, "already_integrated": True}
    if current != base:
        return {"target_advanced": {"expected": base, "actual": current}}
    if git_command.run(["merge-base", "--is-ancestor", base, reviewed], tree, check=False).returncode != 0:
        raise ValueError("公開準備候補が作成時の基点を含まない")
    evidence: list[str] = []
    for argv, slot in lane_integration_input.project_verification(tree, base, reviewed):
        observed, code, failure = run_command.execute(argv, tree, timeout=None, verification=slot)
        evidence.append(str(observed["record_path"]))
        if code:
            raise ValueError(f"公開準備候補の必須検証が終了{code}: {failure or evidence[-1]}")
    with lane_records.target_locked(candidate, branch):
        if trial_worktree.publication_trial(trial_id) != record:
            raise ValueError("検証後に公開準備候補の所有登録が変わった")
        lane_integration_input.assert_integration_tree(candidate, target, branch)
        current = lane_records.git(target, "rev-parse", "HEAD")
        if current != base:
            return {"target_advanced": {"expected": base, "actual": current}, "verification_records": evidence}
        if lane_records.git(tree, "rev-parse", "HEAD") != reviewed:
            raise ValueError("検証後に公開準備候補のHEADが変わった")
        lane_records.git(target, "merge", "--ff-only", reviewed)
    return {"integrated_head": reviewed, "verification_records": evidence}


def dispatch(args: argparse.Namespace) -> int:
    try:
        result = integrate(args.trial_id, args.target_worktree, args.reviewed_head)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_failure(str(error), next_action="候補の基点、所有登録、必須検証を確認する")
        return 2
    print(json.dumps(result, ensure_ascii=False))
    if result.get("target_advanced"):
        outcome.report_warning("公開準備中に統合先が進んだ", next_action="最新の基点で採番・同期・検証を行い直す")
        return 1
    return 0
