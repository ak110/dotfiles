import contextlib
import contextvars
import dataclasses
import datetime
import functools
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from typing import Literal

import filelock

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import legacy as _atk_wi_legacy
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk.wi import restore

_LOCAL_SAVE = contextvars.ContextVar("wi-local-save", default=False)


@contextlib.contextmanager
def local_save(enabled: bool) -> Generator[None]:
    token = _LOCAL_SAVE.set(enabled)
    try:
        yield
    finally:
        _LOCAL_SAVE.reset(token)


@dataclasses.dataclass(frozen=True)
class Storage:
    local_only: bool = False
    lock_timeout: float | None = None

    @contextlib.contextmanager
    def mutation(
        self,
        private_notes: pathlib.Path,
        *,
        push_pending: bool = False,
        skip_push: bool = False,
    ) -> Generator[Mutation]:
        with repo_lock(private_notes, timeout=self.lock_timeout):
            ensure_mutation_allowed(private_notes)
            restore.save_interrupted(private_notes)
            if not self.local_only:
                if push_pending and not skip_push:
                    push_pending_commits(private_notes)
                pull(private_notes)
            yield Mutation(private_notes, skip_push=self.local_only or skip_push)


@dataclasses.dataclass(frozen=True)
class Mutation:
    private_notes: pathlib.Path
    skip_push: bool

    def commit_guarded(self, message: str, rel_paths: Iterable[str], verify_upstream: Callable[[], None]) -> None:
        commit_guarded(self.private_notes, message, rel_paths, verify_upstream)

    def commit(
        self,
        message: str,
        rel_paths: Iterable[str],
        *,
        exclusive_claim: bool = False,
        claim_originals: Mapping[pathlib.Path, ClaimOriginal] | None = None,
        diagnose_commit_identity: bool = False,
    ) -> int | None:
        if exclusive_claim:
            return commit_and_push(
                self.private_notes,
                message,
                rel_paths,
                skip_push=self.skip_push,
                exclusive_claim=True,
                claim_originals=claim_originals,
                diagnose_commit_identity=diagnose_commit_identity,
            )
        return commit_and_push(
            self.private_notes,
            message,
            rel_paths,
            skip_push=self.skip_push,
            diagnose_commit_identity=diagnose_commit_identity,
        )


DEFAULT_STORAGE = Storage()


def has_remote(private_notes: pathlib.Path) -> bool:
    return _atk_git_sync.has_remote(private_notes)


def init_local_private_notes_repo(root: pathlib.Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    run_git(["init"], cwd=root)
    _file_lock.ensure_plan_lock_ignored(root / "plans" / ".agent-toolkit-plan-create.lock")
    run_git(["add", "-A"], cwd=root)
    run_git(
        [
            "-c",
            "user.email=agent-toolkit@localhost",
            "-c",
            "user.name=agent-toolkit",
            "commit",
            "--allow-empty",
            "-m",
            "chore: initialize local private-notes repository",
        ],
        cwd=root,
    )


def ensure_environment(home: pathlib.Path) -> pathlib.Path:
    """環境変数が未設定で`~/private-notes/`もなく、保存先にWIも計画もない場合は、保存先の場所と既存のprivate-notesを使う
    設定方法を標準エラーへ警告する。
    既存のキューが別の場所にあるエンドユーザーが、空の保存先の結果をキューが空であることと取り違えないためである。
    pyfltr: allow-comment(判断の理由)
    """
    root = _private_notes.default_private_notes(home)
    if not root.exists():
        if _private_notes.private_notes_override() is not None:
            _outcome.report_failure(
                f"WI保存ディレクトリが見つからない: {root}",
                next_action="環境変数AGENT_TOOLKIT_PRIVATE_NOTESの値を実在するディレクトリへ直すか、"
                "未設定にして省略時の保存先を使ってから再実行する",
            )
            sys.exit(1)
        init_local_private_notes_repo(root)
    _file_lock.ensure_plan_lock_ignored(root / "plans" / ".agent-toolkit-plan-create.lock")
    migrate_legacy_layout(root)
    if _private_notes.private_notes_override() is None and not (home / "private-notes").exists() and _has_no_items(root):
        _outcome.report_warning(
            f"省略時の保存先へ自動生成したローカル管理用のprivate-notesを使っている（WIと処理対象WI一覧は0件）: {root}",
            next_action="既存のprivate-notesを使う場合は、環境変数AGENT_TOOLKIT_PRIVATE_NOTESへそのパスを設定するか"
            "~/private-notesへ配置して再実行してください。この保存先を使い続ける場合は対応不要で、処理は継続しました。"
            f"AGENT_TOOLKIT_PRIVATE_NOTES={root}を設定すると、この警告は出力されなくなります",
        )
    return root


def _has_no_items(root: pathlib.Path) -> bool:
    for month in root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]"):
        try:
            with os.scandir(month) as entries:
                if any(os.path.normcase(entry.name).endswith(".md") for entry in entries):
                    return False
        except OSError:
            continue
    return not any(next((root / directory).rglob("*.md"), None) is not None for directory in _plan_locations.PLAN_DIRECTORIES)


