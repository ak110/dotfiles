"""worktree間で共有される`refs/stash`を安全に退避する補助コマンド。"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess

from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import shared_stash
from agent_toolkit._atk import worktree_content as _content
from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

_LOCK_NAME = "agent-toolkit-stash.lock"
_SHOWN_PATHS = 5
_STASH_IDENTIFIER_PATTERN = re.compile(r"stash@\{[0-9]+\}\Z")
_QUEUE_REPOSITORY_ERROR = "対象はprivate-notesのため操作を拒否した"
_QUEUE_REPOSITORY_NEXT_ACTION = (
    "変更はatk wi・atk review-recordsのコマンドかatk serveの画面から行い、未コミットのキュー操作はatk wi commitで確定する"
)


def _run_git(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return _git_command.run([*args], cwd, capture_output=True, text=True, check=False)


def _git_output(args: list[str], cwd: pathlib.Path) -> str | None:
    result = _run_git(args, cwd)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _resolve_common_dir(cwd: pathlib.Path) -> tuple[pathlib.Path | None, str]:
    result = _run_git(["rev-parse", "--git-common-dir"], cwd)
    value = result.stdout.strip()
    return ((cwd / value).resolve() if result.returncode == 0 and value else None), result.stderr.strip()


def _common_dir(cwd: pathlib.Path) -> pathlib.Path | None:
    found, reason = _resolve_common_dir(cwd)
    if found is None:
        _outcome.report_failure(f"Git共通ディレクトリを解決できない: {reason}", next_action="Gitの作業ツリーで実行し直す")
    return found


def refuse_queue_repository(worktree: pathlib.Path, private_notes: pathlib.Path | None) -> int | None:
    if private_notes is None or not private_notes.exists():
        return None
    try:
        found, notes = (_resolve_common_dir(repository)[0] for repository in (worktree, private_notes))
    except OSError as error:
        reason = _diagnostics.git_timeout_reason(error) if isinstance(error, subprocess.TimeoutExpired) else str(error)
        _outcome.report_failure(
            f"対象がprivate-notesかを確かめられないため、何も変えずに止めた: {reason}",
            next_action="動作中のGitの処理が終わるのを待つか、Gitを起動できない原因を解消してから再実行する",
        )
        return 1
    if found is None or found != notes:
        return None
    _outcome.report_failure(_QUEUE_REPOSITORY_ERROR, next_action=_QUEUE_REPOSITORY_NEXT_ACTION, check=Check.DATA)
    return 2


def _ref_exists(ref: str, cwd: pathlib.Path) -> bool | None:
    result = _run_git(["show-ref", "--verify", "--quiet", ref], cwd)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    _outcome.report_failure(
        f"退避refの存在を照会できない: {result.stderr.strip()}",
        next_action="`git status`でGitの状態を確認してから再実行する",
    )
    return None


def _protection_ref(ref: str, cwd: pathlib.Path, common_dir: pathlib.Path) -> str | None:
    value = _git_output(["rev-parse", "--absolute-git-dir"], cwd)
    if value is None:
        _outcome.report_failure(f"worktree識別子を解決できない: {ref}", next_action="Gitの状態を確認して再実行する")
        return None
    git_dir = pathlib.Path(value).resolve()
    owner = "main" if git_dir == common_dir else f"linked/{git_dir.name.encode('utf-8').hex()}"
    return f"refs/atk/worktree-stash/{owner}/{ref.removeprefix('refs/worktree/')}"


def _record_refs(ref: str, shared_ref: str, oid: str, cwd: pathlib.Path) -> str | None:
    return _update_refs((f"create {ref} {oid}", f"create {shared_ref} {oid}"), cwd)


def _update_refs(commands: tuple[str, ...], cwd: pathlib.Path) -> str | None:
    transaction = "\n".join(("start", *commands, "prepare", "commit", ""))
    result = _git_command.run(["update-ref", "--stdin"], cwd, capture_output=True, text=True, input=transaction)
    return None if result.returncode == 0 else result.stderr.strip()


def _reason(error: BaseException) -> str:
    detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else None
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return detail.strip() if detail else str(error) or type(error).__name__


def _remaining(paths: list[str]) -> str:
    shown = "、".join(paths[:_SHOWN_PATHS])
    return shown + (f"など{len(paths)}件" if len(paths) > _SHOWN_PATHS else "")


def _return_cleared(ref: str, shared_ref: str, cwd: pathlib.Path, oid: str) -> bool:
    try:
        left = _content.put_back(cwd, oid)
        cause = f"退避した後に変わったファイルがある: {_remaining(left)}" if left else None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        cause = _reason(error)
    if cause is None:
        cause = _update_refs((f"delete {ref} {oid}", f"delete {shared_ref} {oid}"), cwd)
        if cause is None:
            return True
    _outcome.report_failure(
        f"退避した内容の一部を作業ツリーへ戻せなかった。すべての内容は{ref}にある: {cause}",
        next_action=f"`git status`に変更が残っていれば`atk worktree-stash save --label=<別のラベル>`で退避してから、"
        f"`git stash apply --index {ref}`で戻す",
    )
    return False


def _worktree_ref(label: str, cwd: pathlib.Path) -> str | None:
    ref = f"refs/worktree/{label}"
    check = _run_git(["check-ref-format", ref], cwd)
    if check.returncode == 0:
        return ref
    _outcome.report_failure(
        f"退避ラベルが不正である: {label}", next_action="Gitのref名として有効なラベルを指定し直す", check=Check.MISTAKE
    )
    return None


def _untrack_intent_to_add(worktree: pathlib.Path) -> None:
    # `_git_output`は前後の空白を削るため、空白で始まるファイル名を壊す。 pyfltr: allow-comment(判断の理由)
    added = _run_git(["diff", "--no-relative", "--name-only", "--diff-filter=A", "-z"], worktree)
    if added.returncode == 0 and added.stdout:
        paths = [f":(top,literal){path}" for path in added.stdout.split("\0") if path]
        _run_git(["reset", "--quiet", "--", *paths], worktree)


def save(
    label: str,
    *,
    cwd: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
    clear: bool = True,
) -> int:
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    if (refused := refuse_queue_repository(worktree, private_notes)) is not None:
        return refused
    ref = _worktree_ref(label, worktree)
    if ref is None:
        return 2
    common_dir = _common_dir(worktree)
    if common_dir is None:
        return 1
    shared_ref = _protection_ref(ref, worktree, common_dir)
    if shared_ref is None:
        return 1
    lock_path = common_dir / _LOCK_NAME
    try:
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            _file_lock.acquire_lock(lock_file)
            try:
                existing = _ref_exists(ref, worktree)
                if existing is None:
                    return 1
                if existing:
                    _outcome.report_failure(
                        f"退避refが既に存在する: {ref}",
                        next_action=f"別のラベルを指定するか、`atk worktree-stash drop {ref}`で既存のrefを削除する",
                        check=Check.DATA,
                    )
                    return 2
                shared_exists = _ref_exists(shared_ref, worktree)
                if shared_exists is None:
                    return 1
                if shared_exists:
                    _outcome.report_failure(
                        f"前回の共有保護が残っている: {ref}; protection={shared_ref}",
                        next_action=f"前回の退避を復旧し、`atk worktree-stash drop {ref}`で回収するか別のlabelを指定する",
                        check=Check.DATA,
                    )
                    return 2
                return _save(label, ref, shared_ref, worktree, clear=clear)
            finally:
                _file_lock.release_lock(lock_file)
    except subprocess.TimeoutExpired as error:
        _outcome.report_failure(
            f"退避の途中で{_diagnostics.git_timeout_reason(error)}",
            next_action="変更は作業ツリーに残っている。動作中のGitの処理が終わってから再実行する",
        )
        return 1
    except OSError as error:
        _outcome.report_failure(
            f"退避用ロックを取得できない: {error}", next_action="作業ツリーは変えていない。原因を解消して再実行する"
        )
        return 1


def _save(label: str, ref: str, shared_ref: str, worktree: pathlib.Path, *, clear: bool) -> int:
    """片付けの前にrefを記録するため、どこで止まっても、内容は作業ツリーか`ref`にある。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        if _run_git(["diff", "--quiet", "--diff-filter=A"], worktree).returncode == 1:
            with _content.locked_index(worktree):
                _untrack_intent_to_add(worktree)
        oid = _content.record(worktree, f"atk worktree-stash: {label}")
        failure = None if oid is None else _record_refs(ref, shared_ref, oid, worktree)
    except (OSError, subprocess.SubprocessError) as error:
        oid, failure = "", _reason(error)
    if oid is None:
        _outcome.report_failure("退避対象の変更が無い", next_action="退避は不要。変更を加えてから退避する", check=Check.MISTAKE)
        return 2
    if failure is not None:
        _outcome.report_failure(
            f"退避を記録できない: {failure}",
            next_action="作業ツリーは変えていない。`git status`で競合などの原因を確かめ、解消して再実行する",
        )
        return 1
    if not clear:
        print(ref)
        return 0
    try:
        left = _content.clear(worktree, oid)
    except (OSError, subprocess.SubprocessError) as error:
        if _return_cleared(ref, shared_ref, worktree, oid):
            _outcome.report_failure(
                f"作業ツリーを片付けられないため、退避を取りやめた: {_reason(error)}",
                next_action="変更は作業ツリーに戻した。原因を解消して再実行する",
            )
        return 1
    except BaseException:
        _return_cleared(ref, shared_ref, worktree, oid)
        raise
    if left:
        _outcome.report_warning(
            f"退避の間に変わったファイルは作業ツリーに残した: {_remaining(left)}",
            next_action=f"残ったファイルと`{ref}`の両方の内容を確かめる",
        )
    _outcome.report_success(f"現在worktreeの変更を退避した: {ref}", _outcome.ResultKind.VALUE_OUTPUT)
    print(ref)
    return 0


