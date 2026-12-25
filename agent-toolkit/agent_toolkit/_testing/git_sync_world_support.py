from __future__ import annotations

import dataclasses
import datetime
import itertools
import pathlib
import shutil
import subprocess
import threading
import time
from typing import Any, Literal

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import git_sync, git_sync_lock
from agent_toolkit._atk.wi import archive_writer, attachments, background_sync, filenames, restore
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository

REMOTE = ("remote", "")
_REMOTE_READS = frozenset({"fetch", "ls-remote"})
_REMOTE_WRITES = frozenset({"push", "pull", "clone"})
ENTRY_DIRECTORY = "2026/11"
_ARCHIVED_AT = datetime.datetime(2027, 1, 3, tzinfo=datetime.UTC)
_ADDED_SECOND = "20261119-000001"


def entry_file(number: int) -> str:
    return f"{ENTRY_DIRECTORY}/20261119-000000-{number:03d}.md"


def _base_content(number: int) -> str:
    return f"---\nstate: inbox\n---\n# 項目{number}\n"


def _closed_content(number: int) -> str:
    return (
        "---\ntype: awi\ntarget_repo: github.com/owner/repo\nadopted_at: '2026-11-01T00:00:00Z'\nstate: adopted\n---\n"
        f"# 項目{number}\n"
    )


def merged_contents(updates: tuple[Update, ...]) -> set[str]:
    return {
        f"---\nstate: processing\n{first}\n{second}\n---\n{_appended_body(update.entry, update.actor)}"
        for update in updates
        for other in updates
        if update.kind == "append" and other.kind == "state" and update.path == other.path
        for first, second in itertools.permutations((f"updated_by: {other.actor}", f"cooldown_until: {update.actor}"))
    }


def _appended_body(number: int, actor: str) -> str:
    return f"# 項目{number}\n\n{actor}の追記\n"


def _updated_content(number: int, actor: str) -> str:
    return f"---\nstate: processing\nupdated_by: {actor}\n---\n# 項目{number}\n"


@dataclasses.dataclass(frozen=True)
class Update:
    actor: str
    clone: str
    entry: int
    local_only: bool = False
    via_atk: bool = True
    kind: Literal["state", "append", "attach", "archive", "reopen", "adopt"] = "state"
    first_seq: int | None = None

    @property
    def path(self) -> str:
        if self.kind == "attach":
            return f"attachments/{pathlib.PurePosixPath(entry_file(self.entry)).stem}/{self.actor}.txt"
        return entry_file(self.entry)

    @property
    def content(self) -> str:
        if self.kind == "attach":
            return f"{self.actor}の添付\n"
        if self.kind == "adopt":
            return _updated_content(self.entry, self.actor).replace("state: processing", "state: adopted")
        if self.kind == "reopen":
            return _closed_content(self.entry).replace("state: adopted", f"state: inbox\nupdated_by: {self.actor}")
        if self.kind == "append":
            return f"---\nstate: inbox\ncooldown_until: {self.actor}\n---\n{_appended_body(self.entry, self.actor)}"
        return _updated_content(self.entry, self.actor)


@dataclasses.dataclass(frozen=True)
class Scenario:
    key: str
    name: str
    updates: tuple[Update, ...]
    conflict: bool
    worker_clone: str | None = None
    archived: bool = False

    @property
    def base_files(self) -> dict[str, str]:
        content = _closed_content if any(update.kind == "reopen" for update in self.updates) else _base_content
        return {entry_file(update.entry): content(update.entry) for update in self.updates if update.first_seq is None}


@dataclasses.dataclass(frozen=True)
class Op:
    resource: tuple[str, str]
    writes: bool
    label: str
    lock_file: str | None = None


def _subcommand(args: list[str]) -> str:
    words = iter(args)
    for word in words:
        if word in ("-c", "-C"):
            next(words, None)
        elif not word.startswith("-"):
            return word
    return ""


def _git_op(args: list[str], cwd: object) -> Op | None:
    if args == ["config", "--get", "core.sshCommand"]:
        return None
    if args[:1] == ["rev-parse"] and (
        any(word in ("--git-common-dir", "--git-path") for word in args)
        or args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
    ):
        return None
    subcommand = _subcommand(args)
    label = "git " + " ".join(args)
    if subcommand in _REMOTE_READS:
        return Op(REMOTE, False, label)
    if subcommand in _REMOTE_WRITES:
        return Op(REMOTE, True, label)
    return Op(("clone", str(pathlib.Path(str(cwd)).resolve())), True, label)


