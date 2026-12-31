from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from collections.abc import Sequence
from typing import Literal, TypedDict

from agent_toolkit._atk import lane_integration_input, lane_records, outcome
from agent_toolkit._atk.managed_temp import trial_registry
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command


class AlreadyMerged(TypedDict):
    merged_head: str
    already_merged: Literal[True]


class MergedRelease(TypedDict):
    merged_head: str
    release_head: str


def merge_release(
    target: pathlib.Path, release_head: str, upstream_head: str | None = None, accepted_head: str | None = None
) -> AlreadyMerged | MergedRelease:
    release = trial_registry.oid(release_head)
    if not target.is_absolute():
        raise ValueError(Check.MISTAKE.explain("統合先worktreeは絶対パスで指定する"))
    target = target.resolve()
    branch = lane_records.worktrees(target).get(str(target))
    if not branch:
        raise ValueError(Check.MISTAKE.explain(f"ブランチをチェックアウトした統合先worktreeを指定する: {target}"))
    if git_command.run(["cat-file", "-e", f"{release}^{{commit}}"], target, check=False).returncode:
        raise ValueError(f"リリースのコミットが手元に無い: {release}（git fetchで取得してから再実行する）")
    upstream = trial_registry.oid(upstream_head) if upstream_head is not None else None
    accepted = trial_registry.oid(accepted_head) if accepted_head is not None else None
    if accepted is not None and upstream is None:
        raise ValueError(Check.MISTAKE.explain("--accepted-headは--upstream-headと一緒に指定する"))
    with lane_records.target_locked({"common_dir": lane_records.common(target)}, branch):
        if upstream is not None:
            lane_integration_input.assert_quiescent_tree(target, branch, untracked=False)
            head = lane_records.git(target, "rev-parse", "HEAD")
            accepted_ahead = head == accepted and lane_records.is_ancestor(target, upstream, head)
            if not accepted_ahead:
                if not lane_records.is_ancestor(target, "HEAD", upstream):
                    raise ValueError(
                        Check.DATA.explain(
                            f"統合先を公開済みの上流 {upstream} へ fast-forward できない。上流OIDと未公開の変更を確認する"
                            "（含めてよい取り込みを載せたHEADなら--accepted-headにその完全OIDを渡す）"
                        )
                    )
                lane_integration_input.assert_target_untracked_clear(target, upstream)
                lane_records.git(target, "merge", "--ff-only", upstream)
        if lane_records.is_ancestor(target, release, "HEAD"):
            return {"merged_head": lane_records.git(target, "rev-parse", "HEAD"), "already_merged": True}
        lane_integration_input.assert_quiescent_tree(target, branch, untracked=False)
        lane_integration_input.assert_target_untracked_clear(target, release)
        message = f"Merge release {release[:12]} into {branch}"
        merged = git_command.run(
            ["merge", "--no-ff", "--no-edit", "-m", message, release], target, capture_output=True, text=True, check=False
        )
        if merged.returncode:
            git_command.run(["merge", "--abort"], target, check=False)
            raise ValueError(f"リリースのマージが競合した: {merged.stdout.strip()} {merged.stderr.strip()}")
        return {"merged_head": lane_records.git(target, "rev-parse", "HEAD"), "release_head": release}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script merge-release",
        description=(
            "公開済みのリリースのコミットを、統合先の排他の中で統合先ブランチへ取り込む。"
            "競合したら統合先を変えずに終了2で返す。取り込み済みなら成功する。プッシュはしない。"
        ),
    )
    parser.add_argument("--target-worktree", type=pathlib.Path, metavar="DIR", required=True, help="統合先worktreeの絶対パス。")
    parser.add_argument("--release-head", required=True, help="公開済みのリリースのコミットの完全OID。")
    parser.add_argument(
        "--upstream-head",
        help=(
            "省略可。取得済みの公開上流の完全OID。統合先が同じかfast-forwardできる場合だけ、そのOIDから取り込む。"
            "統合先が上流より先行するときは--accepted-headと一致する場合だけ受理する。"
        ),
    )
    parser.add_argument(
        "--accepted-head",
        help=(
            "省略可。--upstream-headと併用する。委譲元が同じプッシュに含めてよいと認めた未プッシュの取り込みを載せた統合先HEADの完全OID。"
            "HEADがこのOIDと一致し上流がその祖先なら、fast-forwardせずにその上へ取り込む。一致しなければ終了2。"
        ),
    )
    args = parser.parse_args(argv)
    try:
        result = merge_release(args.target_worktree, args.release_head, args.upstream_head, args.accepted_head)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_failure(str(error), next_action=for_error(error, hint="統合先の状態とリリースのコミットを確認する"))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