def _drop_ref(identifier: str, shared_ref: str, cwd: pathlib.Path) -> int:
    refs: list[tuple[str, str]] = []
    for ref in (identifier, shared_ref):
        exists = _ref_exists(ref, cwd)
        if exists is None:
            return 1
        if exists:
            oid = _git_output(["rev-parse", "--verify", ref], cwd)
            if oid is None:
                _outcome.report_failure(f"退避refを照会できない: {ref}", next_action="Gitの状態を確認してdropを再実行する")
                return 1
            refs.append((ref, oid))
    if not refs:
        _outcome.report_failure(
            f"退避識別子が存在しない: {identifier}", next_action="実在する識別子を確認して指定し直す", check=Check.MISTAKE
        )
        return 2
    if len(refs) == 2 and refs[0][1] != refs[1][1]:
        _outcome.report_failure(
            f"固有refと共有保護が別の退避を指している: {identifier}; protection={shared_ref}",
            next_action="両退避の内容を復旧してから回収する",
            check=Check.DATA,
        )
        return 1
    for ref, oid in refs:
        result = _run_git(["update-ref", "-d", ref, oid], cwd)
        if result.returncode != 0:
            _outcome.report_failure(
                f"退避refを削除できない: {ref}; identifier={identifier}; protection={shared_ref}; {result.stderr.strip()}",
                next_action=f"残る退避を保持し、`atk worktree-stash drop {identifier}`で回収を再試行する",
            )
            return 1
    return 0


