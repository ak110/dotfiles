import dataclasses
import datetime
import json
import logging
import subprocess
from collections import defaultdict
from pathlib import Path

from agent_toolkit._atk import detached_commit, git_sync
from agent_toolkit._atk.wi import archive, background_sync, filters, sync, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED, WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import EntryText
from agent_toolkit._common import wi_archive, wi_layout
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import Record
from agent_toolkit._git import command as git

START_AT = datetime.datetime(2027, 1, 3, tzinfo=datetime.UTC)
logger = logging.getLogger(__name__)


def _tree(notes: Path, commit: str) -> dict[str, str]:
    rows = git.output(["ls-tree", "-r", commit], notes)
    result = {}
    for row in rows.splitlines():
        fields, _, path = row.partition("\t")
        if fields.startswith("100644 blob "):
            result[path] = fields.split()[-1]
    return result


def _dirty(notes: Path) -> set[str]:
    output = git.run(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"],
        notes,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    return {row[3:] for row in output.split("\0") if row}


def _shared(notes: Path) -> str | None:
    sync.ensure_mutation_allowed(notes)
    head = git.output(["rev-parse", "HEAD"], notes)
    if head != git.output(["rev-parse", "@{upstream}"], notes):
        return None
    return head


@dataclasses.dataclass(frozen=True)
class _History:
    cutoff: datetime.datetime
    previous: str
    historical: dict[str, str]


def _candidate(notes: Path, path: str, head: str, blob: str, history: _History) -> tuple[Record, str] | None:
    try:
        text = EntryText((notes / path).read_text(encoding="utf-8"))
    except FileNotFoundError, UnicodeDecodeError:
        return None
    if text.parsed is None:
        return None
    metadata, _ = text.parsed
    kind = wi_layout.normalized_wi_type(metadata.get("type"))
    state = metadata.get("state")
    if not kind or state not in (WI_STATE_ADOPTED, WI_STATE_REJECTED) or not metadata.get("target_repo"):
        return None
    # 未確認の返事は判断待ちに出し続けるため、確認まで現物を残す。  pyfltr: allow-comment
    if uwi_thread.has_unconfirmed_reply(metadata):
        return None
    closed = filters.closed_timestamp(text, state, kind)
    if closed is None:
        if history.historical.get(path) != blob:
            return None
    elif closed > history.cutoff:
        return None
    record = Record(
        path,
        head,
        blob,
        {**metadata, "type": kind},
        kind == WI_TYPE_UWI and uwi_scan.is_uwi_answered(text),
        closed.isoformat() if closed else None,
        "処理日時" if closed else f"同じパスと内容: {history.previous}",
    )
    try:
        wi_archive.encode({Path(path).name: record})
    except ValueError, TypeError:
        return None
    return record, text


def _publish(notes: Path, head: str, month: str, additions: dict[str, Record]) -> str | None:
    ledger = wi_archive.ledger_path(notes, month).relative_to(notes).as_posix()
    with git_sync.repo_lock(notes):
        if _shared(notes) != head or ledger in _dirty(notes):
            return None
        existing = {k: v for k, v in wi_archive.records(notes).items() if k.startswith(month)}
        if additions.keys() & existing.keys():
            raise ValueError(f"退避台帳と現物に同じWIがあります: {month}")
        # 作業中のindexもHEADも動かさず、送信できた分だけ通常の裏同期で取り込む。  # pyfltr: allow-comment
        changes = {item.path: None for item in additions.values()} | {ledger: wi_archive.encode(existing | additions)}
        commit = detached_commit.create(notes, head, changes, f"完了WIを退避: {ledger}（{len(additions)}件）")
        if _shared(notes) != head or changes.keys() & _dirty(notes):
            return None
        # 同じcloneで確認と送信の間に再開が確定するのを防ぐ。別cloneの先着時は送り直さない。  # pyfltr: allow-comment
        try:
            detached_commit.send(notes, commit, detached_commit.upstream(notes))
        except subprocess.CalledProcessError:
            logger.warning("完了WIの退避を送信できませんでした。次の同期後に判定し直します: %s", month)
            commit = None
    return commit if background_sync.run(notes) else None


def _previous_before_cutoff(notes: Path, head: str, cutoff: datetime.datetime) -> str | None:
    previous = git.output(["rev-list", "--first-parent", "-1", f"--before={cutoff.isoformat()}", head], notes)
    if not previous and archive.is_shallow(notes):
        if not archive.unshallow(notes):
            raise ActionableError(
                "浅い複製のprivate-notesで退避判定に必要な履歴を取得できません",
                next_action=archive.UNSHALLOW_NEXT_ACTION,
            )
        if _shared(notes) != head:
            return None
        previous = git.output(["rev-list", "--first-parent", "-1", f"--before={cutoff.isoformat()}", head], notes)
    return previous


def run(notes: Path, now: datetime.datetime) -> bool:
    if now < START_AT:
        return True
    cutoff = now - datetime.timedelta(days=30)
    with git_sync.repo_lock(notes):
        head = _shared(notes)
        if not head:
            return False
        previous = _previous_before_cutoff(notes, head, cutoff)
        if previous is None:
            return False
        tree = _tree(notes, head)
        dirty = _dirty(notes)
        history = _History(cutoff, previous, _tree(notes, previous) if previous else {})
    months: dict[str, list[str]] = defaultdict(list)
    for path in tree:
        name = Path(path).name
        if wi_layout.DATED_NAME.fullmatch(name) and path == f"{name[:4]}/{name[4:6]}/{name}" and path not in dirty:
            months[name[:6]].append(path)
    for month, paths in sorted(months.items()):
        additions = {}
        texts = {}
        for path in paths:
            candidate = _candidate(notes, path, head, tree[path], history)
            if candidate:
                name = Path(path).name
                additions[name], texts[name] = candidate
        if not additions:
            continue
        if archive.bodies(notes, additions) != texts:
            return False
        sent = _publish(notes, head, month, additions)
        if not sent:
            return False
        head = sent
    return True


def _record_path(notes: Path) -> Path:
    return background_sync._files(notes)[0].with_suffix(".archive")


def _last_attempt(notes: Path) -> dict:
    """終えたか失敗した最後の退避の日付（UTC）と失敗の理由を返す。なければ空。  pyfltr: allow-comment"""
    try:
        return json.loads(_record_path(notes).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}


def due(notes: Path) -> bool:
    now = datetime.datetime.now(datetime.UTC)
    return now >= START_AT and _last_attempt(notes).get("day") != now.date().isoformat()


def failure_today(notes: Path) -> str | None:
    attempt = _last_attempt(notes)
    today = datetime.datetime.now(datetime.UTC).date()
    return attempt.get("reason") if attempt.get("day") == today.isoformat() else None


def run_recorded(notes: Path) -> None:
    """退避して結果を記録する。同期と重なって終えられなければ記録せず、次の同期でやり直させる。  pyfltr: allow-comment"""
    now = datetime.datetime.now(datetime.UTC)
    reason = None
    try:
        if not run(notes, now):
            return
    except Exception as error:  # noqa: BLE001  # 退避の失敗は同期の成否と分ける
        reason = f"{type(error).__name__}: {error}"
    atomic_write(_record_path(notes), json.dumps({"day": now.date().isoformat(), "reason": reason}, ensure_ascii=False))
