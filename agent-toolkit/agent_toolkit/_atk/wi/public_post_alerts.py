import contextlib
import datetime
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

from agent_toolkit._atk import config_settings, outcome
from agent_toolkit._atk.wi import add, alerts, entries, github_submission, model_price_alerts
from agent_toolkit._atk.wi.constants import QUESTION_TYPE_REPORT, WI_STATES, WI_TYPE_UWI
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.public_terms import Content, find_matches

_REPOS = ("dotfiles", "pyfltr", "pytilpack", "GLATasks", "lc", "gv", ".github")
_GUIDE = "https://docs.github.com/en/communities/moderating-comments-and-conversations/tracking-changes-in-a-comment"
_DIAGNOSTIC_CHARS = 1000
_REVIEWS_QUERY = """query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        reviews(first: 100) { pageInfo { hasNextPage } nodes { fullDatabaseId body author { login } } }
      }
    }
  }
}"""
type Row = dict[str, Any]


@contextlib.contextmanager
def _fetching(source: str) -> Generator[None]:
    try:
        yield
    except Exception as error:
        error.add_note(f"取得先: {source}")
        raise


def _rows(endpoint: str) -> list[Row]:
    with _fetching(endpoint):
        return list(github_submission._github_rows(endpoint))


def _review_pages(repo: str) -> list[Any]:
    owner, name = repo.split("/")
    command = ["gh", "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp"]
    command += ["-f", f"query={_REVIEWS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
    return alerts.run_alert_json_command(
        command, timeout=alerts.GH_SUBPROCESS_TIMEOUT, operation="gh api graphql（PRのレビュー）"
    )


def _reviews(repo: str) -> list[tuple[str, Row]]:
    """全PRのレビューを返す。PRごとに取得すると要求が数百回になり、GitHubの一時的な失敗に毎回当たる。  pyfltr: allow-comment"""
    found: list[tuple[str, Row]] = []
    with _fetching(f"graphql repository({repo}).pullRequests.reviews"):
        pulls = [pull for page in _review_pages(repo) for pull in page["data"]["repository"]["pullRequests"]["nodes"]]
        for pull in pulls:
            prefix = f"pulls/{int(pull['number'])}/reviews"
            if pull["reviews"]["pageInfo"]["hasNextPage"]:
                rows = _rows(f"repos/{repo}/{prefix}?per_page=100")
            else:
                rows = [
                    {"id": row["fullDatabaseId"], "body": row["body"], "user": row["author"]}
                    for row in pull["reviews"]["nodes"]
                ]
            found.extend((f"{prefix}/{int(row['id'])}", row) for row in rows)
    return found


def _posts(repo: str) -> Iterator[tuple[str, Row]]:
    root = f"repos/{repo}"
    issues = _rows(f"{root}/issues?state=all&per_page=100")
    for issue in issues:
        yield f"issues/{int(issue['number'])}", issue
    if any("pull_request" in issue for issue in issues):
        yield from _reviews(repo)
    for kind in ("issues/comments", "pulls/comments", "releases"):
        for row in _rows(f"{root}/{kind}?per_page=100"):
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


def _diagnosis(error: Exception, terms: tuple[str, ...]) -> str:
    """応答の抜粋を含み得るため、型を問わず、伏せてから切り詰める。  pyfltr: allow-comment"""
    text = " ".join(f"{' '.join(getattr(error, '__notes__', ()))} {type(error).__name__}: {error}".split())
    safe = _redact(redact_secrets(text), terms)
    return safe if len(safe) <= _DIAGNOSTIC_CHARS else f"{safe[:_DIAGNOSTIC_CHARS]}…"


def check(private_notes: Path, now: datetime.datetime) -> bool:
    try:
        terms = config_settings.load_private_terms()
    except (OSError, ValueError) as error:
        outcome.report_failure(
            f"非公開の語の一覧を読めないため、公開投稿を照合できません: {redact_secrets(str(error))}",
            next_action="共有設定と端末の設定を読めるようにしてください。次回に再照合します。",
        )
        return False
    if not terms:
        outcome.report_success("公開投稿の照合: 対象外（非公開の語の一覧が空）")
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
        except Exception as error:  # noqa: BLE001 -- 想定外の例外も伏せて示し、ほかのリポジトリを照合する
            success = False
            outcome.report_failure(
                f"{repo}の公開投稿を照合できません: {_diagnosis(error, terms)}",
                next_action="GitHubの一時的な失敗（HTTP 5xx・接続の失敗・タイムアウト）なら操作は不要です。次回に再照合します。"
                "ほかの失敗が続く場合は、`gh auth status`、表示した取得先、保存先の書き込み権限を確かめてください。",
            )
    return success
