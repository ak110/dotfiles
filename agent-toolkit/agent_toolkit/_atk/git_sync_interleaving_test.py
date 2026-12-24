from __future__ import annotations

import dataclasses
import datetime
import functools
import hashlib
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Literal, cast

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import git_sync, git_sync_lock
from agent_toolkit._atk.wi import archive_merge, archive_writer, attachments, background_sync, entry_merge, filenames, restore
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap

_REMOTE = ("remote", "")
_REMOTE_READS = frozenset({"fetch", "ls-remote"})
_REMOTE_WRITES = frozenset({"push", "pull", "clone"})
_STEP_TIMEOUT_SECONDS = 60.0
_ENTRY_DIRECTORY = "2026/11"
_ARCHIVED_AT = datetime.datetime(2027, 1, 3, tzinfo=datetime.UTC)
_ADDED_SECOND = "20261119-000001"


def _entry(number: int) -> str:
    return f"{_ENTRY_DIRECTORY}/20261119-000000-{number:03d}.md"


def _base_content(number: int) -> str:
    return f"---\nstate: inbox\n---\n# 項目{number}\n"


def _closed_content(number: int) -> str:
    return (
        "---\ntype: awi\ntarget_repo: github.com/owner/repo\nadopted_at: '2026-11-01T00:00:00Z'\nstate: adopted\n---\n"
        f"# 項目{number}\n"
    )


def _merged_contents(updates: tuple[_Update, ...]) -> set[str]:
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
class _Update:
    actor: str
    clone: str
    entry: int
    local_only: bool = False
    via_atk: bool = True
    kind: Literal["state", "append", "attach", "archive", "reopen"] = "state"
    first_seq: int | None = None

    @property
    def path(self) -> str:
        if self.kind == "attach":
            return f"attachments/{pathlib.PurePosixPath(_entry(self.entry)).stem}/{self.actor}.txt"
        return _entry(self.entry)

    @property
    def content(self) -> str:
        if self.kind == "attach":
            return f"{self.actor}の添付\n"
        if self.kind == "reopen":
            return _closed_content(self.entry).replace("state: adopted", f"state: inbox\nupdated_by: {self.actor}")
        if self.kind == "append":
            return f"---\nstate: inbox\ncooldown_until: {self.actor}\n---\n{_appended_body(self.entry, self.actor)}"
        return _updated_content(self.entry, self.actor)


@dataclasses.dataclass(frozen=True)
class _Scenario:
    key: str
    name: str
    updates: tuple[_Update, ...]
    conflict: bool
    worker_clone: str | None = None
    archived: bool = False

    @property
    def base_files(self) -> dict[str, str]:
        content = _closed_content if any(update.kind == "reopen" for update in self.updates) else _base_content
        return {_entry(update.entry): content(update.entry) for update in self.updates if update.first_seq is None}


_SEPARATE_CLONES = _Scenario(
    "separate-clones",
    "別々のclone",
    (_Update("A", "x", 1), _Update("B", "y", 2), _Update("C", "z", 3, via_atk=False)),
    conflict=False,
)
_SHARED_CLONE = _Scenario(
    "shared-clone",
    "同じclone",
    (_Update("A", "x", 1), _Update("B", "x", 2), _Update("C", "z", 3, via_atk=False)),
    conflict=False,
)
_CONFLICT = _Scenario(
    "conflict",
    "同じ項目の競合",
    (_Update("A", "x", 1), _Update("B", "y", 1), _Update("C", "z", 3, via_atk=False)),
    conflict=True,
)
_CONFLICT_WITH_SHARED_CLONE = _Scenario(
    "conflict-shared-clone",
    "同じ項目の競合と同じcloneの別の更新",
    (_Update("A", "x", 1), _Update("B", "y", 1), _Update("D", "x", 4)),
    conflict=True,
)