def drop(
    identifier: str,
    *,
    cwd: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
) -> int:
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    if (refused := refuse_queue_repository(worktree, private_notes)) is not None:
        return refused
    if identifier.startswith("refs/worktree/"):
        check = _run_git(["check-ref-format", identifier], worktree)
        is_worktree_ref = check.returncode == 0
    else:
        is_worktree_ref = False
    if not is_worktree_ref and _STASH_IDENTIFIER_PATTERN.fullmatch(identifier) is None:
        _outcome.report_failure(
            f"退避識別子が不正である: {identifier}",
            next_action="refs/worktree/配下のrefまたはstash@{N}形式を指定し直す",
            check=Check.MISTAKE,
        )
        return 2
    common_dir = _common_dir(worktree)
    if common_dir is None:
        return 1
    lock_path = common_dir / _LOCK_NAME
    try:
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            _file_lock.acquire_lock(lock_file)
            try:
                if is_worktree_ref:
                    shared_ref = _protection_ref(identifier, worktree, common_dir)
                    if shared_ref is None:
                        return 1
                    result = _drop_ref(identifier, shared_ref, worktree)
                    if result != 0:
                        return result
                else:
                    oid = _git_output(["rev-parse", "--verify", identifier], worktree)
                    if oid is None:
                        _outcome.report_failure(
                            f"退避識別子が存在しない: {identifier}", next_action="git stash listで確認する", check=Check.MISTAKE
                        )
                        return 2
                    try:
                        shared_stash.drop(common_dir, identifier, oid)
                    except (OSError, ValueError, subprocess.CalledProcessError) as error:
                        _outcome.report_failure(
                            f"退避識別子を削除できない: {_reason(error)}",
                            next_action=for_error(error, hint="git stash listで番号と内容を確認してから再実行する"),
                        )
                        return 1
                _outcome.report_success(f"退避を削除した: {identifier}", _outcome.ResultKind.VALUE_OUTPUT)
                print(identifier)
                return 0
            finally:
                _file_lock.release_lock(lock_file)
    except subprocess.TimeoutExpired as error:
        _outcome.report_failure(
            f"退避の削除の途中で{_diagnostics.git_timeout_reason(error)}",
            next_action=f"動作中のGitの処理が終わってから、`atk worktree-stash drop {identifier}`で回収を再試行する",
        )
        return 1
    except OSError as error:
        _outcome.report_failure(f"退避用ロックを取得できない: {error}", next_action="ロックを保持する処理の終了後に再実行する")
        return 1


def build_parser(parser: argparse.ArgumentParser, *, command_dest: str = "command") -> None:
    subparsers = _atk_help.add_subcommands(parser, dest=command_dest)
    save_parser = _atk_help.add_command(subparsers, "save", **_atk_help.HELP["atk worktree-stash save"])
    save_parser.add_argument("--label", required=True, help="退避先refのラベル")
    drop_parser = _atk_help.add_command(subparsers, "drop", **_atk_help.HELP["atk worktree-stash drop"])
    drop_parser.add_argument("identifier", help="削除するstashまたはworktree固有refの識別子")


def dispatch(
    args: argparse.Namespace,
    *,
    command_dest: str = "command",
    private_notes: pathlib.Path | None = None,
) -> int:
    command = getattr(args, command_dest)
    if command == "save":
        return save(args.label, private_notes=private_notes)
    if command == "drop":
        return drop(args.identifier, private_notes=private_notes)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    build_parser(parser)
    return dispatch(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