def run_git(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
    _git_command.run_quiet(args, cwd, forward_error_output=forward_error_output)


def migrate_legacy_layout(private_notes: pathlib.Path) -> None:
    _atk_wi_legacy.migrate_legacy_layout(
        private_notes,
        repo_lock_fn=repo_lock,
        pull_fn=pull,
        commit_fn=commit_and_push,
    )


PULL_MIN_INTERVAL_SECONDS = 30.0


_TERMINAL_COMMIT_SUBJECT = re.compile(
    r"^chore: process (?P<count>[1-9][0-9]*) (?P<noun>entry|entries) \((?P<outcome>adopted|rejected)\)$"
)


_PROCESSING_TIMESTAMP_PREFIX = "- 処理日時: "


def _normalized_terminal_content(content: str, *, has_adoption_time: bool = False) -> str | None:
    lines = content.splitlines(keepends=True)
    logical_lines = [line.rstrip("\r\n") for line in lines]
    headings = [index for index, line in enumerate(logical_lines) if line == "## 処理結果"]
    timestamps = [index for index, line in enumerate(logical_lines) if line.startswith(_PROCESSING_TIMESTAMP_PREFIX)]
    if not headings or len(timestamps) != 1 or timestamps[0] <= headings[-1]:
        return None
    timestamp_index = timestamps[0]
    timestamp = logical_lines[timestamp_index].removeprefix(_PROCESSING_TIMESTAMP_PREFIX)
    try:
        datetime.datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    line_ending = lines[timestamp_index][len(logical_lines[timestamp_index]) :]
    lines[timestamp_index] = _PROCESSING_TIMESTAMP_PREFIX + line_ending
    if has_adoption_time:
        header = logical_lines[1 : logical_lines.index("---", 1)]
        field = f"adopted_at: '{timestamp}'"
        if header.count(field) != 1:
            return None
        index = header.index(field) + 1
        lines[index] = lines[index].replace(timestamp, "")
    return "".join(lines)


def _git_file_content(private_notes: pathlib.Path, revision_path: str) -> str:
    result = _git_command.run(
        ["show", revision_path],
        private_notes,
        check=True,
        capture_output=True,
        text=True,
    )
    assert isinstance(result.stdout, str)
    return result.stdout


def _terminal_commit_is_redundant(private_notes: pathlib.Path, commit: str) -> bool:
    subject = _git_command.output(["show", "-s", "--format=%s", commit], private_notes)
    match = _TERMINAL_COMMIT_SUBJECT.fullmatch(subject)
    if match is None:
        return False
    count = int(match.group("count"))
    if (count == 1) != (match.group("noun") == "entry"):
        return False
    raw_outcome = match.group("outcome")
    if raw_outcome not in ("adopted", "rejected"):
        return False
    outcome: Literal["adopted", "rejected"] = raw_outcome
    output = _git_command.optional_stdout(
        ["diff-tree", "--no-commit-id", "--name-status", "-z", "-r", "--no-renames", commit],
        private_notes,
    )
    if output is None:
        return False
    changes = output.removesuffix("\0").split("\0") if output else []
    if len(changes) % 2:
        return False
    pairs = tuple(zip(changes[::2], changes[1::2], strict=True))
    if len(pairs) == count and all(status == "M" for status, _ in pairs):
        for _status, relative in pairs:
            path = pathlib.PurePosixPath(relative)
            if len(path.parts) != 3 or path.suffix != ".md":
                return False
            before = parse_frontmatter(_git_file_content(private_notes, f"{commit}^:{relative}"))
            local = _git_file_content(private_notes, f"{commit}:{relative}")
            upstream = _git_file_content(private_notes, f"@{{u}}:{relative}")
            local_metadata = parse_frontmatter(local)
            upstream_metadata = parse_frontmatter(upstream)
            if (
                before is None
                or before[0].get("state") not in WI_ACTIVE_STATES
                or local_metadata is None
                or local_metadata[0].get("state") != outcome
                or upstream_metadata is None
                or upstream_metadata[0].get("state") != outcome
            ):
                return False
            has_adoption_time = (
                outcome == "adopted" and local_metadata[0].get("type") == "awi" and "adopted_at" in local_metadata[0]
            )
            normalized = _normalized_terminal_content(local, has_adoption_time=has_adoption_time)
            if normalized is None or normalized != _normalized_terminal_content(upstream, has_adoption_time=has_adoption_time):
                return False
        return True
    removed: dict[str, str] = {}
    added: dict[str, str] = {}
    for status, relative in zip(changes[::2], changes[1::2], strict=True):
        path = pathlib.PurePosixPath(relative)
        if len(path.parts) != 2 or path.suffix != ".md":
            return False
        state, filename = path.parts
        if status == "D" and state in WI_ACTIVE_STATES:
            removed[filename] = relative
        elif status == "A" and state == outcome:
            added[filename] = relative
        else:
            return False
    if len(changes) != count * 4 or len(removed) != count or removed.keys() != added.keys():
        return False

    for filename, destination in added.items():
        source = removed[filename]
        source_result = _git_command.run(
            ["cat-file", "-e", f"@{{u}}:{source}"],
            private_notes,
            capture_output=True,
            text=True,
        )
        if source_result.returncode == 0:
            return False
        local_content = _git_file_content(private_notes, f"{commit}:{destination}")
        upstream_content = _git_file_content(private_notes, f"@{{u}}:{destination}")
        local_normalized = _normalized_terminal_content(local_content)
        if local_normalized is None or local_normalized != _normalized_terminal_content(upstream_content):
            return False
    return True


def _redundant_terminal_divergence(private_notes: pathlib.Path) -> bool:
    try:
        commits = _git_command.lines(["rev-list", "--reverse", "@{u}..HEAD"], private_notes)
        if not commits:
            return False
        return all(_terminal_commit_is_redundant(private_notes, commit) for commit in commits)
    except OSError, subprocess.SubprocessError, UnicodeError:
        return False


def pull(private_notes: pathlib.Path, *, before_update: Callable[[], None] | None = None) -> None:
    assert_repo_lock_held(private_notes)
    if _LOCAL_SAVE.get():
        ensure_mutation_allowed(private_notes)
        return
    pull_remote(private_notes, before_update=before_update)
    _atk_wi_legacy.migrate_legacy_layout(
        private_notes,
        repo_lock_fn=lambda _notes: contextlib.nullcontext(),
        pull_fn=lambda _notes: None,
        commit_fn=commit_and_push,
    )


def pull_remote(private_notes: pathlib.Path, *, before_update: Callable[[], None] | None = None) -> None:
    assert_repo_lock_held(private_notes)
    _atk_git_sync.pull(
        private_notes,
        run_git=run_git,
        redundant_divergence=_redundant_terminal_divergence,
        before_update=before_update,
    )


def pull_with_recent_reuse(private_notes: pathlib.Path, *, force_pull: bool = False) -> None:
    assert_repo_lock_held(private_notes)
    _atk_git_sync.ensure_not_rebasing(private_notes)
    if force_pull or not pulled_recently(private_notes):
        pull(private_notes)


def ensure_mutation_allowed(private_notes: pathlib.Path) -> None:
    _atk_git_sync.ensure_not_rebasing(private_notes)


def assert_repo_lock_held(private_notes: pathlib.Path) -> None:
    _atk_git_sync.assert_repo_lock_held(private_notes)


def repo_lock_path(repo_path: pathlib.Path) -> pathlib.Path:
    return _atk_git_sync.repo_lock_path(repo_path)


def repo_lock(repo_path: pathlib.Path, *, timeout: float | None = None) -> filelock.FileLock:
    """リモートと通信するgit操作は短時間で終わる保証がなく、無期限の待機は保持者の停止を待つ全主体へ広げる。
    pyfltr: allow-comment(判断の理由)
    """
    return _atk_git_sync.repo_lock(repo_path, timeout=timeout)


def commit_and_push(
    private_notes: pathlib.Path,
    message: str,
    rel_paths: Iterable[str],
    *,
    skip_push: bool = False,
    exclusive_claim: bool = False,
    claim_originals: Mapping[pathlib.Path, ClaimOriginal] | None = None,
    diagnose_commit_identity: bool = False,
) -> int | None:
    push_pending_fn = push_pending_commits
    if exclusive_claim:
        before = _git_command.output(["rev-parse", "HEAD"], private_notes)
        push_pending_fn = functools.partial(_push_claim, before=before, originals=claim_originals or {})
    return _atk_git_sync.commit_and_push(
        private_notes,
        message,
        rel_paths,
        skip_push=skip_push or _LOCAL_SAVE.get(),
        diagnose_commit_identity=diagnose_commit_identity,
        run_git=run_git,
        push_pending_fn=push_pending_fn,
    )


def ensure_guarded_update_clean(private_notes: pathlib.Path) -> None:
    if has_remote(private_notes) and _atk_git_sync.is_worktree_dirty(private_notes):
        raise _atk_git_sync.GitSyncError(
            Check.DATA.explain("private-notesに未保存の変更があるため変更を開始できません"),
            next_action="`git status`で既存の変更を確かめて保存した後に同じ操作を実行する",
        )


def commit_guarded(
    private_notes: pathlib.Path, message: str, rel_paths: Iterable[str], verify_upstream: Callable[[], None]
) -> None:
    assert_repo_lock_held(private_notes)
    upstream = has_remote(private_notes)
    before = _git_command.output(["rev-parse", "HEAD"], private_notes)

    def push_guarded(notes: pathlib.Path) -> None:
        def integrate(_error: subprocess.CalledProcessError) -> bool:
            verify_upstream()
            run_git([*_atk_git_sync.REBASE, "@{u}"], notes, forward_error_output=False)
            return True

        try:
            _atk_git_sync.push_with_retry(
                lambda: run_git(["push"], notes, forward_error_output=False),
                lambda: _atk_git_sync.upstream_advanced(notes, run_git=run_git),
                integrate,
                lambda: _atk_git_sync.remote_contains_head(notes, run_git=run_git),
            )
        except Exception, KeyboardInterrupt:
            if _atk_git_sync.is_rebase_in_progress(notes):
                run_git(["rebase", "--abort"], notes)
            run_git(["reset", "--keep", before], notes)
            raise

    _atk_git_sync.commit_and_push(
        private_notes, message, rel_paths, skip_push=not upstream, run_git=run_git, push_pending_fn=push_guarded
    )


@dataclasses.dataclass(frozen=True)
class ClaimOriginal:
    content: bytes
    index: str | None


def claim_snapshot(private_notes: pathlib.Path, paths: Iterable[pathlib.Path]) -> dict[pathlib.Path, ClaimOriginal]:
    targets = list(paths)
    relative = {path.relative_to(private_notes).as_posix(): path for path in targets}
    staged = _git_command.optional_stdout(["ls-files", "-s", "-z", "--", *relative], private_notes) if relative else None
    index: dict[str, str | None] = {} if staged is None else dict.fromkeys(relative, "")
    for record in (staged or "").split("\0"):
        meta, _, name = record.partition("\t")
        if name:
            mode, oid, _stage = meta.split()
            index[name] = f"{mode},{oid}"
    return {path: ClaimOriginal(path.read_bytes(), index.get(name)) for name, path in relative.items()}


def _withdraw_claim(private_notes: pathlib.Path, before: str, originals: Mapping[pathlib.Path, ClaimOriginal]) -> None:
    if not originals:
        run_git(["reset", "--keep", before], private_notes)
        return
    run_git(["reset", "--soft", before], private_notes)
    for path, original in originals.items():
        relative = path.relative_to(private_notes).as_posix()
        if original.index:
            run_git(["update-index", "--cacheinfo", f"{original.index},{relative}"], private_notes)
        elif original.index == "":
            run_git(["update-index", "--force-remove", "--", relative], private_notes)
        path.write_bytes(original.content)


def _push_claim(private_notes: pathlib.Path, *, before: str, originals: Mapping[pathlib.Path, ClaimOriginal]) -> int | None:
    """拒否の後にrebaseして送り直すと、取得時にinboxだった根拠を再検証できないので送り直さない。
    拒否された着手のcommitを残すと、後の別の操作のpushで公開され、失敗を受け取った担当の知らない処理中の項目になる。
    pyfltr: allow-comment(判断の理由)
    """
    if not has_remote(private_notes):
        return None
    try:
        run_git(["push"], private_notes)
    except subprocess.CalledProcessError as error:
        if not _atk_git_sync.push_refused(error):
            raise
        _withdraw_claim(private_notes, before, originals)
        _outcome.report_failure(
            "着手のpushをremoteが拒否したため、今回の着手を取り消した",
            next_action="同じ操作を再実行する。別の担当が先に着手していれば、その項目は選び直す",
        )
        _atk_git_sync.mark_reported(error)
        raise
    return 0


def push_pending_commits(private_notes: pathlib.Path) -> int | None:
    if _LOCAL_SAVE.get():
        return 0
    return _atk_git_sync.push_pending_commits(
        private_notes,
        run_git=run_git,
        redundant_divergence=_redundant_terminal_divergence,
    )


def notify_unpushed_commits_if_any(private_notes: pathlib.Path) -> bool:
    """件数の取得から報告までを`repo_lock`の排他区間で行う。
    別プロセスがロック内でcommitしてからpushするまでの一時的な状態を、同期未達として報告しないためである。
    pyfltr: allow-comment(判断の理由)
    """
    with repo_lock(private_notes):
        count = _atk_git_sync.pending_commit_count(private_notes)
        if count is None or count == 0:
            return False
        if _atk_git_sync.push_was_deferred(private_notes):
            return True
        resolved = private_notes.resolve()
        _outcome.report_warning(
            f"private-notesに未pushのcommitが{count}件残る。操作自体は完了している。",
            next_action=f"`git -C {resolved} status`で差分を確認し、cleanにしてから`atk wi commit`でpushする。",
        )
        return True


def pull_if_stale(private_notes: pathlib.Path) -> bool:
    assert_repo_lock_held(private_notes)
    if pulled_recently(private_notes):
        return False
    pull(private_notes)
    return True


def synchronize(
    private_notes: pathlib.Path,
    *,
    only_if_stale: bool = False,
    lock_timeout: float | None = None,
) -> bool:
    with repo_lock(private_notes, timeout=lock_timeout):
        push_pending_commits(private_notes)
        if only_if_stale:
            return pull_if_stale(private_notes)
        pull(private_notes)
        return True


def pulled_recently(private_notes: pathlib.Path) -> bool:
    """`FETCH_HEAD`のmtimeだけではfetch後の統合失敗を検出できないため、`@{u}`がHEADの祖先であることも確認する。
    pyfltr: allow-comment(判断の理由)
    """
    if not has_remote(private_notes):
        return False
    fetch_head = private_notes / ".git" / "FETCH_HEAD"
    try:
        elapsed = time.time() - fetch_head.stat().st_mtime
    except OSError:
        return False
    if elapsed >= PULL_MIN_INTERVAL_SECONDS:
        return False
    try:
        run_git(["merge-base", "--is-ancestor", "@{u}", "HEAD"], cwd=private_notes)
    except subprocess.CalledProcessError:
        return False
    return True


def sync_exit_code(exit_code: int, private_notes: pathlib.Path, *, should_check: bool) -> int:
    if exit_code == 0 and should_check and notify_unpushed_commits_if_any(private_notes):
        return 3
    return exit_code
