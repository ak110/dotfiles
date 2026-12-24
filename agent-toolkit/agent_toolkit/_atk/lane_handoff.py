"""統合先を変えず、検証済みの成果を1本の枝で公開担当に渡す。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
import time
import typing
from collections.abc import Iterable

from agent_toolkit._atk import (
    lane_deferred,
    lane_merge_preflight,
    lane_merge_queue,
    lane_records,
    merge_queue_settings,
    outcome,
)
from agent_toolkit._atk.help_workflow import REVIEWED_HEAD_RULE
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, sync
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import display_time
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote
from agent_toolkit._plan import locations

_POLL_SECONDS = 20.0
_CI_SECONDS = 1800.0
_REGISTRATION_SECONDS = 300.0
_FETCH_FAILURES = 3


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


def _publish(tree: pathlib.Path, ref: str, head: str, texts: Iterable[str], queue: merge_queue_settings.Settings | None) -> str:
    """一時枝を送り、検証の合格を示す文を返す。  pyfltr: allow-comment

    列を使うリポジトリでは、列の担当と同じ検証コマンドで先端を確かめ、合格してから枝を送る。
    """
    if queue is not None:
        lane_merge_queue.verify(tree, queue.verification, head)
        _send(tree, ref, head)
        return f"検証コマンドに合格: {' '.join(queue.verification)}"
    results = []
    for text in texts:
        _send(tree, ref, head)
        verified = _wait_ci(text, ref, head)
        if verified.info is not None:
            raise ActionableError(f"一時枝のCI成功が必要: {verified.message}", next_action=_unconfirmed_ci_action(ref))
        results.append(verified.message)
    return "、".join(results)


def _send(tree: pathlib.Path, ref: str, head: str) -> None:
    if not _remote_head(tree, ref):
        lane_records.git(tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    if _remote_head(tree, ref) != head:
        raise ValueError("一時枝の先端がレビュー済みのOIDと異なる。上書きせずに由来を確認する")


def _unconfirmed_ci_action(ref: str) -> str:
    return (
        f"{ref}で動いたCIの実行とCIの定義を、上の理由と照らして確かめ、直せたら同じ引数で再実行する。"
        "一時枝でCIを動かせないリポジトリでは引き渡せないため、blockedを報告して返事を待つ"
    )


def _wait_ci(text: str, ref: str, head: str) -> merge_verification.Verification:
    """pushしたCIが終わるまで待つ。途中で止められても、同じ引数の再実行が続きを待つ。  pyfltr: allow-comment"""
    started = time.monotonic()
    fetch_failures = 0
    announced = False
    while True:
        try:
            return merge_verification.check(text, head=head)
        except ActionableError as error:
            elapsed = time.monotonic() - started
            fetch_failures = fetch_failures + 1 if isinstance(error.__cause__, RunListError) else 0
            if isinstance(error, merge_verification.PendingCiError):
                if not error.registered and elapsed >= _REGISTRATION_SECONDS:
                    raise ActionableError(
                        f"一時枝のCIが始まらない: {error}",
                        next_action=f"CIの定義が{ref}へのpushで動くかと、CIサービスの障害を確かめ、同じ引数で再実行する",
                    ) from error
                if elapsed >= _CI_SECONDS:
                    raise ActionableError(
                        f"一時枝のCIが時間内に終わらない: {error}",
                        next_action="同じ引数で再実行すると、pushを繰り返さずに続きを待つ",
                    ) from error
            elif not 0 < fetch_failures < _FETCH_FAILURES:
                if fetch_failures:
                    next_action = "通信とCIサービスの認証（ghかglab）を直し、同じ引数で再実行する。pushを繰り返さずに続きを待つ"
                elif isinstance(error, merge_verification.FailedCiError):
                    next_action = (
                        "失敗したジョブのログを読み、変更が原因なら直してcommitし、必要な実行レビューを受けて新しい先端で実行する。"
                        "通信やCIサービスの一時的な失敗なら、失敗したジョブを再実行してから同じ引数で実行する"
                    )
                else:
                    next_action = _unconfirmed_ci_action(ref)
                raise ActionableError(f"一時枝のCIの成功を確認できない: {error}", next_action=next_action) from error
        if not announced:
            announced = True
            print(
                f"{outcome.INFO_PREFIX}一時枝をpushした。CIの完了を最長{_CI_SECONDS / 60:.0f}分待つ。"
                "途中で切れたら同じ引数で再実行すると続きを待つ",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(_POLL_SECONDS)


def _completed(record: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    """記録の保存の前に止まった引き渡しが、WIの返却まで終えていたかを返す。

    返却は全件を1つのcommitで行い、公開担当は後で`state`と`merge_branch`を変えるため、本文に残る先端だけで判定する。
    pyfltr: allow-comment
    """
    pending = record["handoff_pending"]
    paths = [entries.entry_path(notes, wi) for wi in pending["finished"]]
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        return all(_head_line(pending["head"]) in p.read_text(encoding="utf-8").splitlines() for p in paths)


def _was_returned(previous: dict[str, typing.Any], notes: pathlib.Path) -> bool:
    """前に渡した変更が、列から担当へ戻されていれば、待たずに渡し直せる。  pyfltr: allow-comment"""
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        texts = [entries.entry_path(notes, wi).read_text(encoding="utf-8") for wi in previous["finished"]]
    return any(lane_merge_queue.was_returned(text, previous["merge_branch"], previous["head"]) for text in texts)


def _settled(names: set[str], record: dict[str, typing.Any], head: str, notes: pathlib.Path) -> set[str]:
    """渡す前に採用か不採用で終えたWIを返す。渡した後に公開担当が終えたWIは含めない。  pyfltr: allow-comment"""
    handed = {
        wi
        for value in (record.get("handoff"), record.get("handoff_pending"))
        if value is not None and value["head"] == head
        for wi in value["finished"]
    }
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        texts = {wi: entries.entry_path(notes, wi).read_text(encoding="utf-8") for wi in names - handed}
    return {
        wi
        for wi, text in texts.items()
        if (frontmatter.parse_frontmatter(text) or ({}, ""))[0]["state"] not in WI_ACTIVE_STATES
    }


def _head_line(head: str) -> str:
    return f"先端: {head}"


def handoff(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, typing.Any]:
    path = lane_records.registered_path(args.record)
    with lane_records.lane_locked(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        tree = lane_records.require_worktree(record)
        lane_records.validate_repository(record, tree)
        head = args.reviewed_head
        if (
            lane_records.git(tree, "symbolic-ref", "HEAD") != f"refs/heads/{record['branch']}"
            or lane_records.git(tree, "rev-parse", "HEAD") != head
            or lane_records.git(tree, "status", "--porcelain")
        ):
            raise ValueError(f"登録のレーンの作業ツリーをcleanにし、レビュー済みの先端を指定する。{REVIEWED_HEAD_RULE}")
        phase = (record.get("integration") or {}).get("phase", "finalized")
        if phase not in {"prepared", "finalized"} or not record["ready"]:
            raise ValueError("統合の途中でない、準備済みのレーンを指定する")
        notes = locations.private_notes_root()
        remaining = set(lane_records.allocation(record)["remaining_wis"])
        settled = _settled(remaining, record, head, notes)
        names = remaining - settled
        unfinished = set(args.unfinished)
        finished = names - unfinished
        if not unfinished <= names:
            raise ValueError("未完のWIには、割当内の終えていないWIを指定する")
        branch = f"handoff/{record['lane']}-{head}"
        ref = f"refs/heads/{branch}"
        result = {"head": head, "merge_branch": branch, "finished": sorted(finished), "unfinished": sorted(unfinished)}
        base = record["base_branch"]
        published = _published_base(tree, base)
        if (previous := record.get("handoff")) and not _was_returned(previous, notes):
            if previous == result:
                return result
            # 区切って渡すレーンは、割当を替えて同じ枝の続きを渡す。  # pyfltr: allow-comment
            if not lane_records.is_ancestor(tree, previous["head"], published):
                raise ValueError(f"前の引き渡し（{previous['merge_branch']}）が未公開。公開された後に、同じ引数で再実行する")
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
                lane_merge_preflight.preflight(f"{text}\n\n{report}\n", tree, base)
                inputs = merge_verification.merge_input(text)
                assert inputs is not None
                _, _, local, workflow = merge_verification.validate_input(inputs)
                if local is not None:
                    raise ValueError("一括引き渡しではローカル検証でCIを代替できない")
                checks[workflow] = text
        lane_records.git(tree, "check-ref-format", ref)
        record["handoff_pending"] = result
        record["treatments"] = record.get("treatments", {}) | dict.fromkeys(settled, "done")
        if phase == "prepared":
            del record["integration"]
        lane_records.save(path, record)
        ci = _publish(tree, ref, head, checks.values(), lane_merge_queue.settings(tree, published))
        now = datetime.datetime.now().astimezone()
        timestamp = display_time.format_display_time_with_offset(now.replace(microsecond=0))
        section = f"## 実装と検証の結果（{timestamp}）\n\n{report}\n\n{_head_line(head)}\nCI: {ci}\n"

        def unchanged() -> bool:
            if _remote_head(tree, ref) != head:
                raise ActionableError(
                    f"CIを待つ間に一時枝の先端が変わった: {branch}",
                    next_action="上書きせずに、誰が変えたかを確かめる。先端を戻せたら同じ引数で再実行する",
                )
            if changed := [wi for wi, p in paths.items() if p.read_text(encoding="utf-8") != texts[wi]]:
                raise ActionableError(
                    f"CIを待つ間にWIの内容が変わったため、まだ引き渡していない: {', '.join(changed)}",
                    next_action="atk wi showで変わった内容を読み、成果を変えずに済むなら同じ引数で再実行する。"
                    "pushとCIの待ちは繰り返さない",
                )
            return True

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
