"""共有先と分かれた手元のコミットを、共有先の上へ載せ直したコミットを作る。作業ツリーは変えない。

共通の祖先・共有先・手元の3つのバージョンをWIごとに1回だけ比べる。
`git rebase`は使わない。変更がGitの行の競合にならずに重なると、読まれていない追記が採用済みになり、
競合すれば、1件のWIのためにリポジトリ全体が途中で止まるためである。
履歴は直線のまま保つ（`process-loop/marks`の印の順序は、最初に共有先へ届いた順で決まる）。
設計は`docs/development/design-wi.md`「同期の合成」にある。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import pathlib
import re

from agent_toolkit._atk import config_settings, config_shared_merge, detached_commit, git_sync_diagnostics, outcome
from agent_toolkit._atk.detached_commit import Blob
from agent_toolkit._atk.wi import archive_merge, conflict_copy, entry_merge, frontmatter
from agent_toolkit._atk.wi.constants import HISTORY_NAME
from agent_toolkit._git import command as git

type _Changes = dict[str, tuple[Blob | None, Blob | None]]
type _Tree = dict[str, bytes | Blob | None]

_ENTRY = re.compile(r"\d{4}/\d{2}/(?P<stem>[^/]+)\.md", re.DOTALL)
_ATTACHMENT = re.compile(r"attachments/(?P<stem>[^/]+)/(?P<name>[^/]+)", re.DOTALL)
OTHER_COPIES = "conflicts"
OTHER_COPIES_ACTION = (
    f"`{OTHER_COPIES}/<ID>/`の下の写しと、同じ名前の元のファイルを比べ、要る内容を元のファイルへ移して写しを消し、"
    "`atk wi commit`を実行してください"
)
RESTORED_ACTION = "残した内容を読み、不要ならもう一度削除してください"
_FILE = "100644"
_SETTINGS = config_settings.SHARED_SETTINGS_FILENAME


def warn_pending_copies(notes: pathlib.Path, *, include_wi: bool) -> None:
    folder = notes / OTHER_COPIES
    if copies := sorted(path.relative_to(notes).as_posix() for path in folder.rglob("*") if path.is_file()):
        outcome.report_warning(
            f"別の場所での変更と重なったファイルの、使わなかったバージョンが残っている: {'、'.join(copies)}",
            next_action=OTHER_COPIES_ACTION,
        )
    if include_wi:
        stems = {path.parent.name for path in (notes / "attachments").glob("*/conflict-*") if path.is_file()}
        for stem in sorted(stems):
            conflict_copy.warn_pending(notes, f"{stem}.md")


@dataclasses.dataclass
class Replayed:
    head: str
    copies: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    displaced: dict[str, str] = dataclasses.field(default_factory=dict)
    others: list[str] = dataclasses.field(default_factory=list)
    restored: list[str] = dataclasses.field(default_factory=list)
    kept_settings: list[str] = dataclasses.field(default_factory=list)

    def report(self) -> None:
        if self.kept_settings:
            config_shared_merge.report_kept(self.kept_settings)
        for filename, copies in self.copies.items():
            outcome.report_warning(
                f"{filename}は別の場所での変更と重なったため、片方のバージョンを添付に残した: {'、'.join(copies)}。"
                "ほかのWIの同期は続けた",
                next_action=conflict_copy.next_action(filename, copies),
            )
        if self.restored:
            outcome.report_warning(
                f"削除と、別の場所での変更が重なったため、変更されたバージョンを残した: {'、'.join(self.restored)}",
                next_action=RESTORED_ACTION,
            )
        if self.others:
            outcome.report_warning(
                "別の場所での変更と重なったため、共有先のバージョンを使い、"
                f"手元のバージョンを写しに残した: {'、'.join(self.others)}",
                next_action=OTHER_COPIES_ACTION,
            )


def replay(notes: pathlib.Path) -> Replayed:
    upstream, local = git.output(["rev-parse", "@{u}", "HEAD"], notes).splitlines()
    base = git.query(["merge-base", upstream, local], notes, absent=(1,))
    if base is None:
        raise git_sync_diagnostics.unrelated_histories(notes)
    base = base.strip()
    commits = git.output(["rev-list", "--reverse", "--first-parent", f"{base}..{local}"], notes).splitlines()
    theirs = _changes(notes, base, upstream)
    settings_base = _migrated_settings(notes, commits[0])
    result = Replayed(upstream)
    previous = git.output(["rev-parse", f"{base}^{{tree}}"], notes)
    for commit in commits:
        merge = _Merge(notes, (base, upstream, commit), theirs, settings_base, result if commit == local else None)
        shown = git.output(["log", "-1", "--format=%T%x00%an%x00%ae%x00%aI%x00%B", commit], notes)
        tree, name, email, date, message = shown.split("\0", 4)
        result.head = detached_commit.create(
            notes,
            result.head,
            merge.tree(),
            message.rstrip("\n") + "\n",
            base=upstream,
            author={
                "GIT_AUTHOR_NAME": name,
                "GIT_AUTHOR_EMAIL": email,
                "GIT_AUTHOR_DATE": date,
                "GIT_COMMITTER_DATE": _replayed_at(date),
            },
            keep_empty=tree == previous,
        )
        previous = tree
    return result


def _replayed_at(authored: str) -> str:
    """作成と同じ秒に載せ直しても、必ず作成より後の時刻にする。
    `wi/mutations/unread_appends.py`が、2つの時刻の差で載せ直したコミットを見分けるためである。
    pyfltr: allow-comment(判断の理由)
    """
    after = datetime.datetime.fromisoformat(authored) + datetime.timedelta(seconds=1)
    return max(datetime.datetime.now(datetime.UTC).astimezone(), after).isoformat(timespec="seconds")


def _changes(notes: pathlib.Path, old: str, new: str) -> _Changes:
    raw = git.run(["diff-tree", "-r", "-z", "--no-renames", "--raw", old, new], notes, check=True, capture_output=True).stdout
    fields = raw.decode("utf-8", errors="surrogateescape").split("\0")
    result: _Changes = {}
    for header, path in zip(fields[::2], fields[1::2], strict=False):
        old_mode, new_mode, old_oid, new_oid, _status = header.removeprefix(":").split()
        result[path] = _blob(old_mode, old_oid), _blob(new_mode, new_oid)
    return result


def _blob(mode: str, oid: str) -> Blob | None:
    return None if mode == "000000" else Blob(mode, oid)


def _migrated_settings(notes: pathlib.Path, first: str) -> Blob | None:
    """各端末は、共有設定がない時に自分の設定から作る。先に届いた端末の設定を正とするため、作った時点の内容を基点にする。
    pyfltr: allow-comment(判断の理由)
    """
    if git.output(["log", "-1", "--format=%s", first], notes) != config_settings.SHARED_SETTINGS_MIGRATION_MESSAGE:
        return None
    return _changes(notes, f"{first}^", first).get(_SETTINGS, (None, None))[1]


class _Merge:
    """`report`がない途中のコミットでは、合成できないWIを共有先のバージョンのままにし、最後のコミットで決める。
    途中のバージョンを載せると、本文の変更だけが写しへ移り、後の「採用」だけが共有先の本文に付くことがある。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self,
        notes: pathlib.Path,
        revisions: tuple[str, str, str],
        theirs: _Changes,
        settings_base: Blob | None,
        report: Replayed | None,
    ) -> None:
        self._notes = notes
        self._revisions = revisions
        self._theirs = theirs
        self._mine = _changes(notes, revisions[0], revisions[2])
        self._settings_base = settings_base
        self._report = report
        self._added = [_attached(changes) for changes in (theirs, self._mine)]
        self._result: _Tree = {}

    def tree(self) -> _Tree:
        months = self._archived_months()
        for path, (_, blob) in self._mine.items():
            if _ENTRY.fullmatch(path) or archive_merge.month_of(path) in months:
                continue
            if path not in self._theirs:
                self._result[path] = blob
            elif blob != self._theirs[path][1]:
                self._overlapping(path)
        for path in self._theirs.keys() | self._mine.keys():
            if _ENTRY.fullmatch(path) and archive_merge.month_of(path) not in months:
                old, upstream, local = (None if blob is None else blob.oid for blob in self._versions(path))
                if (kept := self._entry(path, old, upstream, local)) != upstream:
                    self._result[path] = _file(kept)
        for month in sorted(months):
            entries, ledger = archive_merge.merge_month(self._notes, month, self._revisions, self._entry)
            self._result.update({path: _file(kept) for path, kept in entries.items()})
            if ledger is not None:
                self._result[archive_merge.ledger(month)] = ledger
        return self._result

    def _archived_months(self) -> set[str]:
        theirs, mine = ({_month(path) for path in changes} for changes in (self._theirs, self._mine))
        changed = self._theirs.keys() | self._mine.keys()
        return {month for month in theirs & mine if month is not None and archive_merge.ledger(month) in changed}

    def _versions(self, path: str) -> tuple[Blob | None, Blob | None, Blob | None]:
        theirs, mine = self._theirs.get(path), self._mine.get(path)
        old = (theirs or mine or (None, None))[0]
        return old, old if theirs is None else theirs[1], old if mine is None else mine[1]

    def _entry(self, path: str, old: str | None, upstream: str | None, local: str | None) -> bytes | str | None:
        stem = pathlib.PurePosixPath(path).stem
        upstream_added, local_added = (stem in added for added in self._added)
        if local == upstream or local == old and not local_added:
            return upstream
        if upstream == old and not upstream_added:
            return local
        if local is None or upstream is None:
            self._restore_attachments(stem, from_upstream=local is None)
            if self._report is not None and old is not None:
                self._keep_copy(stem, old, "deleted.md")
                if local is None:
                    self._report.displaced[f"{stem}.md"] = conflict_copy.next_action(
                        f"{stem}.md", self._report.copies[f"{stem}.md"]
                    )
            return upstream if local is None else local
        read = functools.partial(_read, self._notes)
        base = None if old is None else read(old)
        if conflict_copy.same_result(read(upstream), read(local)):
            return upstream
        if not (upstream_added and self._settles(old, local) or local_added and self._settles(old, upstream)):
            if old in (upstream, local):
                return local if upstream == old else upstream
            if (merged := _merged(path, base, read(upstream), read(local))) is not None:
                return merged
        if self._report is None:
            return upstream
        kept = conflict_copy.choose(base, read(upstream), read(local))
        for oid in (upstream, local):
            if kept != read(oid) and oid != old:
                self._keep_copy(stem, oid)
        if kept != read(local):
            self._report.displaced[f"{stem}.md"] = conflict_copy.next_action(f"{stem}.md")
        return upstream if kept == read(upstream) else kept

    def _settles(self, old: str | None, new: str) -> bool:
        if old is None:
            return False
        try:
            before, after = (
                frontmatter.parse_frontmatter(frontmatter.decode_entry_text(_read(self._notes, oid))) for oid in (old, new)
            )
        except UnicodeDecodeError:
            return True
        return before is None or after is None or entry_merge.settles(before[0], after[0])

    def _restore_attachments(self, stem: str, *, from_upstream: bool) -> None:
        """片方がWIを消し、もう片方が変えた時は、変えた側の添付をそろえて残す。 pyfltr: allow-comment(判断の理由)"""
        for path in self._theirs.keys() | self._mine.keys():
            if (match := _ATTACHMENT.fullmatch(path)) is None or match["stem"] != stem:
                continue
            _, upstream, local = self._versions(path)
            if from_upstream or upstream == local:
                self._result.pop(path, None)
            else:
                self._result[path] = local

    def _overlapping(self, path: str) -> None:
        old, upstream, local = self._versions(path)
        if upstream is None or local is None:
            self._result[path] = upstream or local
            if self._report is not None:
                self._report.restored.append(path)
                if local is None:
                    self._report.displaced[path] = RESTORED_ACTION
            return
        if "160000" in (upstream.mode, local.mode):
            return
        if path == _SETTINGS:
            versions = (old or self._settings_base, upstream, local)
            contents = [b"{}" if blob is None else _read(self._notes, blob.oid) for blob in versions]
            if (settings := config_shared_merge.merge_file(*contents)) is not None:
                self._result[path], kept = settings
                if self._report is not None:
                    self._report.kept_settings = kept
                return
        base = b"" if old is None else _read(self._notes, old.oid)
        attachment = _ATTACHMENT.fullmatch(path)
        if attachment is None or attachment["name"] == HISTORY_NAME:
            merged = _merged(path, base, _read(self._notes, upstream.oid), _read(self._notes, local.oid))
            if merged is not None:
                self._result[path] = merged
                return
        if self._report is None:
            return
        if attachment is not None:
            copy = self._keep_copy(attachment["stem"], local.oid, attachment["name"])
            self._report.displaced[path] = (
                f"写し「{copy}」と「{path}」を比べ、必要な内容を元の添付に反映してから、"
                f"`atk wi detach {attachment['stem']}.md <写しの名前>`で写しだけを外す"
            )
        else:
            copy = f"{OTHER_COPIES}/{local.oid[:12]}/{path}"
            self._result[copy] = local
            self._report.others.append(f"{path}（写し: {copy}）")
            self._report.displaced[path] = OTHER_COPIES_ACTION

    def _keep_copy(self, stem: str, oid: str, name: str | None = None) -> str:
        assert self._report is not None
        path = conflict_copy.copy_path(stem, oid, name)
        self._result[path] = Blob(_FILE, oid)
        filename = path.rsplit("/", 1)[-1]
        self._report.copies.setdefault(f"{stem}.md", []).append(filename)
        return filename


