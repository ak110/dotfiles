from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path

from agent_toolkit._common import atomic_file, wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command
lazy from agent_toolkit._atk import git_sync_lock

_DIRECTORY = "agent-toolkit-wi-save"


def _directory(notes: Path) -> Path:
    root = notes / ".git"
    if root.is_file():
        return notes / command.output(["rev-parse", "--git-path", _DIRECTORY], notes)
    return root / _DIRECTORY


def recover_if_pending(notes: Path) -> None:
    if _directory(notes).is_dir():
        with git_sync_lock.repo_lock(notes):
            pass


def write(path: Path, content: bytes | str, *, exclusive: bool = False) -> None:
    data = content.encode() if isinstance(content, str) else content
    journal = git_sync_lock.journal_for(path)
    if journal is None:
        if exclusive:
            with path.open("xb") as file:
                file.write(data)
        else:
            atomic_file.atomic_write(path, data)
        return
    if exclusive and path.exists():
        raise FileExistsError(path)
    change = journal.remember(path, hashlib.sha256(data).hexdigest())
    journal.install(path, data, change.mode, exclusive=exclusive)


def remove(path: Path, *, missing_ok: bool = False) -> None:
    if journal := git_sync_lock.journal_for(path):
        journal.remember(path, None)
    path.unlink(missing_ok=missing_ok)


@dataclasses.dataclass
class _Change:
    name: str
    original: str | None
    mode: int | None
    written: list[str | None]


class Journal:
    def __init__(self, notes: Path) -> None:
        self.notes = notes
        self.directory = _directory(notes)
        self.finished = self.directory.with_suffix(".done")
        self.changes: dict[str, _Change] = {}
        if self.finished.exists():
            shutil.rmtree(self.finished)
        if self.directory.exists():
            self._recover()

    def remember(self, path: Path, digest: str | None) -> _Change:
        name = path.relative_to(self.notes).as_posix()
        if path.is_symlink() or ".." in Path(name).parts:
            raise ValueError(f"WIの保存先が不正です: {path}")
        if name not in self.changes:
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
            original = base64.b64encode(path.read_bytes()).decode() if mode is not None else None
            self.changes[name] = _Change(name, original, mode, [])
        change = self.changes[name]
        change.written.append(digest)
        record = self.directory / (hashlib.sha256(name.encode()).hexdigest() + ".json")
        atomic_file.atomic_write(record, json.dumps(dataclasses.asdict(change)), fsync=True)
        return change

    def install(self, path: Path, data: bytes, mode: int | None, *, exclusive: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / "next"
        atomic_file.atomic_write(temporary, data, mode=mode)
        if exclusive:
            os.link(temporary, path)
            temporary.unlink()
        else:
            atomic_file.replace_file(temporary, path)

    def _index(self) -> dict[str, str]:
        rows = command.output(["ls-files", "--stage", "-z", "--", *self.changes], self.notes)
        result = {}
        for row in rows.split("\0"):
            if row:
                fields, name = row.split("\t", 1)
                mode, oid, stage = fields.split()
                if stage != "0":
                    raise ActionableError(f"WIの競合があります: {name}", next_action="Gitの競合を解消して再実行する")
                result[name] = f"{mode},{oid}"
        return result

    def before_add(self) -> None:
        if not self.changes:
            return
        names = [name for name, change in self.changes.items() if change.written[-1] is not None]
        hashes = command.output(["hash-object", "--", *names], self.notes).splitlines() if names else []
        before = self._index()
        after = {}
        for name, oid in zip(names, hashes, strict=True):
            mode = self.changes[name].mode
            executable = mode is not None and mode & stat.S_IXUSR
            if os.name == "nt":
                executable = before.get(name, "").startswith("100755,")
            after[name] = f"{'100755' if executable else '100644'},{oid}"
        stage = {
            "head": command.output(["rev-parse", "--revs-only", "HEAD"], self.notes),
            "before": before,
            "after": after,
        }
        atomic_file.atomic_write(self.directory / "stage", json.dumps(stage), fsync=True)

    def finish(self) -> None:
        if self.directory.exists():
            self.directory.rename(self.finished)
            self.changes.clear()
            shutil.rmtree(self.finished)

    def _recover(self) -> None:
        from agent_toolkit._atk import git_sync  # noqa: PLC0415

        if git_sync.is_rebase_in_progress(self.notes):
            raise git_sync.RebaseInProgressError("リベース中のため新しい更新を開始できない", self.notes)
        for record in self.directory.glob("*.json"):
            change = _Change(**json.loads(record.read_bytes()))
            self.changes[change.name] = change
        conflicts: set[str] = set()
        if (self.directory / "stage").exists():
            self._restore_index(conflicts)
        for name, change in self.changes.items():
            path = self.notes / name
            if path.is_symlink() or path.is_dir():
                conflicts.add(name)
                continue
            current = path.read_bytes() if path.exists() else None
            original = base64.b64decode(change.original) if change.original is not None else None
            if current == original:
                continue
            if (hashlib.sha256(current).hexdigest() if current is not None else None) not in change.written:
                conflicts.add(name)
            elif original is None:
                path.unlink()
            else:
                self.install(path, original, change.mode)
        if conflicts and (
            any(name.startswith("wi-archive/") for name in conflicts)
            or wi_archive.records(self.notes, (Path(name).name for name in conflicts))
        ):
            raise ActionableError(
                f"中断したWIの再開と別の変更が重なった: {'、'.join(sorted(conflicts))}",
                next_action=f"`git -C {self.notes} status`で変更を確認し、手元の編集を別の場所へ移して操作をやり直す",
            )
        self.finish()
        if conflicts:
            raise ActionableError(
                f"中断したWIの操作と異なる変更を残した: {'、'.join(sorted(conflicts))}",
                next_action=f"`git -C {self.notes} status`で残った変更を確認してから操作をやり直す",
            )

    def _restore_index(self, conflicts: set[str]) -> None:
        # 親だけの強制終了ではgit addやcommitがまだインデックスを更新中のことがある。 pyfltr: allow-comment(外部制約)
        if (self.directory.parent / "index.lock").exists():
            command.run_quiet(["update-index", "--force-write-index"], self.notes)
        stage = json.loads((self.directory / "stage").read_bytes())
        if stage["head"] != command.output(["rev-parse", "--revs-only", "HEAD"], self.notes):
            compare = ["diff", "--no-renames", stage["head"]] if stage["head"] else ["ls-tree", "-r"]
            paths = command.output([*compare, "--name-only", "-z", "HEAD", "--", *self.changes], self.notes)
            for name in paths.split("\0"):
                self.changes.pop(name, None)
        if not self.changes:
            return
        index = self._index()
        for name in self.changes:
            previous = stage["before"].get(name)
            actual = index.get(name)
            if actual == previous:
                continue
            if actual != stage["after"].get(name):
                conflicts.add(name)
            elif previous:
                command.run_quiet(["update-index", "--add", "--cacheinfo", f"{previous},{name}"], self.notes)
            else:
                command.run_quiet(["update-index", "--force-remove", "--", name], self.notes)
