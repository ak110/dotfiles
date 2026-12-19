import datetime
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from agent_toolkit._atk import config_settings, outcome
from agent_toolkit._atk.wi import add, alerts, entries, github_submission, model_price_alerts
from agent_toolkit._atk.wi.constants import QUESTION_TYPE_REPORT, WI_STATES, WI_TYPE_UWI
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.public_terms import Content, find_matches

_REPOS = ("dotfiles", "pyfltr", "pytilpack", "GLATasks", "lc", "gv", ".github")
_GUIDE = "https://docs.github.com/en/communities/moderating-comments-and-conversations/tracking-changes-in-a-comment"
type Row = dict[str, Any]


def _posts(repo: str) -> Iterator[tuple[str, Row]]:
    root = f"repos/{repo}"
    for issue in github_submission._github_rows(f"{root}/issues?state=all&per_page=100"):
        number = int(issue["number"])
        yield f"issues/{number}", issue
        if "pull_request" in issue:
            for review in github_submission._github_rows(f"{root}/pulls/{number}/reviews?per_page=100"):
                yield f"pulls/{number}/reviews/{int(review['id'])}", review
    for kind in ("issues/comments", "pulls/comments", "releases"):
        for row in github_submission._github_rows(f"{root}/{kind}?per_page=100"):
            if not row.get("draft"):
                yield f"{kind}/{int(row['id'])}", row


def _fields(row: Row) -> list[Content]:
    return [Content(key, row[key]) for key in ("title", "name", "body") if isinstance(row.get(key), str)]


def scan(
    repo: str,
    terms: tuple[str, ...],
    previous: dict[str, str],
    notify: Callable[[str], None],
    *,
    authors: frozenset[str] = frozenset(),
    repair: Callable[[str, Row, dict[str, str]], Row] | None = None,
) -> dict[str, str]:
    # レビューには更新時刻のない応答もある。全ページで世代を比べ、未処理の版だけを照合する。  pyfltr: allow-comment
    current: dict[str, str] = {}
    for key, row in _posts(repo):
        fields = _fields(row)
        actor = (row.get("user") or row.get("author") or {}).get("login")
        version = json.dumps([row.get("updated_at"), actor, fields, terms], ensure_ascii=False)
        current[key] = hashlib.sha256(version.encode()).hexdigest()
        if previous.get(key) == current[key]:
            continue
        matches = find_matches(fields, terms)
        if not matches:
            continue
        location = f"https://api.github.com/repos/{repo}/{key}"
        fixed = False
        if repair is not None and actor in authors:
            updates = {}
            for field in fields:
                if any(m.location == field.location for m in matches):
                    updates[field.location] = _redact(field.text, terms)
            after = repair(key, row, updates)
            if any(after.get(k) != v for k, v in updates.items()) or find_matches(_fields(after), terms):
                raise ValueError("修正後も照合対象の語が残っています")
            fixed = True
        status = "修正済み" if fixed else "未変更。投稿を確認してください"
        receipt = hashlib.sha256(f"{location}:{current[key]}".encode()).hexdigest()
        notify(
            f"# 報告: 公開投稿に非公開の語があります（{status}）\n\n場所: {location}\n\n"
            "コメントの著者か書込権限者は、editedで対象版を選びOptions → Delete revision from history → OKで"
            f"変更内容を削除できます。編集者と時刻は残ります。コメント以外は個別に確認してください。\n{_GUIDE}\n"
            f"\n<!-- public-post:{receipt} -->"
        )
    return current


def _redact(text: str, terms: tuple[str, ...]) -> str:
    folded = text.casefold()
    hidden = set()
    for term in terms:
        pattern = term.casefold()
        start = folded.find(pattern)
        while start >= 0:
            hidden.update(range(start, start + len(pattern)))
            start = folded.find(pattern, start + 1)
    offset = 0
    result = []
    for char in text:
        end = offset + len(char.casefold())
        result.append("＊" if any(i in hidden for i in range(offset, end)) else char)
        offset = end
    return "".join(result)


def check(private_notes: Path, now: datetime.datetime) -> bool:
    terms = config_settings.saved_private_terms()
    if not terms:
        outcome.report_success("非公開の語の一覧が空か読めないため、公開投稿を照合していません。")
        return True
    if model_price_alerts.DOTFILES_REPO not in config_settings.repository_settings(check_paths=False):
        return True
    success = True
    for name in _REPOS:
        repo = f"ak110/{name}"

        # 状態保存前に止まっても、先に保存された報告を再登録しない。  pyfltr: allow-comment
        receipts: set[str] | None = None

        def notify(text: str, repo_id: str = f"github.com/{repo}") -> None:
            nonlocal receipts
            if receipts is None:
                receipts = {
                    key
                    for _, _, body, _, _ in entries.iter_entries(private_notes, WI_STATES, repo_id, WI_TYPE_UWI)
                    for key in re.findall(r"<!-- public-post:[a-f0-9]{64} -->", body)
                }
            if text.splitlines()[-1] in receipts:
                return
            add.add_entries(
                private_notes,
                messages=[text],
                target_repo=repo_id,
                source="public-post",
                now=now,
                entry_type=WI_TYPE_UWI,
                question_type=QUESTION_TYPE_REPORT,
            )

        try:
            try:
                private = github_submission._github_api(f"repos/{repo}").get("private") is True
            except alerts.AlertCollectError, OSError, ValueError, subprocess.SubprocessError:
                private = False
            if private:
                continue
            path = state_paths.state_dir() / "public-posts" / f"{name}.json"
            previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if not isinstance(previous, dict):
                previous = {}
            current = scan(repo, terms, previous, notify)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps(current))
        except alerts.AlertCollectError, OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError:
            success = False
            outcome.report_failure(
                f"{repo}の公開投稿を照合できません", next_action="認証と保存先を確認してください。次回に再照合します。"
            )
    return success
