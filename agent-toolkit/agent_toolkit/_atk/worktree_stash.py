"""worktree間で共有される`refs/stash`を安全に退避する補助コマンド。"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess

from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import worktree_content as _content
from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

_LOCK_NAME = "agent-toolkit-stash.lock"
_SHOWN_PATHS = 5
_STASH_IDENTIFIER_PATTERN = re.compile(r"stash@\{[0-9]+\}\Z")
_QUEUE_REPOSITORY_ERROR = "対象はprivate-notesのため操作を拒否した"
_QUEUE_REPOSITORY_NEXT_ACTION = (
    "変更はatk wi・atk wi-processing-listsのコマンドかatk serveの画面から行い、未コミットのキュー操作はatk wi commitで確定する"
)


def _run_git(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return _git_command.run([*args], cwd, capture_output=True, text=True, check=False)


def _git_output(args: list[str], cwd: pathlib.Path) -> str | None:
    """成功したgitコマンドの標準出力を返し、失敗時はNoneを返す。"""
    result = _run_git(args, cwd)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _common_dir(cwd: pathlib.Path) -> pathlib.Path | None:
    result = _run_git(["rev-parse", "--git-common-dir"], cwd)
    if result.returncode != 0 or not result.stdout.strip():
        _outcome.report_failure(
            f"Git共通ディレクトリを解決できない: {result.stderr.strip()}",
            next_action="Gitの作業ツリーで実行し直す",
        )
        return None
    value = pathlib.Path(result.stdout.strip())
    return value.resolve() if value.is_absolute() else (cwd / value).resolve()


def _is_queue_repository(worktree: pathlib.Path, private_notes: pathlib.Path | None) -> bool:
    if private_notes is None or not private_notes.exists():
        return False
    common_dirs: list[pathlib.Path] = []
    for repository in (worktree, private_notes):
        try:
            result = _run_git(["rev-parse", "--git-common-dir"], repository)
            if result.returncode != 0 or not result.stdout.strip():
                return False
            value = pathlib.Path(result.stdout.strip())
            common_dirs.append(value.resolve() if value.is_absolute() else (repository / value).resolve())
        except OSError, RuntimeError:
            return False
    return common_dirs[0] == common_dirs[1]


def _ref_exists(ref: str, cwd: pathlib.Path) -> bool | None:
    """refの存在を返し、照会失敗時はNoneを返す。"""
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
    return detail.decode("utf-8", errors="replace").strip() if detail else str(error) or type(error).__name__


def _remaining(paths: list[str]) -> str:
    shown = "、".join(paths[:_SHOWN_PATHS])
    return shown + (f"など{len(paths)}件" if len(paths) > _SHOWN_PATHS else "")


def _return_cleared(ref: str, shared_ref: str, cwd: pathlib.Path) -> bool:
    """途中で止まった片付けを元へ戻し、戻せたら退避を消す。戻せなければ、残した退避と戻すコマンドを示す。

    呼出元が固定ロックを保持する。
    pyfltr: allow-comment
    """
    try:
        oid = _git_output(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd)
        if oid is None:
            raise ValueError(f"退避を読めない: {ref}")
        left = _content.put_back(cwd, oid)
        cause = f"退避した後に変わったファイルがある: {_remaining(left)}" if left else None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        cause = _reason(error)
    if cause is None:
        cause = _update_refs((f"delete {ref}", f"delete {shared_ref}"), cwd)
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
    """`git add -N`のファイルがあると`git stash push`が全体を拒むため、未追跡へ戻す。  pyfltr: allow-comment"""
    added = _git_output(["diff", "--no-relative", "--name-only", "--diff-filter=A", "-z"], worktree)
    if added is not None:
        _run_git(["reset", "--quiet", "--", *(f":(top,literal){path}" for path in added.split("\0") if path)], worktree)


def save(
    label: str,
    *,
    cwd: pathlib.Path | None = None,
    private_notes: pathlib.Path | None = None,
) -> int:
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    if _is_queue_repository(worktree, private_notes):
        _outcome.report_failure(_QUEUE_REPOSITORY_ERROR, next_action=_QUEUE_REPOSITORY_NEXT_ACTION, check=Check.DATA)
        return 2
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
                return _save(label, ref, shared_ref, worktree)
            finally:
                _file_lock.release_lock(lock_file)
    except OSError as error:
        _outcome.report_failure(
            f"退避用ロックを取得できない: {error}", next_action="作業ツリーは変えていない。原因を解消して再実行する"
        )
        return 1


def _save(label: str, ref: str, shared_ref: str, worktree: pathlib.Path) -> int:
    """退避を記録し終えてから作業ツリーを片付ける。呼出元が固定ロックを保持する。

    片付けの前にrefを記録するため、どこで止まっても、内容は作業ツリーか`ref`にある。
    pyfltr: allow-comment
    """
    _untrack_intent_to_add(worktree)
    try:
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
    try:
        left = _content.clear(worktree, oid)
    except (OSError, subprocess.SubprocessError) as error:
        if _return_cleared(ref, shared_ref, worktree):
            _outcome.report_failure(
                f"作業ツリーを片付けられないため、退避を取りやめた: {_reason(error)}",
                next_action="変更は作業ツリーに戻した。原因を解消して再実行する",
            )
        return 1
    except BaseException:
        _return_cleared(ref, shared_ref, worktree)
        raise
    if left:
        _outcome.report_warning(
            f"退避の間に変わったファイルは作業ツリーに残した: {_remaining(left)}",
            next_action=f"残ったファイルと`{ref}`の両方の内容を確かめる",
        )
    _outcome.report_success(f"現在worktreeの変更を退避した: {ref}", _outcome.ResultKind.VALUE_OUTPUT)
    print(ref)
    return 0


def put_back(ref: str, *, cwd: pathlib.Path | None = None) -> int:
    """`save`が途中で止められた時に、作業ツリーから外れた変更を戻す。退避を記録する前に止まっていれば何もしない。

    pyfltr: allow-comment
    """
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    common_dir = _common_dir(worktree)
    if common_dir is None:
        return 1
    shared_ref = _protection_ref(ref, worktree, common_dir)
    if shared_ref is None:
        return 1
    with (common_dir / _LOCK_NAME).open("a+", encoding="utf-8") as lock_file:
        _file_lock.acquire_lock(lock_file)
        try:
            exists = _ref_exists(ref, worktree)
            if not exists:
                return 1 if exists is None else 0
            return 0 if _return_cleared(ref, shared_ref, worktree) else 1
        finally:
            _file_lock.release_lock(lock_file)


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
    """固定ロック下で退避識別子が現在指すOIDを解決して削除する。

    worktree固有refは解決したOIDを条件に`git update-ref -d`で削除し、共有stashは`git stash drop`で削除する。
    """
    worktree = (cwd or pathlib.Path.cwd()).resolve()
    if _is_queue_repository(worktree, private_notes):
        _outcome.report_failure(_QUEUE_REPOSITORY_ERROR, next_action=_QUEUE_REPOSITORY_NEXT_ACTION, check=Check.DATA)
        return 2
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
                    deleted = _run_git(["stash", "drop", identifier], worktree)
                    if deleted.returncode != 0:
                        _outcome.report_failure(
                            f"退避識別子を削除できない: {deleted.stderr.strip()}", next_action="Gitの状態を確認して再実行する"
                        )
                        return 1
                _outcome.report_success(f"退避を削除した: {identifier}", _outcome.ResultKind.VALUE_OUTPUT)
                print(identifier)
                return 0
            finally:
                _file_lock.release_lock(lock_file)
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
