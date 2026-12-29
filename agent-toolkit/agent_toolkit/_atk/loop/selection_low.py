import dataclasses
import hashlib
import pathlib
import re
import uuid
from collections.abc import Callable, Mapping

from agent_toolkit._atk import git_sync, wi_save
from agent_toolkit._atk.wi import entries, filters, frontmatter, sections, sync
from agent_toolkit._atk.wi.constants import WI_PRIORITY_KEY, WI_STATE_INBOX, WI_STATES, WI_TYPE_AWI, priority_of
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from agent_toolkit._git import command, remote

_USER_SOURCES = {
    None,
    "",
    "human",
    "user",
    "add-awi-by-user",
    "glatasks",
    "process-user-comments",
    "implement",
    "intervene",
}


def revision(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _decline_reason(state: str, kind: str | None, data: Mapping[str, object], body: str) -> str | None:
    if state != WI_STATE_INBOX or kind != WI_TYPE_AWI:
        return "未着手のAWIが付与対象"
    if filters.merge_branch(kind, data) is not None:
        return "マージ用AWIは通常の取込対象"
    if data.get("kind") == "feature":
        return "機能追加は通常の順番で扱う"
    source = data.get("source")
    if not isinstance(source, str) or source in _USER_SOURCES or QUOTATION_HEADING in sections.h2_sections(body):
        return "ユーザーの依頼はユーザーが優先度を指定する"
    return None


@dataclasses.dataclass(frozen=True)
class Mark:
    path: str
    before: str
    after: str


def _snapshot_id(notes: pathlib.Path, ref: str) -> str | None:
    value = command.run(["rev-parse", "--verify", ref], cwd=notes, capture_output=True, text=True, check=False)
    return value.stdout.strip() if value.returncode == 0 else None


def _committed_text(notes: pathlib.Path, ref: str, path: str) -> str | None:
    result = command.run(["show", f"{ref}:{path}"], cwd=notes, capture_output=True, check=False)
    return frontmatter.decode_entry_text(result.stdout) if result.returncode == 0 else None


def _has_flag(notes: pathlib.Path, ref: str, path: str) -> bool:
    text = _committed_text(notes, ref, path)
    parsed = frontmatter.parse_frontmatter(text) if text is not None else None
    return parsed is not None and priority_of(parsed[0]) == "low"


def _receipts(notes: pathlib.Path, reference: str, base: str, token: str) -> list[str] | None:
    if re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", base) is None or re.fullmatch("[0-9a-f]{32}", token) is None:
        return None
    result = command.run(
        ["log", "--format=%H", "--ancestry-path", f"--grep=^Selection-low-receipt: {token}$", f"{base}..{reference}", "--"],
        cwd=notes,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.splitlines() if result.returncode == 0 else None


def _flag_superseded(notes: pathlib.Path, reference: str, receipt: str, path: str) -> bool:
    if not _has_flag(notes, reference, path):
        return True
    history = command.run(
        [
            "log",
            "--format=%H",
            "--full-history",
            "--ancestry-path",
            "--max-count=129",
            f"{receipt}..{reference}",
            "--",
            path,
        ],
        cwd=notes,
        capture_output=True,
        text=True,
        check=False,
    )
    commits = history.stdout.splitlines()
    if history.returncode != 0 or len(commits) > 128:
        return True
    return any(not _has_flag(notes, commit, path) for commit in commits)


def mark_status(notes: pathlib.Path, changes: tuple[Mark, ...], *, base: str, token: str) -> tuple[str, frozenset[str]]:
    target = git_sync.sharing(notes)
    if isinstance(target, git_sync.SharingUndecidedError):
        return "unknown", frozenset()
    reference = _snapshot_id(notes, "HEAD" if target is None else "@{u}")
    if not reference or not changes:
        return "unknown", frozenset()
    for item in changes:
        path = pathlib.PurePosixPath(item.path)
        if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in item.path:
            return "unknown", frozenset()
    receipts = _receipts(notes, reference, base, token)
    if receipts is None or len(receipts) > 1:
        return "unknown", frozenset()
    if receipts:
        receipt = receipts[0]
        superseded = set()
        for item in changes:
            approved = _committed_text(notes, receipt, item.path)
            if approved is None or revision(approved) != item.after:
                return "unknown", frozenset()
            if _flag_superseded(notes, reference, receipt, item.path):
                superseded.add(pathlib.PurePosixPath(item.path).name)
        return "applied", frozenset(superseded)
    if target is not None and command.query(["merge-base", "--is-ancestor", "HEAD", reference], notes, absent=(1,)) is None:
        return "unknown", frozenset()
    if git_sync.is_worktree_dirty(notes, paths=[item.path for item in changes]):
        return "unknown", frozenset()
    for item in changes:
        text = _committed_text(notes, base, item.path)
        if text is None or revision(text) != item.before:
            return "unknown", frozenset()
    if (
        target is not None
        and remote.remote_ref_head(notes, target.remote, target.ref, timeout=command.REMOTE_QUERY_TIMEOUT_SECONDS) != reference
    ):
        return "unknown", frozenset()
    return "unchanged", frozenset()


def mark(
    private_notes: pathlib.Path,
    requested: Mapping[str, str],
    *,
    require_current: Callable[[], None],
    prepare: Callable[[str, str, tuple[Mark, ...]], None],
) -> dict[str, str]:
    reasons: dict[str, str] = {}
    originals: dict[pathlib.Path, bytes] = {}
    rewritten: dict[pathlib.Path, str] = {}
    notes = private_notes
    with sync.DEFAULT_STORAGE.mutation(notes) as mutation:
        require_current()
        rows: dict[str, list[entries.EntryRecord]] = {name: [] for name in requested}
        for row in entries.iter_entries(notes, WI_STATES, None, archive_states=()):
            if row[0].name in rows:
                rows[row[0].name].append(row)
        for filename, expected in requested.items():
            if not expected or len(rows[filename]) != 1:
                reasons[filename] = "一意に照合できる最新の候補表で指定する"
                continue
            path, _, text, state, kind = rows[filename][0]
            parsed = frontmatter.parse_frontmatter(text)
            if parsed is None or revision(text) != expected:
                reasons[filename] = "候補表を更新して変更後の項目を確認する"
                continue
            data, body = parsed
            if (reason := _decline_reason(state, kind, data, body)) is not None:
                reasons[filename] = reason
                continue
            if priority_of(data) == "low":
                continue
            originals[path] = path.read_bytes()
            rewritten[path] = frontmatter.serialize_frontmatter({**data, WI_PRIORITY_KEY: "low"}, body)
        if not rewritten:
            return reasons

        def verify_upstream() -> None:
            require_current()
            for path, original in originals.items():
                ref = "@{u}:" + path.relative_to(notes).as_posix()
                upstream = command.run(["show", ref], cwd=notes, capture_output=True, check=False)
                if upstream.returncode != 0 or (
                    frontmatter.decode_entry_text(upstream.stdout) != frontmatter.decode_entry_text(original)
                ):
                    raise RuntimeError("上流で優先度の変更対象が変わりました。候補表を取得してから実行してください")

        sync.ensure_guarded_update_clean(notes)
        source = command.output(["rev-parse", "HEAD"], notes)
        if git_sync.sharing_target(notes) is not None:
            upstream_head = command.output(["rev-parse", "@{u}"], notes)
            if source != upstream_head:
                raise RuntimeError("private-notesに別の未送信更新があります。先に既存の更新を同期してください")
        token = uuid.uuid4().hex
        prepare(
            source,
            token,
            tuple(
                Mark(
                    path.relative_to(notes).as_posix(),
                    revision(frontmatter.decode_entry_text(originals[path])),
                    revision(content),
                )
                for path, content in rewritten.items()
            ),
        )
        try:
            for path, content in rewritten.items():
                wi_save.write(path, content)
            mutation.commit_guarded(
                f"chore: mark queue candidates low\n\nSelection-low-receipt: {token}",
                (path.relative_to(notes).as_posix() for path in rewritten),
                verify_upstream,
            )
        except Exception, KeyboardInterrupt:
            for path, content in rewritten.items():
                if path.is_file() and path.read_bytes() == content.encode():
                    wi_save.write(path, originals[path])
            raise
    return reasons
