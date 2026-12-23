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
        next_action="残す変更は`atk wi commit`で保存し、残さない変更はファイルを元へ戻すか削除して、再実行してください",
    )


def _interrupted(path: Path, body: str) -> bool:
    """`path`が、再開の途中で終わった操作の書き残し（本文の全部か先頭）かを返す。  pyfltr: allow-comment"""
    return path.is_file() and not path.is_symlink() and body.encode().startswith(path.read_bytes())


def resolve_duplicates(notes: Path) -> None:
    """ファイルと台帳の両方にあるWIを片方へそろえる。`repo_lock`を取得して呼び出す。

    再開の途中で終わった書き残しは消して台帳を残し、変更のあるファイルは残して台帳から除く。
    pyfltr: allow-comment
    """
    items = wi_archive.records(notes)
    duplicates = {name: item for name, item in items.items() if (notes / item.path).exists()}
    months = set()
    for name, body in archive.bodies(notes, duplicates).items():
        path = notes / duplicates[name].path
        if _interrupted(path, body):
            path.unlink()
        else:
            del items[name]
            months.add(name[:6])
    for month in months:
        remaining = {name: item for name, item in items.items() if name.startswith(month)}
        atomic_write(wi_archive.ledger_path(notes, month), wi_archive.encode(remaining))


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
        if result.stdout:
            raise _conflict(notes / "wi-archive")
        remains = {
            name: item for name, item in items.items() if (notes / item.path).exists() or (notes / item.path).is_symlink()
        }
        bodies = archive.bodies(notes, remains)
        for name, item in remains.items():
            if not _interrupted(notes / item.path, bodies[name]):
                raise _conflict(notes / item.path)
        for item in remains.values():
            (notes / item.path).unlink()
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