class Run:
    def __init__(self, shared: frozenset[tuple[str, str]], remote: pathlib.Path) -> None:
        self._shared = shared
        self.remote = remote
        self._held: dict[str, set[tuple[str, str]]] = {}
        self.trace: list[str] = []
        self.remote_writes: list[bool] = []
        self.unlocked: list[str] = []
        self.commits: dict[str, str] = {}
        self.outcomes: dict[str, object] = {}
        self.added: dict[str, str] = {}

    def actor_name(self) -> str | None:
        return getattr(ACTING, "name", None)

    def before(self, op: Op) -> None:
        name = self.actor_name()
        if name is None or op.resource not in self._shared:
            return
        if op.lock_file is not None:
            modelcheck.acquire((op.resource, op.lock_file), label=op.label)
            return
        if op.resource != REMOTE:
            if op.resource in self._held.get(name, set()):
                return
            self.unlocked.append(f"{name}: {op.label}")
        modelcheck.step(op.resource, write=op.writes, label=op.label)

    def note_lock(self, lock_file: str, resource: tuple[str, str], *, held: bool) -> None:
        name = self.actor_name()
        if name is None or resource not in self._shared:
            return
        if held:
            self._held.setdefault(name, set()).add(resource)
        else:
            self._held.get(name, set()).discard(resource)
            modelcheck.release((resource, lock_file))


ACTING = threading.local()
CURRENT: list[Run | None] = [None]
LAUNCHES: list[float] = [0, 0.0]