def _month(path: str) -> str | None:
    """添付だけの変更も、別の側が本文をGitの履歴へ移す処理と重なれば、本文の置き場所を1つに決める必要がある。 pyfltr: allow-comment(判断の理由)"""
    if (match := _ATTACHMENT.fullmatch(path)) is None:
        return archive_merge.month_of(path)
    stem = match["stem"]
    return archive_merge.month_of(f"{stem[:4]}/{stem[4:6]}/{stem}.md")


def _attached(changes: _Changes) -> set[str]:
    return {
        match["stem"]
        for path, (_, blob) in changes.items()
        if blob is not None and (match := _ATTACHMENT.fullmatch(path)) and match["name"] != HISTORY_NAME
    }


def _file(content: bytes | str | None) -> bytes | Blob | None:
    return Blob(_FILE, content) if isinstance(content, str) else content


def _read(notes: pathlib.Path, oid: str) -> bytes:
    return git.run(["cat-file", "blob", oid], notes, check=True, capture_output=True).stdout


def _merged(path: str, base: bytes | None, upstream: bytes, local: bytes) -> bytes | None:
    try:
        old, current, new = (None if data is None else frontmatter.decode_entry_text(data) for data in (base, upstream, local))
    except UnicodeDecodeError:
        return None
    assert current is not None and new is not None
    if _ENTRY.fullmatch(path) or _ATTACHMENT.fullmatch(path):
        merged = entry_merge.merge(path, old, current, new)
    else:
        merged = entry_merge.merge_lines(old or "", current, new)
    return None if merged is None else merged.encode()
