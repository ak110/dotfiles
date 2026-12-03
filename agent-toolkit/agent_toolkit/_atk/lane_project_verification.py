import argparse
import json
import pathlib
import re
from typing import Any

from agent_toolkit._atk import lane_integration_input, lane_records, run_command
from agent_toolkit._git import command as git_command


def verify_project(args: argparse.Namespace, session_id: str) -> tuple[dict[str, Any], int]:
    path = args.record.resolve()
    target = args.target_worktree
    if not args.record.is_absolute() or not target.is_absolute():
        raise ValueError("recordとtarget-worktreeは絶対パスで指定する")
    if path.parent != lane_records.session_directory(session_id) or not lane_records.LANE.fullmatch(path.stem):
        raise ValueError("現在の所有sessionのレーン登録を指定する")
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (args.base, args.candidate_head)):
        raise ValueError("baseとcandidate-headは完全なcommit OIDで指定する")
    target = target.resolve()
    with lane_records.lane_locked(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["session_id"] != session_id or record["record_path"] != str(path):
            raise ValueError("レーンの所有登録が一致しない")
        cwd = lane_integration_input.assert_integration_tree(record, target, record["base_branch"], target_state=False)
        _assert_heads(cwd, target, args)
        ancestry = git_command.run(["merge-base", "--is-ancestor", args.base, "HEAD"], cwd, check=False)
        if ancestry.returncode:
            raise ValueError("候補が指定の基点を含まない。統合先へ追随した候補を指定する")
        records = []
        for argv, slot in lane_integration_input.project_verification(cwd, args.base, args.candidate_head, operation=args.mode):
            result, status, _failure = run_command.execute(argv, cwd, None, verification=slot)
            records.append({key: result.get(key) for key in ("record_path", "stdout_path", "stderr_path")})
            if status:
                return {"base": args.base, "candidate_head": args.candidate_head, "records": records}, status
        _assert_heads(cwd, target, args)
        if lane_integration_input.has_worktree_changes(cwd):
            raise ValueError("検証中に候補の作業ツリーが変わった。同じ基点のcleanな候補でやり直す")
    return {"base": args.base, "candidate_head": args.candidate_head, "records": records}, 0


def _assert_heads(cwd: pathlib.Path, target: pathlib.Path, args: argparse.Namespace) -> None:
    if lane_records.git(target, "rev-parse", "HEAD") != args.base:
        raise ValueError("統合先が指定した基点と異なる。最新の基点に追随して事前検証し直す")
    if lane_records.git(cwd, "rev-parse", "HEAD") != args.candidate_head:
        raise ValueError("レーンのHEADが指定した候補と異なる。事前検証する現在の候補を指定する")