def _worker_files(notes: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    return notes.parent / f"{notes.name}.worker.lock", notes.parent / f"{notes.name}.worker.json"


@pytest.fixture
def scheduled_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def timed(command: list[str], kwargs: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
        started = time.monotonic()
        result = subprocess.run(command, **kwargs)  # noqa: PLW1510
        LAUNCHES[0] += 1
        LAUNCHES[1] += time.monotonic() - started
        return result

    def launch(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        run = CURRENT[0]
        name = None if run is None else run.actor_name()
        if run is None or name is None:
            return timed(command, kwargs)
        op = _git_op(command[1:], kwargs.get("cwd"))
        if op is not None:
            run.before(op)
        if op is None or op.resource != REMOTE:
            result = timed(command, kwargs)
        else:
            before = _ref(run.remote, "refs/heads/main")
            result = timed(command, kwargs)
            changed = _ref(run.remote, "refs/heads/main") != before
            modelcheck.report_write(changed)
        if result.returncode == 0 and _subcommand(command[1:]) == "commit":
            run.commits[name] = _ref(pathlib.Path(str(kwargs["cwd"])), "refs/heads/main") or ""
        return result

    real_acquire = git_sync_lock._RepoLock.acquire
    real_release = git_sync_lock._RepoLock.release

    def acquire(self: git_sync_lock._RepoLock, *args: Any, **kwargs: Any) -> Any:
        run = CURRENT[0]
        first = not self.is_locked
        resource = ("clone", str(pathlib.Path(self._repo_path).resolve()))
        if run is not None and first:
            run.before(Op(resource, True, "repo_lockの取得", lock_file=self.lock_file))
        result = real_acquire(self, *args, **kwargs)
        if run is not None and first:
            run.note_lock(self.lock_file, resource, held=True)
        return result

    def release(self: git_sync_lock._RepoLock, force: bool = False) -> None:
        was_locked = self.is_locked
        real_release(self, force)
        run = CURRENT[0]
        if run is not None and was_locked and not self.is_locked:
            resource = ("clone", str(pathlib.Path(self._repo_path).resolve()))
            run.note_lock(self.lock_file, resource, held=False)

    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-11-19T00:00:00+00:00")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-19T00:00:00+00:00")
    monkeypatch.setattr(filenames, "_first_seq", lambda: getattr(ACTING, "first_seq", 1))
    monkeypatch.setattr(background_sync, "_files", _worker_files)
    monkeypatch.setattr(git_command, "_launch", launch)
    monkeypatch.setattr(git_sync_lock._RepoLock, "acquire", acquire)
    monkeypatch.setattr(git_sync_lock._RepoLock, "release", release)


class Repositories:
    def __init__(self, root: pathlib.Path, scenario: Scenario, *, initial_files: dict[str, str] | None = None) -> None:
        self.work = root / "work"
        self._pristine = root / "pristine"
        self.remote = git_repository.init_bare_repository(self.work / "origin.git")
        seed = git_repository.init_repository(
            self.work / "seed",
            initial_branch="main",
            origin=str(self.remote),
            files=initial_files or scenario.base_files or {entry_file(0): _base_content(0)},
            commit_message="base",
        )
        git_repository.run_git(seed, "push", "-u", "origin", "main")
        if scenario.archived:
            assert archive_writer.run(seed, _ARCHIVED_AT)
        self.clones = sorted({update.clone for update in scenario.updates})
        for clone in self.clones:
            git_repository.run_git(self.work, "clone", "--quiet", "--branch", "main", str(self.remote), clone)
        shutil.rmtree(seed)
        shutil.copytree(self.work, self._pristine, symlinks=True)

    def path(self, clone: str) -> pathlib.Path:
        return self.work / clone

    def reset(self) -> None:
        shutil.rmtree(self.work)
        shutil.copytree(self._pristine, self.work, symlinks=True)


def remote_commit(repositories: Repositories, run: Run, update: Update) -> str:
    run.before(Op(REMOTE, True, "別ホストのcommitとpush"))
    clone = repositories.path(update.clone)
    git_repository.run_git(clone, "pull", "--quiet", "--ff-only")
    (clone / update.path).write_text(update.content, encoding="utf-8")
    git_repository.run_git(clone, "commit", "--quiet", "-am", f"update by {update.actor}")
    git_repository.run_git(clone, "push", "--quiet", "origin", "main")
    return "ok"


def atk_update(repositories: Repositories, run: Run, update: Update) -> str:
    clone = repositories.path(update.clone)
    if update.kind == "archive":
        return "archived" if archive_writer.run(clone, _ARCHIVED_AT) else "not-archived"
    with wi_sync.local_save(update.local_only), wi_sync.DEFAULT_STORAGE.mutation(clone, push_pending=True) as mutation:
        path = update.path
        if update.first_seq is not None:
            ACTING.first_seq = update.first_seq
            path = f"{ENTRY_DIRECTORY}/{_ADDED_SECOND}-{filenames.next_seq(clone, _ADDED_SECOND):03d}.md"
            run.added[update.actor] = path
        run.before(Op(("clone", str(clone.resolve())), True, f"{path}の書き換え"))
        paths = [path]
        if update.kind == "attach":
            changes = attachments.Changes(added=[(f"{update.actor}.txt", update.content.encode())])
            with changes.applied(clone, pathlib.PurePosixPath(entry_file(update.entry)).name):
                paths = changes.relative_paths(clone)
        elif update.kind == "reopen":
            with restore.restored(clone, [pathlib.PurePosixPath(path).name]) as restoration:
                (clone / path).write_text(update.content, encoding="utf-8")
                paths = restoration.changes([clone / path])
        else:
            (clone / path).write_text(update.content, encoding="utf-8")
        mutation.commit(f"chore: update by {update.actor}", paths)
    if update.local_only:
        return "local"
    return "deferred" if git_sync.push_was_deferred(clone) else "ok"


def shared_resources(repositories: Repositories, scenario: Scenario) -> frozenset[tuple[str, str]]:
    users: dict[str, int] = {}
    for update in scenario.updates:
        users[update.clone] = users.get(update.clone, 0) + 1
    if scenario.worker_clone is not None:
        users[scenario.worker_clone] += 1
    clones = {("clone", str(repositories.path(clone).resolve())) for clone, count in users.items() if count > 1}
    return frozenset({REMOTE, *clones})


def _ref(repository: pathlib.Path, name: str) -> str | None:
    git_dir = repository / ".git" if (repository / ".git").is_dir() else repository
    loose = git_dir / name
    if loose.is_file():
        return loose.read_text(encoding="utf-8").strip()
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + name):
                return line.split()[0]
    return None
