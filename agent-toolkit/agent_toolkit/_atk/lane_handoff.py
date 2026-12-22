"""統合先を変えず、検証済みの成果を1本の枝で公開担当に渡す。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import typing

from agent_toolkit._atk import lane_deferred, lane_records, lane_run_merge
from agent_toolkit._atk.help_workflow import REVIEWED_HEAD_RULE
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, sync
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import display_time
from agent_toolkit._git import remote
from agent_toolkit._plan import locations


def _remote_head(tree: pathlib.Path, ref: str) -> str:
    return lane_records.git(tree, "ls-remote", "--refs", "origin", ref).partition("\t")[0]


def _published_base(tree: pathlib.Path, base: str) -> str:
    """取得し直した`origin`の統合先の先端を返す。  pyfltr: allow-comment

    公開を担当しない場所では手元の統合先がホストの更新まで進まず、レーンが合流した公開済みの範囲を成果に数えてしまう。
    """
    lane_records.git(tree, "fetch", "--no-tags", "origin", f"refs/heads/{base}")
    return lane_records.git(tree, "rev-parse", "FETCH_HEAD")


def _verify_commits(tree: pathlib.Path, base: str, head: str, finished: set[str]) -> None:
    traced = lane_deferred.wi_commits(tree, base, head)
    if not finished or traced.keys() != finished:
        raise ValueError(f"完了分とWI trailerが一致しない。未完分を外して再レビューする: {sorted(traced.keys() ^ finished)}")


def _publish(tree: pathlib.Path, ref: str, head: str, text: str) -> str:
    if not _remote_head(tree, ref):
        lane_records.git(tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    if _remote_head(tree, ref) != head:
        raise ValueError("一時枝の先端がレビュー済みのOIDと異なる。上書きせずに由来を確認する")
    verified = merge_verification.check(text, head=head)
    if verified.info is not None:
        raise ValueError(f"一時枝のCI成功が必要: {verified.message}")
    return verified.message


def _completed(record: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    """記録の保存の前に止まった引き渡しが、WIの返却まで終えていたかを返す。

    返却は全件を1つのcommitで行い、公開担当は後で`state`と`merge_branch`を変えるため、本文に残る先端だけで判定する。
    pyfltr: allow-comment
    """
    pending = record["handoff_pending"]
    paths = [entries.entry_path(notes, wi) for wi in pending["finished"]]
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        return all(_head_line(pending["head"]) in p.read_text(encoding="utf-8").splitlines() for p in paths)


def _head_line(head: str) -> str:
    return f"先端: {head}"


def handoff(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, typing.Any]:
    path = lane_records.registered_path(args.record)
    with lane_records.lane_locked(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        tree = pathlib.Path(record["worktree"])
        lane_records.validate_repository(record, tree)
        head = args.reviewed_head
        if (
            lane_records.git(tree, "symbolic-ref", "HEAD") != f"refs/heads/{record['branch']}"
            or lane_records.git(tree, "rev-parse", "HEAD") != head
            or lane_records.git(tree, "status", "--porcelain")
        ):
            raise ValueError(f"登録のレーンの作業ツリーをcleanにし、レビュー済みの先端を指定する。{REVIEWED_HEAD_RULE}")
        current = lane_records.allocation(record)
        names = set(current["lane_wis"]) - set(current["processed_wis"])
        unfinished = set(args.unfinished)
        finished = names - unfinished
        if not unfinished <= names or record.get("integration") or not record["ready"]:
            raise ValueError("統合前の準備済みレーンと、割当内の未完のWIを指定する")
        branch = f"handoff/{record['lane']}-{head}"
        ref = f"refs/heads/{branch}"
        result = {"head": head, "merge_branch": branch, "finished": sorted(finished), "unfinished": sorted(unfinished)}
        base = record["base_branch"]
        published = _published_base(tree, base)
        if previous := record.get("handoff"):
            if previous == result:
                return result
            # 区切って渡すレーンは、割当を替えて同じ枝の続きを渡す。  # pyfltr: allow-comment
            if not lane_records.is_ancestor(tree, previous["head"], published):
                raise ValueError(f"前の引き渡し（{previous['merge_branch']}）が未公開。公開された後に、同じ引数で再実行する")
        notes = locations.private_notes_root()
        if record.get("handoff_pending") == result and _completed(record, notes):
            record["handoff"] = record.pop("handoff_pending")
            lane_records.save(path, record)
            return result
        lane_records.require_integrable_leases(record, callers)
        _verify_commits(tree, published, head, finished)
        report = args.result.read_text(encoding="utf-8").strip()
        if not report:
            raise ValueError("検証とレビューの結果を指定する")
        target = remote.resolve_repo_identifier(str(tree))
        if not target:
            raise ValueError("originから対象リポジトリを確定できない")
        paths = {wi: entries.entry_path(notes, wi) for wi in sorted(names)}
        with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
            texts = {wi: p.read_text(encoding="utf-8") for wi, p in paths.items()}
        rows = {wi: frontmatter.parse_frontmatter(text) or ({}, "") for wi, text in texts.items()}
        checks: dict[str, str] = {}
        for wi, (data, body) in rows.items():
            if (
                data.get("state") != "processing"
                or data.get("target_repo") != target
                or data.get("type") != "awi"
                or "merge_branch" in data
            ):
                raise ValueError(f"同じリポジトリで処理中の通常AWIだけを渡せる: {wi}")
            if wi in finished:
                text = frontmatter.serialize_frontmatter({**data, "merge_branch": branch}, body)
                lane_run_merge.preflight(f"{text}\n\n{report}\n", tree, base)
                inputs = merge_verification.merge_input(text)
                assert inputs is not None
                _, _, local, workflow = merge_verification.validate_input(inputs)
                if local is not None:
                    raise ValueError("一括引き渡しではローカル検証でCIを代替できない")
                checks[workflow] = text
        lane_records.git(tree, "check-ref-format", ref)
        record["handoff_pending"] = result
        lane_records.save(path, record)
        ci = "、".join(_publish(tree, ref, head, text) for text in checks.values())
        now = datetime.datetime.now().astimezone()
        timestamp = display_time.format_display_time_with_offset(now.replace(microsecond=0))
        section = f"## 実装と検証の結果（{timestamp}）\n\n{report}\n\n{_head_line(head)}\nCI: {ci}\n"

        def unchanged() -> bool:
            return _remote_head(tree, ref) == head and all(
                p.read_text(encoding="utf-8") == texts[wi] for wi, p in paths.items()
            )

        with sync.local_save(False):
            transition_entries(
                notes,
                action="return-to-inbox",
                filenames=sorted(names),
                now=now,
                actor_is_agent=True,
                target_repo=target,
                validate_start=unchanged,
                handoff={wi: (branch, section) for wi in finished},
            )
        record["handoff"] = record.pop("handoff_pending")
        lane_records.save(path, record)
        return result