_ATTACH = _Scenario(
    "attach-separate-clones",
    "別々のcloneが別々のWIへ添付",
    (_Update("A", "x", 1, kind="attach"), _Update("B", "y", 2, kind="attach")),
    conflict=False,
)
_MERGE = _Scenario(
    "merge",
    "同じ項目の状態の変更と、期限の設定と追記",
    (_Update("A", "x", 1), _Update("B", "y", 1, kind="append")),
    conflict=False,
)
_WORKER_MERGE = _Scenario(
    "worker-merge",
    "同じ項目の状態の変更と、裏の同期で送る期限の設定と追記",
    (_Update("A", "x", 1, local_only=True, kind="append"), _Update("B", "y", 1)),
    conflict=False,
    worker_clone="x",
)
_WORKER_EXTERNAL = _Scenario(
    "worker-external",
    "同じcloneのCLIと裏の同期、別cloneの外部更新",
    (_Update("A", "x", 1, local_only=True), _Update("C", "z", 2, via_atk=False)),
    conflict=False,
    worker_clone="x",
)
_WORKER_CONFLICT = _Scenario(
    "worker-conflict",
    "同じ項目を別のcloneで更新し、片方は裏の同期で送信する",
    (_Update("A", "x", 1, local_only=True), _Update("B", "y", 1)),
    conflict=True,
    worker_clone="x",
)
_SAME_SECOND_ADD = _Scenario(
    "same-second-add",
    "別々のcloneで同じ秒に新しいWIを追加し、片方は裏の同期で送信する",
    (_Update("A", "x", 1, local_only=True, first_seq=137), _Update("B", "y", 2, first_seq=642)),
    conflict=False,
    worker_clone="x",
)
_ARCHIVE_REOPEN = _Scenario(
    "archive-reopen",
    "退避と、同じ項目を再開して裏の同期で送る操作",
    (_Update("A", "x", 1, local_only=True, kind="reopen"), _Update("B", "y", 2, kind="archive")),
    conflict=False,
    worker_clone="x",
)
_REOPEN_TWO = _Scenario(
    "reopen-two-archived",
    "同じ月の退避済みの別々の項目を、別々のcloneで再開し、片方は裏の同期で送信する",
    (_Update("A", "x", 1, local_only=True, kind="reopen"), _Update("B", "y", 2, kind="reopen")),
    conflict=False,
    worker_clone="x",
    archived=True,
)


@dataclasses.dataclass(frozen=True)
class _Op:
    resource: tuple[str, str]
    writes: bool
    label: str
    lock_file: str | None = None


def _independent(first: _Op, second: _Op) -> bool:
    return first.resource != second.resource or not (first.writes or second.writes)


def _subcommand(args: list[str]) -> str:
    words = iter(args)
    for word in words:
        if word in ("-c", "-C"):
            next(words, None)
        elif not word.startswith("-"):
            return word
    return ""


def _git_op(args: list[str], cwd: object) -> _Op | None:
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
        return _Op(_REMOTE, False, label)
    if subcommand in _REMOTE_WRITES:
        return _Op(_REMOTE, True, label)
    return _Op(("clone", str(pathlib.Path(str(cwd)).resolve())), True, label)


class _Run:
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
        return getattr(_ACTOR, "name", None)

    def before(self, op: _Op) -> None:
        name = self.actor_name()
        if name is None or op.resource not in self._shared:
            return
        if op.lock_file is not None:
            modelcheck.acquire((op.resource, op.lock_file), label=op.label)
            return
        if op.resource != _REMOTE:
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


_ACTOR = threading.local()
_CURRENT: list[_Run | None] = [None]
_LAUNCHES: list[float] = [0, 0.0]


