from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Sequence

from agent_toolkit._atk import (
    git_sync,
    interrupted_save,
    lane_merge_preflight,
    lane_merge_queue,
    lane_publication,
    lane_records,
)
from agent_toolkit._atk.outcome import report_failure
from agent_toolkit._atk.wi import branches, entries, frontmatter, sync
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES, WI_STATES
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import locations

_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
_HANDOFF = re.compile(r"handoff/(lane-(\d{8}-\d{6}-\d{3}))-([0-9a-f]{40}(?:[0-9a-f]{24})?)", re.ASCII)
"""ブランチの名前は`agent-toolkit/agent_toolkit/_atk/lane_handoff_draft.py`の`branch_prefix`と`prepare`が付ける。 pyfltr: allow-comment(連動先)"""


def _decision(repository: str, base: str, branch: str, head: str) -> tuple[str, dict[str, str]]:
    key = {"repository": repository, "base": base, "branch": branch}
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    return f"kept-branches/{digest}.json", {**key, "head": head}


def _check_clean(notes: pathlib.Path, relative: str) -> None:
    if git_command.output(["status", "--porcelain", "--ignored=matching", "--", relative], notes):
        raise ActionableError(
            Check.DATA.explain(f"{relative}に未保存の変更がある"),
            next_action=interrupted_save.edited_next_action(notes, relative),
        )


def _save(work: pathlib.Path, notes: pathlib.Path, pending: dict[str, dict[str, str]]) -> None:
    message = "chore: 公開後に残すブランチと先端を記録する"
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes) as mutation:
        for relative, decision in pending.items():
            _check_clean(notes, relative)
            ref = "refs/heads/" + decision["branch"]
            if lane_records.git(work, "ls-remote", "--refs", "origin", ref) != f"{decision['head']}\t{ref}":
                raise ActionableError(
                    Check.DATA.explain(f"保存前に先端が変わった: {ref}"),
                    next_action="--keepを外して実行し、今の先端を確かめる",
                )
        for relative, decision in pending.items():
            interrupted_save.save(notes, notes / relative, json.dumps(decision, ensure_ascii=False) + "\n", message)
        with git_sync.undisplaced(pending):
            mutation.commit(message, [])
        if git_sync.push_was_deferred(notes):
            raise ActionableError(
                "残すブランチの記録を共有先へ同期できていない",
                next_action="private-notesの同期の診断に従って差分を解消し、再実行する",
            )


def _temporary(
    work: pathlib.Path, repository: str, base: str, keep: Sequence[tuple[str, str]]
) -> tuple[dict[str, str], dict[str, str]]:
    lane_publication._check_origin(work, repository, base)
    # 登録を読めないまま続けると、登録だけにある共有ブランチを守れない。 pyfltr: allow-comment(判断の理由)
    branches.registry(strict=True)
    shared = lane_merge_preflight.shared_branches(work, base, repository)
    published = lane_merge_queue._fetch_base(work, base)
    listed = lane_records.git(work, "ls-remote", "--symref", "origin", "HEAD", "refs/heads/*")
    rows = [line.split("\t") for line in listed.splitlines()]
    shared |= {value.removeprefix("ref: refs/heads/") for value, _ in rows if value.startswith("ref: ")}
    heads = {ref.removeprefix("refs/heads/"): oid for oid, ref in rows if ref.startswith("refs/heads/")}

    notes = locations.private_notes_root()
    if not notes.is_dir():
        raise ValueError(f"WIの保存先がないため、ブランチを使う作業を確かめられない: {notes}")
    # ほかのホストで着手し直したWIを見落とさないよう、同期してから読む。 pyfltr: allow-comment(判断の理由)
    kept = set()
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        for branch, head in heads.items():
            relative, expected = _decision(repository, base, branch, head)
            path = notes / relative
            if path.is_file() and json.loads(path.read_text(encoding="utf-8")) == expected:
                _check_clean(notes, relative)
                kept.add(branch)
    active: dict[str, str] = {}
    settled: set[str] = set()
    for path, _, text, state, _ in entries.iter_entries(
        notes,
        WI_STATES,
        repository,
        indexed=True,
        archive_states=WI_STATES,
        archive_filter=lambda _, row: row.metadata.get("merge_branch") in heads,
    ):
        shared.add(branches.stored(text) or base)
        if state in WI_ACTIVE_STATES:
            active[path.stem] = text
        else:
            settled.add(str((frontmatter.parse_frontmatter(text) or ({}, ""))[0].get("merge_branch")))

    upstreams = lane_records.git(work, "for-each-ref", "--format=%(upstream:remoteref)", "refs/heads").splitlines()
    used = {*lane_records.worktrees(work).values(), *(ref.removeprefix("refs/heads/") for ref in upstreams)}
    candidates, retained, keepable = {}, {}, {}
    for branch, head in sorted(heads.items()):
        lane, wi, named = match.groups() if (match := _HANDOFF.fullmatch(branch)) else (None, None, None)
        if branch in shared or branch in kept or branch.startswith("release/"):
            continue
        # 戻された変更の続きなど、`merge_branch`を外したWIも本文でブランチを指す。 pyfltr: allow-comment(判断の理由)
        mention = re.compile(rf"(?<![\w./-]){re.escape(branch)}(?![\w/-])", re.ASCII)
        records = [json.loads(path.read_text(encoding="utf-8")) for path in lane_records.find_records(lane)] if lane else []
        if using := [name for name, text in active.items() if name == wi or mention.search(text)]:
            retained[branch] = f"使用中（終えていないWI: {'、'.join(using)}）"
        elif any((record.get("handoff_pending") or {}).get("head") == head for record in records):
            retained[branch] = f"使用中（{lane}が引き渡しの途中）"
        elif branch in used:
            retained[branch] = "使用中（手元の作業ツリーかブランチが使っている）"
        # 公開先の履歴は取得済みなので、手元にないコミットは公開先に入っていない。 pyfltr: allow-comment(判断の理由)
        elif git_command.run(
            ["cat-file", "-e", f"{head}^{{commit}}"], work, capture_output=True, check=False
        ).returncode or not lane_records.is_ancestor(work, head, published):
            keepable[branch] = head
            retained[branch] = f"未取り込み（先端 {head} が公開先の履歴にない）"
        elif named != head and branch not in settled:
            keepable[branch] = head
            retained[branch] = f"用途の確認が必要（取り込み済み、先端 {head}）"
        else:
            candidates[branch] = head
    if keep:
        pending = {}
        for branch, head in keep:
            if branch in kept and heads[branch] == head:
                continue
            if keepable.get(branch) != head:
                raise ActionableError(
                    Check.DATA.explain(f"保存できる対象と名前・先端が一致しない: {branch}={head}"),
                    next_action="--keepを外して実行し、用途の確認対象か未取り込みのブランチと先端を確かめる",
                )
            relative, content = _decision(repository, base, branch, head)
            pending[relative] = content
        if pending:
            _save(work, notes, pending)
        for branch, _ in keep:
            retained.pop(branch, None)
    return candidates, retained


