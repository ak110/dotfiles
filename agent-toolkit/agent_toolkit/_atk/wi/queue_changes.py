"""巡回の開始時集合と現在のWIキューを比べ、新着のAWIと新たに回答されたUWIを求める。

PostToolUseの通知（`_hooks/process_wi_notifications`）が使う。  pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib

from agent_toolkit._atk import config
from agent_toolkit._atk.wi import listing, sections, snapshot, uwi_scan
from agent_toolkit._atk.wi.constants import WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.frontmatter import has_merge_branch, parse_frontmatter


def scan(
    notes: pathlib.Path, sources: dict, notified: set[str]
) -> tuple[dict[str, list[str]], dict[str, tuple[str, list[str]]]]:
    """未通知の変化を、通知の識別子（`<種類>:<ファイル名>`）から`[種類の表示, 対象repo, 項目]`への対応で返す。

    スレッド形式のUWIは、未処理のユーザー投稿ごとに`uwi:<ファイル名>#<投稿ID>`を識別子とし、投稿ごとに1回届ける。

    通知側は種類と対象repoが同じ項目をまとめ、件数を添えて1回だけ種類と対象repoを書く。

    2つ目の戻り値は、投入元の会話（`submitter_session`）を持つ回答済みUWIを、投入元と同じ形の値の組で返す。
    宛先の判定は呼び出し側が行う。  pyfltr: allow-comment
    """
    configured = {(repo.repo_id, repo.branch): repo for repo in config.resolve_configured_repositories()}
    targets = []
    baselines = {}
    pending_at_start: set[str] = set()
    for row in sources.values():
        pair = row["repo"], row["branch"]
        found = configured.get(pair)
        targets.append(found or config.ConfiguredRepository(pair[0], notes, notes, branch=pair[1]))
        baseline = snapshot.read(pathlib.Path(row["path"]), expected_digest=row["digest"])
        baselines[pair] = baseline, {tuple(entry) for entry in row.get("unanswered", ())}
        pending_at_start.update(token for token in row.get("pending_at_start", ()) if isinstance(token, str))
    result: dict[str, list[str]] = {}
    answers: dict[str, tuple[str, list[str]]] = {}
    for scoped in listing.configured_repo_snapshot(notes, tuple(targets)):
        repo = scoped.repository
        baseline, unanswered = baselines[repo.repo_id, repo.branch]
        for path, _target, body, _state, kind in scoped.candidates:
            identity = (repo.repo_id, path.name)
            token = uwi_scan.pending_delivery_key(path.name, body) if kind == WI_TYPE_UWI else None
            key = f"{kind}:{token or path.name}"
            if key in notified or key in result or key in answers:
                continue
            if kind == WI_TYPE_AWI and identity not in baseline:
                frontmatter = (parse_frontmatter(body) or ({}, ""))[0]
                if has_merge_branch(frontmatter):
                    label = "取り込み前のマージ用AWI（統合だけで完了・割当停止対象外）"
                else:
                    label = "処理可能な新着AWI"
            elif (
                kind == WI_TYPE_UWI
                and token is not None
                # スレッド形式は開始時に届け済みとした投稿の鍵だけを除き、後の投稿は基準によらず届ける。  pyfltr: allow-comment
                and (token not in pending_at_start if "#" in token else identity in unanswered or identity not in baseline)
            ):
                label = "新たに回答されたUWI"
            else:
                continue
            title = json.dumps(sections.title(body), ensure_ascii=False)
            line = [label, repo.repo_id, f"{path.name}（{title}）"]
            submitter = (parse_frontmatter(body) or ({}, ""))[0].get("submitter_session") if kind == WI_TYPE_UWI else None
            if isinstance(submitter, str):
                answers[key] = submitter, line
            else:
                result[key] = line
    return result, answers
