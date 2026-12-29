import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import itertools
import os
import pathlib
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Mapping

import filelock

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import sync_record as _sync_record
from agent_toolkit._atk import wi_save
from agent_toolkit._atk.wi import legacy as _atk_wi_legacy
from agent_toolkit._atk.wi.constants import WI_OWNER_KEY, WI_STATE_PROCESSING
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import locations as _plan_locations
lazy from agent_toolkit._atk.wi import conflict_copy, entry_merge, frontmatter, restore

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
        claims: Claims | None = None,
        diagnose_commit_identity: bool = False,
    ) -> int | None:
        if exclusive_claim:
            return commit_and_push(
                self.private_notes,
                message,
                rel_paths,
                skip_push=self.skip_push,
                exclusive_claim=True,
                claims=claims,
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


def init_local_private_notes_repo(root: pathlib.Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    run_git(["init"], cwd=root)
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
    wi_save.recover_if_pending(root)
    migrate_legacy_layout(root)
    if _private_notes.private_notes_override() is None and not (home / "private-notes").exists() and _has_no_items(root):
        _outcome.report_warning(
            f"省略時の保存先へ自動生成したローカル管理用のprivate-notesを使っている（WIとレビューの記録は0件）: {root}",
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


def pull_remote(
    private_notes: pathlib.Path,
    *,
    before_update: Callable[[], None] | None = None,
    fetch_timeout: float | None = None,
    progress: str | None = None,
) -> None:
    assert_repo_lock_held(private_notes)
    _atk_git_sync.pull(
        private_notes,
        run_git=run_git,
        before_update=before_update,
        fetch_timeout=fetch_timeout,
        progress=progress,
    )


def last_pull_time(notes: pathlib.Path) -> float | None:
    return _sync_record.last_fetch(notes)


def pull_with_recent_reuse(private_notes: pathlib.Path, *, force_pull: bool = False) -> None:
    assert_repo_lock_held(private_notes)
    with _atk_git_sync.continue_undecided():
        _atk_git_sync.ensure_not_rebasing(private_notes)
        if force_pull or not pulled_recently(private_notes):
            pull(private_notes)


def ensure_mutation_allowed(private_notes: pathlib.Path) -> None:
    _atk_git_sync.ensure_not_rebasing(private_notes)
    _atk_git_sync.sharing_target(private_notes)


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
    claims: Claims | None = None,
    diagnose_commit_identity: bool = False,
) -> int | None:
    push_pending_fn = push_pending_commits
    if exclusive_claim:
        before = _git_command.output(["rev-parse", "HEAD"], private_notes)
        shared = _atk_git_sync.sharing_target(private_notes) is not None
        push_pending_fn = functools.partial(_push_claim, before=before, claims=claims or {}, shared=shared)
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
    if _atk_git_sync.sharing_target(private_notes) is not None and _atk_git_sync.is_worktree_dirty(private_notes):
        raise ActionableError(
            Check.DATA.explain("private-notesに未保存の変更があるため変更を開始できません"),
            next_action=_diagnostics.unsaved_changes_next_action(private_notes),
        )


def commit_guarded(
    private_notes: pathlib.Path, message: str, rel_paths: Iterable[str], verify_upstream: Callable[[], None]
) -> None:
    assert_repo_lock_held(private_notes)
    shared = _atk_git_sync.sharing_target(private_notes) is not None
    paths = list(rel_paths)
    before = _git_command.output(["rev-parse", "HEAD"], private_notes)

    def push_guarded(notes: pathlib.Path) -> None:
        def delivered() -> bool:
            return _atk_git_sync.remote_contains_head(notes, run_git=run_git)

        def integrate() -> bool:
            if delivered():
                return False
            verify_upstream()
            _atk_git_sync.integrate_upstream(notes, run_git=run_git, refuse=paths)
            return True

        with _sync_record.showing_failure(notes, "send"):
            try:
                _atk_git_sync.push_with_retry(
                    lambda: run_git(["push"], notes, forward_error_output=False),
                    lambda: _atk_git_sync.upstream_advanced(notes, run_git=run_git),
                    integrate,
                    delivered,
                )
            except Exception, KeyboardInterrupt:
                run_git(["reset", "--keep", before], notes)
                raise
        _sync_record.sent(notes, at_upstream=True)

    _atk_git_sync.commit_and_push(
        private_notes, message, paths, skip_push=not shared, run_git=run_git, push_pending_fn=push_guarded
    )


@dataclasses.dataclass(frozen=True)
class Claim:
    content: bytes
    index: str
    applied: bytes


def claim_index(private_notes: pathlib.Path, paths: Iterable[pathlib.Path]) -> dict[pathlib.Path, str]:
    targets = list(paths)
    relative = {path.relative_to(private_notes).as_posix(): path for path in targets}
    tracked = relative and (private_notes / ".git").exists()
    staged = _git_command.query(["ls-files", "-s", "-z", "--", *relative], private_notes) if tracked else None
    index = dict.fromkeys(relative, "")
    for record in (staged or "").split("\0"):
        meta, _, name = record.partition("\t")
        if name:
            mode, oid, _stage = meta.split()
            index[name] = f"{mode},{oid}"
    return {path: index[name] for name, path in relative.items()}


type Claims = Mapping[pathlib.Path, Claim]


class ClaimEditConflict(ActionableError):
    pass


def _withdraw_claim(private_notes: pathlib.Path, before: str, claims: Claims) -> None:
    if not claims:
        run_git(["reset", "--keep", before], private_notes)
        return
    run_git(["reset", "--soft", before], private_notes)
    relative = {path.relative_to(private_notes).as_posix(): path for path in claims}
    changed = _git_command.output(
        ["diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", "ORIG_HEAD", "--", *relative], private_notes
    )
    staged: dict[str, str] = {}
    for record, name in itertools.batched(changed.split("\0")[:-1], 2, strict=True):
        _, mode, _, oid, status = record.split()
        staged[name] = "" if status == "D" else f"{mode},{oid}"
    copies: set[str] = set()
    for name, path in relative.items():
        original = claims[path]
        index = original.index
        if name in staged:
            index = staged[name]
            if index:
                mode, oid = index.split(",")
                content = _git_command.run(["cat-file", "blob", oid], private_notes, check=True, capture_output=True).stdout
                restored = _restore_claim_content(private_notes, name, original, content, copies)
                blob = _git_command.run(
                    ["hash-object", "-w", "--stdin"], private_notes, input=restored, check=True, capture_output=True
                )
                index = f"{mode},{blob.stdout.decode().strip()}"
        if index:
            run_git(["update-index", "--cacheinfo", f"{index},{name}"], private_notes)
        else:
            run_git(["update-index", "--force-remove", "--", name], private_notes)
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            continue
        atomic_write(path, _restore_claim_content(private_notes, name, original, current, copies))
    if copies or staged:
        targets = []
        actions = []
        if copies:
            targets.append("写しを添付したWI: " + "、".join(sorted(copies)))
            actions.append(conflict_copy.next_action(next(iter(copies)) if len(copies) == 1 else "<WI名>"))
        if staged:
            targets.append("ステージに変更があるWI: " + "、".join(sorted(relative[name].name for name in staged)))
            actions.append(f"`git -C {private_notes} diff --cached`でステージした変更を確認し、残す内容を本文へ反映する")
        raise ClaimEditConflict(
            "送信の拒否で状態の変更を取り消した。送信中の編集を確認する。" + "。".join(targets),
            next_action="。".join(actions) + "。その後、必要な操作をやり直す",
        )


def _restore_claim_content(notes: pathlib.Path, relative: str, original: Claim, current: bytes, copies: set[str]) -> bytes:
    if current.startswith(original.applied):
        return original.content + current[len(original.applied) :]
    merged = _undo_edited_claim(relative, original.content, original.applied, current)
    if merged is not None:
        return merged.encode()
    path = pathlib.PurePosixPath(relative)
    copy = conflict_copy.copy_path(path.stem, hashlib.sha256(current).hexdigest())
    atomic_write(notes / copy, current)
    copies.add(path.name)
    return original.content


def _undo_edited_claim(relative: str, original: bytes, sent: bytes, current: bytes) -> str | None:
    try:
        edited = frontmatter.decode_entry_text(current)
    except UnicodeDecodeError:
        return None
    before = frontmatter.decode_entry_text(original)
    claimed = frontmatter.decode_entry_text(sent)
    base = frontmatter.parse_frontmatter(claimed)
    if base is None or base[0].get("state") != WI_STATE_PROCESSING:
        return entry_merge.merge(relative, claimed, before, edited)
    previous = frontmatter.parse_frontmatter(before)
    latest = frontmatter.parse_frontmatter(edited)
    if previous is None or latest is None:
        return None
    data, body = latest
    for key in previous[0].keys() | base[0].keys():
        if key == WI_OWNER_KEY or data.get(key) == base[0].get(key):
            if key in previous[0]:
                data[key] = previous[0][key]
            else:
                data.pop(key, None)
    return frontmatter.serialize_frontmatter(data, body)


def _claim_delivered(private_notes: pathlib.Path) -> bool:
    """リモートは、反映した着手を拒否と返すことがある。
    取り消してやり直すと、自分の着手を別の担当の着手と取り違える。
    この確認が時間を使い切ると着手を取り消せないため、取り消しの時間を残す。 pyfltr: allow-comment(外部制約)
    """
    try:
        with _atk_git_sync.rollback_reserved():
            run_git(["fetch"], private_notes, forward_error_output=False)
            return _atk_git_sync.remote_contains_head(private_notes, run_git=run_git)
    except subprocess.CalledProcessError, subprocess.TimeoutExpired:
        return False


def _push_claim(private_notes: pathlib.Path, *, before: str, claims: Claims, shared: bool) -> int | None:
    """拒否の後にリベースして送り直すと、取得時にinboxだった根拠を再検証できないので送り直さない。
    拒否された着手のコミットを残すと、後の別の操作のプッシュで公開され、失敗を受け取った担当の知らない処理中の項目になる。
    pyfltr: allow-comment(判断の理由)
    """
    if not shared:
        return None
    with _sync_record.showing_failure(private_notes, "send"):
        try:
            run_git(["push"], private_notes, forward_error_output=False)
        except subprocess.CalledProcessError as error:
            if not _atk_git_sync.push_refused(error):
                _git_command.forward_output(error)
                raise
            if not _claim_delivered(private_notes):
                _withdraw_claim(private_notes, before, claims)
                raise _atk_git_sync.ClaimRefusedError(error.returncode, error.cmd, error.output, error.stderr) from error
    _sync_record.sent(private_notes, at_upstream=True)
    return 0


def push_pending_commits(private_notes: pathlib.Path) -> int | None:
    if _LOCAL_SAVE.get():
        return 0
    return _atk_git_sync.push_pending_commits(
        private_notes,
        run_git=run_git,
    )


def notify_unpushed_commits_if_any(private_notes: pathlib.Path) -> bool:
    """件数の取得から報告までを`repo_lock`の排他区間で行う。
    別プロセスがロック内でコミットしてからプッシュするまでの一時的な状態を、同期未達として報告しないためである。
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
            f"private-notesに未プッシュのコミットが{count}件残る。操作自体は完了している。",
            next_action=f"`git -C {resolved} status`で差分を確認し、"
            "未コミットの変更がない状態にしてから`atk wi commit`でプッシュする。",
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
    if _atk_git_sync.sharing_target(private_notes) is None:
        return False
    received = last_pull_time(private_notes)
    if received is None or not 0 <= time.time() - received < PULL_MIN_INTERVAL_SECONDS:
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
