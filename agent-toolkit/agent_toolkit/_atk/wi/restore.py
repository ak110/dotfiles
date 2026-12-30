import contextlib
import re
from collections.abc import Generator, Iterable
from pathlib import Path

from agent_toolkit._atk import git_sync, outcome, wi_save
from agent_toolkit._atk.wi import archive, filenames, frontmatter, sync
from agent_toolkit._common import wi_archive
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command

_MONTH = re.compile(r"[0-9]{4}(?:0[1-9]|1[0-2])")


def _conflict(path: Path) -> ActionableError:
    return ActionableError(
        f"Gitの履歴へ移したWIの台帳と作業ツリーに競合があります: {path}",
        next_action="残す変更は`atk wi commit`で保存し、残さない変更はファイルを元へ戻すか削除して、再実行してください",
    )


def _interrupted(path: Path, body: str) -> bool:
    return path.is_file() and not path.is_symlink() and body.encode().startswith(path.read_bytes())


def resolve_duplicates(notes: Path, months: set[str] | None = None) -> set[str]:
    items = {name: item for name, item in wi_archive.records(notes).items() if months is None or name[:6] in months}
    duplicates = {name: item for name, item in items.items() if (notes / item.path).exists()}
    settled, dropped = set(), set()
    for name, body in archive.bodies(notes, duplicates).items():
        path = notes / duplicates[name].path
        if _interrupted(path, body):
            path.unlink()
        elif months is not None and not _is_entry(path):
            continue
        else:
            del items[name]
            dropped.add(name[:6])
        settled.add(name)
    for month in dropped:
        remaining = {name: item for name, item in items.items() if name.startswith(month)}
        atomic_write(wi_archive.ledger_path(notes, month), wi_archive.encode(remaining))
    return settled


def _is_entry(path: Path) -> bool:
    try:
        return not path.is_symlink() and frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) is not None
    except OSError, UnicodeDecodeError:
        return False


def save_interrupted(notes: Path) -> None:
    """台帳は`atk`の操作だけが書くため、未保存の台帳と、台帳にあるWIの未保存のファイルは、その操作の書き残しである。
    書き終えた変更は保存し、元のパスへ戻しただけのファイルは消す。 pyfltr: allow-comment(判断の理由)
    """
    if not (notes / ".git").exists() or not (notes / "wi-archive").is_dir():
        return
    status = command.run(
        ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"], notes, capture_output=True, text=True
    )
    paths = [Path(row[3:]) for row in status.stdout.split("\0") if row]
    months = {path.stem for path in paths if path.parent.as_posix() == "wi-archive" and _MONTH.fullmatch(path.stem)}
    months |= {path.name[:6] for path in paths if DATED_NAME.fullmatch(path.name)}
    if not months:
        return
    try:
        saved = _save(notes, months)
    except (ValueError, TypeError) as error:
        outcome.report_warning(
            f"前の操作で残ったWIの変更を保存できません: {error}",
            next_action=for_error(
                error, known="private-notesのGit履歴と、履歴へ移したWIの台帳を比較し、破損した台帳を復旧してください"
            ),
        )
        return
    if saved:
        names = "、".join(sorted(saved))
        outcome.report_warning(
            f"前の操作が途中で終わっていたため、残っていた変更を保存した: {names}",
            next_action="`atk wi show <WIのファイル名>`で内容を確かめ、足りない操作だけをやり直す",
        )


def _save(notes: Path, months: set[str]) -> set[str]:
    settled = resolve_duplicates(notes, months)
    saved: set[str] = set()
    for month in months:
        revision = f"HEAD:wi-archive/{month}.json"
        previous = command.run(["show", revision], notes, capture_output=True)
        if previous.returncode:
            continue
        try:
            before = wi_archive.decode(previous.stdout, month)
        except (ValueError, TypeError, RecursionError) as error:
            raise ValueError(f"{revision}: {error}") from error
        after = {name: item for name, item in wi_archive.records(notes).items() if name[:6] == month}
        saved |= {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    names = settled | saved
    sync.commit_and_push(
        notes,
        f"chore: save {len(names)} interrupted {'entry' if len(names) == 1 else 'entries'}",
        [
            *(f"wi-archive/{month}.json" for month in sorted({name[:6] for name in names})),
            *(f"{name[:4]}/{name[4:6]}/{name}" for name in sorted(names)),
            *(f"attachments/{name[:-3]}" for name in sorted(saved)),
        ],
        skip_push=True,
    )
    return saved


class Restoration:
    def __init__(self, notes: Path, items: dict[str, wi_archive.Record]) -> None:
        self.notes = notes
        self.paths = {notes / item.path for item in items.values()}
        self.saved = False
        self.ledgers: dict[Path, tuple[bytes, bytes]] = {}
        for path in self.paths:
            if path.exists() or path.is_symlink():
                raise _conflict(path)
        current = wi_archive.records(notes) if items else {}
        for month in {name[:6] for name in items}:
            ledger = wi_archive.ledger_path(notes, month)
            if git_sync.is_worktree_dirty(notes, paths=[ledger.relative_to(notes).as_posix()]):
                raise _conflict(ledger)
            remaining = {name: item for name, item in current.items() if name[:6] == month and name not in items}
            self.ledgers[ledger] = ledger.read_bytes(), wi_archive.encode(remaining)

    def changes(self, paths: Iterable[Path]) -> list[str]:
        changed = [str(path.relative_to(self.notes)) for path in paths if path not in self.paths or path.exists()]
        for ledger, (original, _) in self.ledgers.items():
            if ledger.read_bytes() != original:
                raise _conflict(ledger)
        for ledger, (_, updated) in self.ledgers.items():
            wi_save.write(ledger, updated)
            changed.append(str(ledger.relative_to(self.notes)))
        self.saved = True
        return changed


@contextlib.contextmanager
def restored(notes: Path, names: Iterable[str]) -> Generator[Restoration]:
    items = wi_archive.records(notes, map(filenames.normalize_md_filename, names))
    restore = Restoration(notes, items)
    if not items:
        yield restore
        return
    created: dict[Path, bytes] = {}
    try:
        for name, text in archive.bodies(notes, items).items():
            path = notes / items[name].path
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = text.encode()
                wi_save.write(path, data, exclusive=True)
                created[path] = data
            except FileExistsError as error:
                raise _conflict(path) from error
        yield restore
    finally:
        if not restore.saved:
            for path, data in created.items():
                if path.exists() and path.read_bytes() == data:
                    path.unlink()