def _branch_head(value: str) -> tuple[str, str]:
    branch, _, head = value.rpartition("=")
    if not lane_publication._OID.fullmatch(head):
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"<ブランチ>=<完全OID>で指定してください: {value}"))
    return lane_publication._branch_name(branch), head


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script clean-published-branches",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="公開先に入った一時ブランチをoriginから探し、指定したものだけを消す。公開先の作業ツリーで実行する。\n"
        "結果のJSONは、candidatesが消せるブランチと先端、retainedが残したブランチと理由を示す。\n"
        "用途の確認が必要なものは--deleteでも消さない。共有ブランチと`release/`のブランチは結果に出さずに保護する。\n"
        "CIとPRは調べない。消す前に、プロジェクトの手順で、実行中のCIと開いているPRがないことを確かめる。",
        epilog="実行例:\n"
        "  atk run-script clean-published-branches -- --repository <リポジトリの識別子> --branch <公開先>\n"
        "  確かめた後に、同じコマンドへ --delete <ブランチ>=<先端> を足す（値はcandidatesから写す）。\n"
        "終了0は照会・保存・削除（既にないものを含む）の完了、1は失敗を示す。",
    )
    parser.add_argument(
        "--repository",
        required=True,
        type=lane_publication._repository,
        help="公開先リポジトリの識別子（例: github.com/<所有者>/<名前>）",
    )
    parser.add_argument("--branch", required=True, type=lane_publication._branch_name, help="公開先のブランチ")
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--keep",
        action="extend",
        nargs="+",
        default=[],
        type=_branch_head,
        metavar="BRANCH=OID",
        help="用途の確認対象か未取り込みのブランチの名前と完全OIDをprivate-notesに保存し、同じ公開先の照会から外す（複数指定可）",
    )
    action.add_argument(
        "--delete",
        action="extend",
        nargs="+",
        default=[],
        type=_branch_head,
        metavar="BRANCH=OID",
        help="消すブランチと、確かめた先端の完全OID（複数指定可）。先端が変わっていれば消さない",
    )
    args = parser.parse_args(argv)
    work, failed = pathlib.Path.cwd(), []
    try:
        candidates, retained = _temporary(work, args.repository, args.branch, args.keep)
        for branch, head in args.delete:
            ref = f"refs/heads/{branch}"
            try:
                if candidates.get(branch) == head:
                    lane_records.git(work, "push", "--no-follow-tags", f"--force-with-lease={ref}:{head}", "origin", f":{ref}")
                    del candidates[branch]
                elif lane_records.git(work, "ls-remote", "--refs", "origin", ref):
                    now = candidates.get(branch)
                    unknown = f"先端が指定と違う（{now}）" if now else "共有ブランチか、一時ブランチと確かめられない"
                    failed.append(f"- {branch}: {retained.get(branch, unknown)}")
            except _ERRORS as error:
                failed.append(f"- {branch}: 削除の成功を確かめられない: {error}")
    except _ERRORS as error:
        operation = "残すブランチの保存を確認できない" if args.keep else "一時ブランチを確かめられないため、何も消していない"
        report_failure(f"{operation}: {error}", next_action=for_error(error))
        return 1
    if failed:
        report_failure(
            Check.DATA.explain("消せなかった一時ブランチがある:\n" + "\n".join(failed)),
            next_action="--deleteを外して実行し、今の候補と先端を確かめる。候補にあるものだけを指定し直す",
        )
    print(json.dumps({"candidates": candidates, "retained": retained}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
