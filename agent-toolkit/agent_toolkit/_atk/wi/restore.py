import contextlib
from collections.abc import Generator, Iterable
from pathlib import Path

from agent_toolkit._atk.wi import archive, filenames
from agent_toolkit._common import wi_archive
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command


def _conflict(path: Path) -> ActionableError:
    return ActionableError(
        f"退避台帳と作業ツリーに競合があります: {path}",
        next_action="private-notesの未保存の変更を確認し、退避台帳と元のパスの重複を解消して再実行してください",
    )


class Restoration:
    def __init__(self, notes: Path, items: dict[str, wi_archive.Record]) -> None:
        self.notes = notes
        self.paths = {notes / item.path for item in items.values()}
        self.saved = False
        self.ledgers: dict[Path, tuple[bytes, bytes]] = {}
        if not items:
            return
        months = {name[:6] for name in items}
        originals = {
            wi_archive.ledger_path(notes, month): wi_archive.ledger_path(notes, month).read_bytes() for month in months
        }
        result = command.run(
            ["status", "--porcelain", "--", *(str(path.relative_to(notes)) for path in originals)],
            cwd=notes,
            capture_output=True,
            check=True,
        )
        if result.stdout or any(path.exists() or path.is_symlink() for path in self.paths):
            raise _conflict(notes)
        current = wi_archive.records(notes)
        for name, item in items.items():
            if current.pop(name, None) != item:
                raise _conflict(self.notes / item.path)
        for ledger, original in originals.items():
            remaining = {n: r for n, r in current.items() if n.startswith(ledger.stem)}
            self.ledgers[ledger] = original, wi_archive.encode(remaining)

    def changes(self, paths: Iterable[Path]) -> list[str]:
        changed = [str(path.relative_to(self.notes)) for path in paths if path not in self.paths or path.exists()]
        for ledger, (original, _) in self.ledgers.items():
            if ledger.read_bytes() != original:
                raise _conflict(ledger)
        for ledger, (_, updated) in self.ledgers.items():
            atomic_write(ledger, updated)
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
                with path.open("xb") as file:
                    created[path] = text.encode()
                    file.write(created[path])
            except FileExistsError as error:
                raise _conflict(path) from error
        yield restore
    finally:
        if not restore.saved:
            for path, data in created.items():
                if path.exists() and path.read_bytes() == data:
                    path.unlink()