def _worker_files(notes: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    return notes.parent / f"{notes.name}.worker.lock", notes.parent / f"{notes.name}.worker.json"


@pytest.fixture
def scheduled_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def timed(command: list[str], kwargs: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
        started = time.monotonic()
        result = subprocess.run(command, **kwargs)  # noqa: PLW1510
        _LAUNCHES[0] += 1
        _LAUNCHES[1] += time.monotonic() - started
        return result

    def launch(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        run = _CURRENT[0]
        name = None if run is None else run.actor_name()
        if run is None or name is None:
            return timed(command, kwargs)
        op = _git_op(command[1:], kwargs.get("cwd"))
        if op is not None:
            run.before(op)
        if op is None or op.resource != _REMOTE:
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
        run = _CURRENT[0]
        first = not self.is_locked
        resource = ("clone", str(pathlib.Path(self._repo_path).resolve()))
        if run is not None and first:
            run.before(_Op(resource, True, "repo_lockの取得", lock_file=self.lock_file))
        result = real_acquire(self, *args, **kwargs)
        if run is not None and first:
            run.note_lock(self.lock_file, resource, held=True)
        return result

    def release(self: git_sync_lock._RepoLock, force: bool = False) -> None:
        was_locked = self.is_locked
        real_release(self, force)
        run = _CURRENT[0]
        if run is not None and was_locked and not self.is_locked:
            resource = ("clone", str(pathlib.Path(self._repo_path).resolve()))
            run.note_lock(self.lock_file, resource, held=False)

    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-11-19T00:00:00+00:00")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-19T00:00:00+00:00")
    monkeypatch.setattr(filenames, "_first_seq", lambda: getattr(_ACTOR, "first_seq", 1))
    monkeypatch.setattr(background_sync, "_files", _worker_files)
    monkeypatch.setattr(git_command, "_launch", launch)
    monkeypatch.setattr(git_sync_lock._RepoLock, "acquire", acquire)
    monkeypatch.setattr(git_sync_lock._RepoLock, "release", release)


class _Repositories:
    def __init__(self, root: pathlib.Path, scenario: _Scenario, *, initial_files: dict[str, str] | None = None) -> None:
        self.work = root / "work"
        self._pristine = root / "pristine"
        self.remote = git_repository.init_bare_repository(self.work / "origin.git")
        seed = git_repository.init_repository(
            self.work / "seed",
            initial_branch="main",
            origin=str(self.remote),
            files=initial_files or scenario.base_files or {_entry(0): _base_content(0)},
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


def _remote_commit(repositories: _Repositories, run: _Run, update: _Update) -> str:
    run.before(_Op(_REMOTE, True, "別ホストのcommitとpush"))
    clone = repositories.path(update.clone)
    git_repository.run_git(clone, "pull", "--quiet", "--ff-only")
    (clone / update.path).write_text(update.content, encoding="utf-8")
    git_repository.run_git(clone, "commit", "--quiet", "-am", f"update by {update.actor}")
    git_repository.run_git(clone, "push", "--quiet", "origin", "main")
    return "ok"


def _atk_update(repositories: _Repositories, run: _Run, update: _Update) -> str:
    clone = repositories.path(update.clone)
    if update.kind == "archive":
        return "archived" if archive_writer.run(clone, _ARCHIVED_AT) else "not-archived"
    with wi_sync.local_save(update.local_only), wi_sync.DEFAULT_STORAGE.mutation(clone, push_pending=True) as mutation:
        path = update.path
        if update.first_seq is not None:
            _ACTOR.first_seq = update.first_seq
            path = f"{_ENTRY_DIRECTORY}/{_ADDED_SECOND}-{filenames.next_seq(clone, _ADDED_SECOND):03d}.md"
            run.added[update.actor] = path
        run.before(_Op(("clone", str(clone.resolve())), True, f"{path}の書き換え"))
        paths = [path]
        if update.kind == "attach":
            changes = attachments.Changes(added=[(f"{update.actor}.txt", update.content.encode())])
            with changes.applied(clone, pathlib.PurePosixPath(_entry(update.entry)).name):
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


def _shared_resources(repositories: _Repositories, scenario: _Scenario) -> frozenset[tuple[str, str]]:
    users: dict[str, int] = {}
    for update in scenario.updates:
        users[update.clone] = users.get(update.clone, 0) + 1
    if scenario.worker_clone is not None:
        users[scenario.worker_clone] += 1
    clones = {("clone", str(repositories.path(clone).resolve())) for clone, count in users.items() if count > 1}
    return frozenset({_REMOTE, *clones})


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


def _blob_id(content: str) -> str:
    data = content.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _kept(update: _Update, scenario: _Scenario, blobs: set[str]) -> bool:
    merged = _merged_contents(tuple(other for other in scenario.updates if other.path == update.path))
    return any(_blob_id(content) in blobs for content in (update.content, *merged))


def _reachable_blobs(repository: pathlib.Path, ref: str) -> set[str]:
    output = git_repository.git_output(repository, "rev-list", "--objects", ref)
    return {line.split()[0] for line in output.splitlines()}


def _outcome_name(outcome: object) -> str:
    return type(outcome).__name__ if isinstance(outcome, BaseException) else str(outcome)


@dataclasses.dataclass
class _Verdict:
    trace: list[str]
    outcomes: dict[str, str]
    end_state: str = ""
    content_conflict: bool = False
    violations: dict[str, list[str]] = dataclasses.field(default_factory=dict)

    def violate(self, prop: str, message: str) -> None:
        self.violations.setdefault(prop, []).append(message)


def _judge(repositories: _Repositories, scenario: _Scenario, run: _Run) -> _Verdict:
    verdict = _Verdict(list(run.trace), {name: _outcome_name(value) for name, value in run.outcomes.items()})
    writes = [update for update in scenario.updates if update.kind != "archive"]
    for step in run.unlocked:
        verdict.violate("共有cloneの操作はロックの内側", step)
    accepted = {
        update.actor
        for update in writes
        if update.actor in run.commits or (not update.via_atk and verdict.outcomes.get(update.actor) == "ok")
    }
    remote_blobs = _reachable_blobs(repositories.remote, "main")
    local_blobs = {clone: _reachable_blobs(repositories.path(clone), "refs/heads/main") for clone in repositories.clones}
    rebasing = {clone for clone in repositories.clones if git_sync.is_rebase_in_progress(repositories.path(clone))}
    verdict.end_state = (
        ", ".join(f"{name}={verdict.outcomes.get(name, '未終了')}" for name in sorted(verdict.outcomes))
        + f"; rebaseの途中: {','.join(sorted(rebasing)) or 'なし'}"
    )
    for update in scenario.updates:
        outcome = verdict.outcomes.get(update.actor)
        if outcome is None:
            verdict.violate("終了", f"{update.actor}が終わらなかった")
        elif update not in writes:
            continue
        elif update.actor not in accepted:
            if outcome in ("ok", "deferred", "local"):
                verdict.violate("成功は受理を伴う", f"{update.actor}は{outcome}で終わったがcommitしていない")
            written = repositories.path(update.clone) / run.added.get(update.actor, update.path)
            if written.is_file() and written.read_text(encoding="utf-8") == update.content:
                verdict.violate(
                    "受理前の失敗は変更を残さない", f"{update.actor}は{outcome}で終わったが本文が書き換わったまま残る"
                )
        else:
            if not _kept(update, scenario, remote_blobs | local_blobs[update.clone]):
                verdict.violate("受理した更新を失わない", f"{update.actor}の更新がremoteにも{update.clone}のmainにも無い")
            if outcome == "ok" and not _kept(update, scenario, remote_blobs):
                verdict.violate("成功した更新はremoteにある", f"{update.actor}は成功で終わったが更新がremoteに無い")
    for update in scenario.updates:
        outcome_value = run.outcomes.get(update.actor)
        if not update.via_atk or isinstance(outcome_value, str):
            continue
        if isinstance(outcome_value, git_sync.RebaseInProgressError):
            if update.clone not in rebasing:
                verdict.violate("拒否はrebaseの途中に限る", f"{update.actor}は{update.clone}がrebaseの途中でない時に拒否された")
            continue
        own = [index for index, step in enumerate(run.trace) if step.startswith(f"{update.actor}: ")]
        contended = bool(own) and any(
            written and not run.trace[index].startswith(f"{update.actor}: ")
            for index, written in enumerate(run.remote_writes)
            if own[0] <= index <= own[-1]
        )
        if not contended:
            verdict.violate("競合が無い操作は成功する", f"{update.actor}は他の主体がremoteを変えていない間に失敗した")
    for clone in sorted(rebasing):
        if not any(
            update.clone == clone and verdict.outcomes.get(update.actor) in {"CalledProcessError", "DivergenceError"}
            for update in scenario.updates
        ) and not (clone == scenario.worker_clone and verdict.outcomes.get("W") == "recovery-required"):
            verdict.violate("rebaseの停止は報告される", f"{clone}がrebaseの途中だが、失敗を返した主体が無い")
    if not scenario.conflict:
        refused = sorted(update.actor for update in writes if update.actor not in accepted)
        unpushed = sorted(
            update.actor
            for update in scenario.updates
            if update.actor in accepted and not update.local_only and not _kept(update, scenario, remote_blobs)
        )
        if refused or unpushed or rebasing:
            verdict.violate(
                "性質1（操作の終了時）",
                f"受理前に失敗: {refused}、受理したがremoteに無い: {unpushed}、rebaseの途中: {sorted(rebasing)}",
            )
    unsynced = {clone for clone in repositories.clones if clone in rebasing or local_blobs[clone] - remote_blobs}
    _follow_up(repositories, scenario, unsynced, verdict)
    remote_blobs = _reachable_blobs(repositories.remote, "main")
    for update in scenario.updates:
        if update.actor not in accepted:
            continue
        if not _kept(update, scenario, remote_blobs | _reachable_blobs(repositories.path(update.clone), "refs/heads/main")):
            verdict.violate("受理した更新を失わない（後続の同期の後）", f"{update.actor}の更新が失われた")
        elif not scenario.conflict and not _kept(update, scenario, remote_blobs):
            verdict.violate("性質1（後続の同期の後）", f"受理した{update.actor}の更新がremoteに無い")
    for actor in sorted(run.added.keys() & accepted):
        entry = git_repository.git_output(repositories.remote, "ls-tree", "main", "--", run.added[actor])
        if _blob_id(next(update.content for update in scenario.updates if update.actor == actor)) not in entry:
            verdict.violate("追加したWIは示した名前で残る", f"{actor}が追加した{run.added[actor]}がremoteに無い")
    _judge_content_conflict(repositories, scenario, run, verdict)
    if any(update.kind == "reopen" for update in scenario.updates):
        _judge_archive(repositories, scenario, accepted, verdict)
    return verdict


def _judge_archive(repositories: _Repositories, scenario: _Scenario, accepted: set[str], verdict: _Verdict) -> None:
    remote = repositories.remote
    files = set(git_repository.git_output(remote, "ls-tree", "-r", "--name-only", "main", "--", _ENTRY_DIRECTORY).splitlines())
    ledger = git_repository.run_git(remote, "show", "main:wi-archive/202611.json", check=False).stdout
    archived = {record["path"] for record in json.loads(ledger or "{}").values()}
    reopened = {update.path for update in scenario.updates if update.kind == "reopen" and update.actor in accepted}
    if files & archived or files | archived != scenario.base_files.keys() or not reopened <= files:
        verdict.violate(
            "再開した項目は元のパスだけにある", f"元のパス: {sorted(files)}、台帳: {sorted(archived)}、再開: {sorted(reopened)}"
        )


def _judge_content_conflict(repositories: _Repositories, scenario: _Scenario, run: _Run, verdict: _Verdict) -> None:
    blind = [
        update
        for update in scenario.updates
        if update.actor in run.commits
        and update.kind not in ("attach", "archive", "reopen")
        and update.first_seq is None
        and git_repository.git_output(repositories.path(update.clone), "show", f"{run.commits[update.actor]}^:{update.path}")
        == _base_content(update.entry).strip()
    ]
    for entry in sorted({update.entry for update in blind}):
        rivals = [update for update in blind if update.entry == entry]
        if len(rivals) < 2:
            continue
        verdict.content_conflict = True
        if merged := _merged_contents(tuple(rivals)):
            tip = git_repository.run_git(repositories.remote, "show", f"main:{_entry(entry)}").stdout
            if tip not in merged:
                verdict.violate("性質2（合成した時は両方の更新が残る）", f"共有先の項目{entry}が両方の更新を持たない: {tip!r}")
            continue
        if not any(
            git_sync.is_rebase_in_progress(repositories.path(update.clone))
            and git_repository.git_output(repositories.path(update.clone), "ls-files", "--unmerged", "--", update.path)
            for update in rivals
        ):
            verdict.violate(
                "性質2（内容の衝突で止まる）",
                f"{'と'.join(update.actor for update in rivals)}が項目{entry}を互いの更新を見ずに書き換えたが、"
                "後続の同期の後に競合を保ったrebaseの途中で止まったcloneが無い",
            )


def _tracked_bytes(clone: pathlib.Path) -> tuple[str, dict[str, bytes]]:
    head = git_repository.git_output(clone, "rev-parse", "HEAD")
    files = {str(path.relative_to(clone)): path.read_bytes() for path in sorted((clone / _ENTRY_DIRECTORY).glob("*.md"))}
    return head, files


def _follow_up(repositories: _Repositories, scenario: _Scenario, unsynced: set[str], verdict: _Verdict) -> None:
    for clone in sorted(unsynced):
        path = repositories.path(clone)
        if clone == scenario.worker_clone and not git_sync.is_rebase_in_progress(path):
            reached = background_sync.run(path)
            if not reached and not (scenario.conflict and git_sync.is_rebase_in_progress(path)):
                verdict.violate("後続の同期", f"{clone}の裏の同期が共有先へ到達しなかった")
        with wi_sync.repo_lock(path):
            if clone != scenario.worker_clone and not git_sync.is_rebase_in_progress(path):
                try:
                    wi_sync.push_pending_commits(path)
                    wi_sync.pull(path)
                except subprocess.CalledProcessError as error:
                    if not (scenario.conflict and git_sync.is_rebase_in_progress(path)):
                        verdict.violate("後続の同期", f"{clone}の同期が{error!r}")
                except Exception as error:  # noqa: BLE001  # 試験の判定。予期しない失敗も性質違反として記録する
                    verdict.violate("後続の同期", f"{clone}の同期が{error!r}")
            if not git_sync.is_rebase_in_progress(path):
                continue
            before = _tracked_bytes(path)
            for operation in (wi_sync.pull, wi_sync.push_pending_commits):
                try:
                    operation(path)
                except git_sync.RebaseInProgressError:
                    pass
                except Exception as error:  # noqa: BLE001  # 試験の判定。予期しない失敗も性質違反として記録する
                    verdict.violate("性質2（rebaseの途中は拒否）", f"{clone}の{operation.__name__}が{error!r}")
                else:
                    verdict.violate("性質2（rebaseの途中は拒否）", f"{clone}の{operation.__name__}が拒否しなかった")
                if _tracked_bytes(path) != before:
                    verdict.violate("性質2（rebaseの途中は拒否）", f"{clone}の{operation.__name__}がHEADか本文を変えた")


@dataclasses.dataclass
class _Exploration:
    scenario: _Scenario
    schedules: int = 0
    seconds: float = 0.0
    truncated: bool = False
    verdicts: list[_Verdict] = dataclasses.field(default_factory=list)

    def counterexamples(self, prop: str) -> list[_Verdict]:
        return [verdict for verdict in self.verdicts if prop in verdict.violations]

    def violated(self) -> set[str]:
        return {prop for verdict in self.verdicts for prop in verdict.violations}


def _schedules(
    repositories: _Repositories,
    scenario: _Scenario,
    *,
    update_fn: Callable[[_Repositories, _Run, _Update], str] | None = None,
) -> Iterator[_Run]:
    shared = _shared_resources(repositories, scenario)
    run = _Run(shared, repositories.remote)

    def setup() -> None:
        nonlocal run
        repositories.reset()
        run = _Run(shared, repositories.remote)
        _CURRENT[0] = run

    def actor(update: _Update) -> str:
        _ACTOR.name = update.actor
        perform = update_fn or (_atk_update if update.via_atk else _remote_commit)
        return perform(repositories, run, update)

    def worker() -> str:
        _ACTOR.name = "W"
        assert scenario.worker_clone is not None
        notes = repositories.path(scenario.worker_clone)
        if background_sync.run(notes):
            return "synced"
        return str(background_sync.read_status(notes).get("state") or "unknown")

    def as_op(step: modelcheck.Step) -> _Op:
        if step.kind == "acquire":
            resource, _ = cast("tuple[tuple[str, str], str]", step.resource)
        else:
            resource = cast("tuple[str, str]", step.resource)
        return _Op(resource, step.effective_write, step.label or "")

    actors: dict[str, Callable[[], str]] = {update.actor: functools.partial(actor, update) for update in scenario.updates}
    if scenario.worker_clone is not None:
        actors["W"] = worker
    explorer = modelcheck.ThreadExplorer(
        actors,
        setup,
        step_timeout=_STEP_TIMEOUT_SECONDS,
        count_equivalent=True,
        backtrack_by="planned",
        independent=lambda a, b: (
            _independent(as_op(a), as_op(b))
            and not (
                scenario.worker_clone is not None
                and a.actor != b.actor
                and ((as_op(a).resource == _REMOTE) != (as_op(b).resource == _REMOTE))
            )
        ),
    )
    results = iter(explorer)
    while True:
        try:
            result = next(results)
        except StopIteration:
            return
        except modelcheck.StepTimeoutError as error:
            if error.unfinished_actors:
                pytest.exit(str(error), returncode=1)
            raise
        finally:
            _CURRENT[0] = None
        assert not result.deadlock, f"全ての主体がロック待ちで止まった: {result.blocked}"
        run.trace = [f"{step.actor}: {step.label}" for step in result.steps]
        run.remote_writes = [step.resource == _REMOTE and step.effective_write for step in result.steps]
        run.outcomes = {**result.returns, **result.exceptions}
        yield run


def _explore(root: pathlib.Path, scenario: _Scenario, *, stop_on_violation: bool = False) -> _Exploration:
    started = time.monotonic()
    _LAUNCHES[:] = [0, 0.0]
    repositories = _Repositories(root, scenario)
    exploration = _Exploration(scenario)
    for run in _schedules(repositories, scenario):
        exploration.schedules += 1
        verdict = _judge(repositories, scenario, run)
        exploration.verdicts.append(verdict)
        if exploration.schedules % 20 == 0:
            print(
                f"{scenario.key}: {exploration.schedules}通り、{time.monotonic() - started:.0f}秒", file=sys.stderr, flush=True
            )
        if stop_on_violation and set(verdict.violations) - _KNOWN_FINDINGS.get(scenario.key, set()):
            exploration.truncated = True
            break
    exploration.seconds = time.monotonic() - started
    return exploration


def _summary(exploration: _Exploration) -> str:
    lines = [
        f"{exploration.scenario.name}: 順序{exploration.schedules}通り"
        f"{'（違反で打ち切り）' if exploration.truncated else ''}、{exploration.seconds:.1f}秒"
        f"（製品コードのGit起動{_LAUNCHES[0]:.0f}回・{_LAUNCHES[1]:.1f}秒）、"
        f"内容が衝突した順序{sum(verdict.content_conflict for verdict in exploration.verdicts)}通り、"
        f"違反した性質: {sorted(exploration.violated()) or 'なし'}"
    ]
    states: dict[str, int] = {}
    for verdict in exploration.verdicts:
        states[verdict.end_state] = states.get(verdict.end_state, 0) + 1
    lines.extend(f"  終了状態 {count}通り: {state}" for state, count in sorted(states.items(), key=lambda item: -item[1]))
    for prop in sorted(exploration.violated()):
        groups: dict[str, list[_Verdict]] = {}
        for verdict in exploration.counterexamples(prop):
            groups.setdefault("; ".join(verdict.violations[prop]), []).append(verdict)
        for message, verdicts in groups.items():
            lines.append(f"- {prop}（{len(verdicts)}通り）: {message}")
            lines.append(f"  結果: {verdicts[0].outcomes}")
            lines.extend(f"  {step}" for step in verdicts[0].trace)
    return "\n".join(lines)


_SCENARIOS = (
    _SEPARATE_CLONES,
    _SHARED_CLONE,
    _CONFLICT,
    _CONFLICT_WITH_SHARED_CLONE,
    _ATTACH,
    _MERGE,
    _WORKER_EXTERNAL,
    _WORKER_CONFLICT,
    _WORKER_MERGE,
    _SAME_SECOND_ADD,
    _ARCHIVE_REOPEN,
    _REOPEN_TWO,
)
_KNOWN_FINDINGS: dict[str, set[str]] = {}

_MODE = os.environ.get("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "")
_EXPLORATIONS: dict[str, _Exploration] = {}
pytestmark = list(HEAVY_SCENARIO_MARKS)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    # 試験ごとのskipにすると、変数を忘れてこのファイルだけを起動した時に、1件も確かめずに終了0になる。
    # 読み込みの時に飛ばすと、変異の定義を集められない。 pyfltr: allow-comment(判断の理由)
    del metafunc
    if _MODE not in ("all", "first"):
        pytest.skip(
            "全ての順序を実Gitで実行する重い検査のため通常の試験から外す。"
            "実行方法は.claude/skills/git-sync-interleavings/SKILL.md"
        )


def _rebase_prefers_local(real: Callable[..., None]) -> Callable[..., None]:
    def integrate(private_notes: pathlib.Path, *, run_git: Callable[..., None] = git_sync._run_git, **options: Any) -> None:
        def prefer_local(args: list[str], cwd: pathlib.Path, **kwargs: object) -> None:
            if "rebase" in args:
                index = args.index("rebase") + 1
                args = [*args[:index], "-Xtheirs", *args[index:]]
            run_git(args, cwd, **kwargs)

        real(private_notes, run_git=prefer_local, **options)

    return integrate


def _unlocked_tracking(real: Callable[..., None]) -> Callable[..., None]:
    def fetch(transfer: background_sync._Transfer) -> None:
        git_command.output(["rev-parse", "@{u}"], transfer.notes)
        real(transfer)

    return fetch


def _shared_total(real: Callable[..., dict[pathlib.Path, bytes]]) -> Callable[..., dict[pathlib.Path, bytes]]:
    def checked(folder: pathlib.Path, *args: Any, **kwargs: Any) -> dict[pathlib.Path, bytes]:
        return {
            **real(folder, *args, **kwargs),
            folder.parent / "cumulative-bytes": f"{getattr(_ACTOR, 'name', '')}\n".encode(),
        }

    return checked


def _keep_ledger(real: Callable[..., dict[str, Any] | None]) -> Callable[..., dict[str, Any] | None]:
    def merge_month(notes: pathlib.Path, month: str, conflicts: set[str]) -> dict[str, Any] | None:
        merged = real(notes, month, conflicts)
        if merged is not None:
            ledger = f"wi-archive/{month}.json"
            merged[ledger] = git_repository.run_git(notes, "show", f"HEAD:{ledger}").stdout
        return merged

    return merge_month


MUTANTS = Mutants(
    "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "rebase-prefers-local",
            "rebaseで、内容の衝突を手元の内容で自動で解決する。",
            "性質2（内容の衝突で止まる）",
            (Swap(git_sync, "integrate_upstream", _rebase_prefers_local),),
            ("test_every_interleaving_keeps_sync_contract[conflict]",),
        ),
        Mutant(
            "unlocked-worker-tracking",
            "裏の同期の受信の時に、排他の外で追跡refを読む。",
            "共有cloneの操作はロックの内側",
            (Swap(background_sync._Transfer, "fetch", _unlocked_tracking),),
            ("test_every_interleaving_keeps_sync_contract[worker-external]",),
        ),
        Mutant(
            "merge-takes-local",
            "競合したWIの合成で、手元の内容をそのまま返す。",
            "性質2（合成した時は両方の更新が残る）",
            (Swap(entry_merge, "merge", lambda _real: lambda _path, _base, _upstream, local: local),),
            ("test_every_interleaving_keeps_sync_contract[merge]",),
        ),
        Mutant(
            "shared-attachment-total",
            "添付の保存のたびに、全WIで1つのファイルも書き換える。",
            "性質1（操作の終了時）",
            (Swap(attachments, "_checked_additions", _shared_total),),
            ("test_every_interleaving_keeps_sync_contract[attach-separate-clones]",),
        ),
        Mutant(
            "first-seq-always-one",
            "新しいWIの最初の連番を、常に1にする。",
            "追加したWIは示した名前で残る",
            (Swap(filenames, "_first_seq", lambda _real: lambda: 1),),
            ("test_every_interleaving_keeps_sync_contract[same-second-add]",),
        ),
        Mutant(
            "archive-conflict-stops",
            "退避と再開が重なった競合を、何も合成しない（裏の同期がrebaseの途中で止まる）。",
            "性質1（操作の終了時）",
            (Swap(archive_merge, "resolve", lambda _real: lambda _notes, conflicts: set(conflicts)),),
            ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        ),
        Mutant(
            "reopened-stays-archived",
            "再開と退避を合成した後も、上流の台帳をそのまま残す。",
            "再開した項目は元のパスだけにある",
            (Swap(archive_merge, "_merge_month", _keep_ledger),),
            ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        ),
    ),
    {"AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS": "first"},
)


@pytest.fixture(name="mutant")
def _mutant(request: pytest.FixtureRequest) -> None:
    MUTANTS.apply(request)


def _explored(tmp_path: pathlib.Path, scenario: _Scenario) -> _Exploration:
    if scenario.key not in _EXPLORATIONS:
        exploration = _explore(tmp_path, scenario, stop_on_violation=_MODE == "first")
        print(_summary(exploration))
        _EXPLORATIONS[scenario.key] = exploration
    return _EXPLORATIONS[scenario.key]


@pytest.mark.usefixtures("scheduled_git", "mutant")
@pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda s: s.key)
def test_every_interleaving_keeps_sync_contract(tmp_path: pathlib.Path, scenario: _Scenario) -> None:
    exploration = _explored(tmp_path, scenario)
    unexpected = exploration.violated() - _KNOWN_FINDINGS.get(scenario.key, set())
    assert not unexpected, _summary(exploration)
    if scenario.conflict or _merged_contents(scenario.updates):
        assert any(verdict.content_conflict for verdict in exploration.verdicts), (
            "内容が衝突する順序を1つも実行しなかったため、性質2（内容の衝突で止まる）を確かめていない\n" + _summary(exploration)
        )


@pytest.mark.usefixtures("scheduled_git", "mutant")
def test_separate_clones_publish_every_update_by_operation_end(tmp_path: pathlib.Path) -> None:
    exploration = _explored(tmp_path, _SEPARATE_CLONES)
    assert "性質1（操作の終了時）" not in exploration.violated(), _summary(exploration)
