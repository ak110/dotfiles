from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable, Generator
from pathlib import Path
from typing import BinaryIO

from agent_toolkit._common import atomic_file, display_time, file_lock, wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command, environment, stale_lock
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
        if not self.changes:
            head = command.output(["rev-parse", "--revs-only", "HEAD"], self.notes)
            atomic_file.atomic_write(self.directory / "head", head, fsync=True)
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
            key = hashlib.sha256(path.relative_to(self.notes).as_posix().encode()).hexdigest()
            if (self.directory / f"{key}.removed").exists():
                os.link(temporary, self.directory / f"{key}.installed")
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
        stage = {"before": before, "after": after}
        atomic_file.atomic_write(self.directory / "stage", json.dumps(stage), fsync=True)

    def _wait_index_lock[T](self, lock: Path, attempt: Callable[[], T | None]) -> T:
        wait_seconds = stale_lock.lock_wait_seconds(command.remaining_timeout())
        try:
            return stale_lock.wait_for_release(lock, self.notes, wait_seconds=wait_seconds, attempt=attempt)
        except stale_lock.LockBusy as busy:
            diagnosis = busy.diagnosis
            modified = display_time.format_display_time(
                None if diagnosis.modified_ns is None else diagnosis.modified_ns / 1e9, seconds=True
            )
            candidates = ", ".join(f"{item.name}(PID {item.pid})" for item in diagnosis.assessment.candidates) or "なし"
            raise ActionableError(
                f"今回の依頼は未保存です。他者のindex.lockと競合しました: {diagnosis.lock}"
                f"（更新日時 {modified}、待機 {diagnosis.waited_seconds:.0f}秒、"
                f"確認結果: {diagnosis.assessment.verdict}、候補プロセス: {candidates}）",
                next_action="ロックの所有者が終了していることを確かめ、index.lockが残っていれば解消してから再実行する",
            ) from None

    @contextlib.contextmanager
    def update_index(self) -> Generator[BinaryIO]:
        index = self.directory.parent / "index"
        lock = index.with_suffix(".lock")
        owner = self.directory / "owner"
        temporary = self.directory / "index"
        owner.touch()

        def _link_index() -> bool | None:
            try:
                os.link(owner, lock)
            except FileExistsError:
                return None
            return True

        self._wait_index_lock(lock, _link_index)
        try:
            if index.exists():
                shutil.copyfile(index, temporary)
            else:
                temporary.unlink(missing_ok=True)
            # Gitが標準入力に継承した記述子は親だけが終了しても残る。 pyfltr: allow-comment(外部制約)
            with owner.open("rb") as guard, environment.index_scope(temporary.absolute()):
                if os.name != "nt":
                    file_lock.acquire_lock(guard, blocking=False)
                yield guard
                # 別スレッドでforkした子が記述子を閉じる前でも、Git終了後はロックを解ける。 pyfltr: allow-comment(判断の理由)
                if os.name != "nt":
                    file_lock.release_lock(guard)
            if temporary.exists():
                atomic_file.replace_file(temporary, index)
        finally:
            self._release_index()

    def _release_index(self, *, wait_other: bool = False) -> None:
        owner = self.directory / "owner"
        lock = self.directory.parent / "index.lock"

        def _own_or_absent() -> bool | None:
            try:
                lock_stat = lock.stat()
            except FileNotFoundError:
                return False
            try:
                owner_stat = owner.stat()
            except FileNotFoundError:
                return None
            return True if os.path.samestat(owner_stat, lock_stat) else None

        if wait_other:
            if not self._wait_index_lock(lock, _own_or_absent):
                return
        else:
            if not lock.exists():
                return
            if not owner.exists() or not owner.samefile(lock):
                raise FileExistsError(lock)
        # Windowsでは子が標準入力を閉じるまで同じファイルの削除が拒否される。 pyfltr: allow-comment(外部制約)
        if os.name != "nt":
            with owner.open("rb") as guard:
                file_lock.acquire_lock(guard, blocking=False)
                file_lock.release_lock(guard)
        lock.unlink()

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
        self._release_index(wait_other=True)
        stage_path = self.directory / "stage"
        stage = json.loads(stage_path.read_bytes()) if stage_path.exists() else None
        head_path = self.directory / "head"
        head = head_path.read_text(encoding="utf-8") if head_path.exists() else (stage or {}).get("head")
        if self.changes and head is not None and head != command.output(["rev-parse", "--revs-only", "HEAD"], self.notes):
            compare = ["diff", "--no-renames", head] if head else ["ls-tree", "-r"]
            paths = command.output([*compare, "--name-only", "-z", "HEAD", "--", *self.changes], self.notes)
            for name in paths.split("\0"):
                self.changes.pop(name, None)
        if stage and self.changes:
            self._restore_index(stage, conflicts)
        retained = []
        for name, change in self.changes.items():
            path = self.notes / name
            removed = self.directory / (hashlib.sha256(name.encode()).hexdigest() + ".removed")
            if removed.exists():
                if not self._restore_removed(path, removed, change):
                    retained.append(name)
                continue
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
        if retained:
            raise ActionableError(
                f"中断した添付の削除後に同名のファイルが作られた: {'、'.join(retained)}",
                next_action=f"{self.notes} の同名のファイルを別の場所へ移し、操作をやり直して元の添付を復元する",
            )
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

    @staticmethod
    def _restore_removed(path: Path, removed: Path, change: _Change) -> bool:
        path.parent.mkdir(parents=True, exist_ok=True)
        installed = removed.with_suffix(".installed")
        if (
            installed.exists()
            and not path.is_symlink()
            and path.exists()
            and installed.samefile(path)
            and hashlib.sha256(path.read_bytes()).hexdigest() in change.written
        ):
            path.unlink()
        try:
            os.link(removed, path)
        except FileExistsError:
            return not path.is_symlink() and removed.samefile(path)
        return True

    def _restore_index(self, stage: dict[str, dict[str, str]], conflicts: set[str]) -> None:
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
