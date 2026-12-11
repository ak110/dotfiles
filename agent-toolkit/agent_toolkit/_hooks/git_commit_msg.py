"""既存のGit hookを先に実行し、新規commitの本文の書式を検査する。pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable

# 1回のcommitでGitは全hook名ぶんこのモジュールを起動し、多くは既存hookへの転送だけで終わる。  # pyfltr: allow-comment
# commit本文の検査と一時リポジトリの判定だけが使う依存は、使う時まで読み込まない。  # pyfltr: allow-comment
lazy import psutil

from agent_toolkit._common import commit_hook_environment, inherited_venv, process_scan
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._atk import outcome
lazy from agent_toolkit._common import next_action
lazy from agent_toolkit._common.shell_segments import ExecutionSegment
lazy from agent_toolkit._hooks import commit_delegate_guard
lazy from agent_toolkit._hooks.notice_text import GIT_COMMIT_RECHECK_FIX
lazy from agent_toolkit._hooks.pretooluse import shell_checks_git

_HOOK_NAME = re.compile(r"[a-z][a-z-]*")
_REMOVAL_FIELD = re.compile(r"(由来:|観測:|承認:|承認不要:)")


def _existing_hook(name: str, directory: pathlib.Path, original: dict[str, str]) -> pathlib.Path | None:
    resolved = git_command.run(["rev-parse", "--git-path", f"hooks/{name}"], env=original, capture_output=True, check=False)
    if resolved.returncode == 0:
        path = pathlib.Path(os.fsdecode(resolved.stdout.rstrip(b"\r\n"))).absolute()
    else:
        git_dir = pathlib.Path(original.get("GIT_DIR", ""))
        command = _parent_git_command() if name == "reference-transaction" and resolved.returncode == 128 else None
        if command is None or command[0] != "init" or not git_dir.is_absolute() or not stat.S_ISDIR(git_dir.stat().st_mode):
            resolved.check_returncode()
        path = _initial_hook_path(git_dir, name, original)
    return path if path.resolve().parent != directory.resolve() and _executable_hook(path) else None


def _forward_existing(
    name: str, arguments: list[str], directory: pathlib.Path, original: dict[str, str], *, stdin: bytes | None = None
) -> int:
    path = _existing_hook(name, directory, original)
    if path is None:
        return 0
    return subprocess.run(  # noqa: S603
        ["sh", "-c", 'exec "$@"', name, str(path), *arguments],  # noqa: S607
        env=original,
        input=stdin,
        check=False,
    ).returncode


def _executable_hook(path: pathlib.Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and os.access(path, os.X_OK)
    except FileNotFoundError, NotADirectoryError:
        return False


def _initial_hook_path(git_dir: pathlib.Path, name: str, original: dict[str, str]) -> pathlib.Path:
    """Gitは参照DBを先に作るため、未認識のリポジトリの設定を明示して読む。pyfltr: allow-comment"""
    if (
        original.get("GIT_COMMON_DIR")
        or _path_exists(git_dir / "commondir")
        or (_path_exists(git_dir / "HEAD") and _path_exists(git_dir / "objects"))
    ):
        raise OSError("初期化中の既存Git hookの配置先を確定できない")
    options = ["--includes", "--null"]
    value_args = ["--type=path", "--get", "core.hooksPath"]
    scoped = git_command.run(["config", *options, "--show-scope", *value_args], env=original, capture_output=True, check=False)
    if scoped.returncode not in (0, 1):
        scoped.check_returncode()
    if scoped.returncode == 0:
        scope, value, _ = scoped.stdout.split(b"\0")
        if scope == b"command":
            return _configured_hook(value, name)
    else:
        value = None

    local = git_dir / "config"
    local_args = ["--file", str(local)] if _path_exists(local) else []
    for source in ([], local_args) if local_args else ([],):
        listing = git_command.run(
            ["config", *options, *source, "--name-only", "--list"], env=original, capture_output=True, check=True
        )
        if any(record.startswith(b"includeif.") for record in listing.stdout.split(b"\0")):
            raise OSError("初期化中は条件付きGit設定から既存hookの配置先を確定できない")

    if local_args:
        configured = git_command.run(
            ["config", *options, *local_args, *value_args], env=original, capture_output=True, check=False
        )
        if configured.returncode == 0:
            value = configured.stdout.removesuffix(b"\0")
        elif configured.returncode != 1:
            configured.check_returncode()
    return git_dir / "hooks" / name if value is None else _configured_hook(value, name)


def _configured_hook(value: bytes, name: str) -> pathlib.Path:
    return pathlib.Path(f"{os.fsdecode(value)}/{name}").absolute()


def _path_exists(path: pathlib.Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _parent_git_command() -> tuple[str, tuple[str, ...]] | None:
    try:
        for parent in process_scan.ancestors_of(psutil.Process()):
            if parent.name().lower() not in {"git", "git.exe"}:
                continue
            argv = parent.cmdline()
            if not argv:
                return None
            return shell_checks_git.git_subcommand_tokens(ExecutionSegment(("git", *argv[1:]), resolved=True))
    except psutil.Error:
        return None
    return None


def _warn_message(body: bytes, original: dict[str, str]) -> None:
    if not has_agent_commit_context():
        return
    cleaned = git_command.run(["stripspace", "--strip-comments"], input=body, env=original, capture_output=True, check=True)
    message = cleaned.stdout.decode("utf-8", errors="replace")
    for violation in shell_checks_git._git_commit_format_violations(  # noqa: SLF001  # pylint: disable=protected-access
        (message,),
    ):
        next_action.report(f"警告: {violation.body}", next_action=violation.fix or GIT_COMMIT_RECHECK_FIX)
    for line in message.splitlines():
        if not line.startswith("撤去:"):
            continue
        _, *parts = _REMOVAL_FIELD.split(line)
        values = {label: value.strip().strip("。").strip() for label, value in zip(parts[::2], parts[1::2], strict=True)}
        missing = [f"`{label}`" for label in ("由来:", "観測:") if not values.get(label)]
        origin = values.get("由来:", "")
        if origin.startswith("ユーザーの是正") and not (values.get("承認:") or values.get("承認不要:")):
            missing.append("`承認:`または`承認不要:`の根拠")
        if missing:
            outcome.report_warning(
                f"`撤去:`の行に{'・'.join(missing)}が無い。",
                next_action="撤去前の判断根拠を確かめ、commit本文に不足する欄を記録してください。"
                "dotfilesの手順は`edit-dotfiles-norms`「撤去した仕組みの照合」にあります。",
                source="removal_record",
            )


_ZERO_OID = re.compile(r"0+")
_AGENT_TRAILER = re.compile(r"^Co-Authored-By:.*<noreply@[^>]*>\s*$", re.IGNORECASE | re.MULTILINE)


def _git_text(original: dict[str, str], *arguments: str) -> str:
    return git_command.run(
        list(arguments), None, env=original, capture_output=True, check=True, text=True, recover_stale_lock=False
    ).stdout


def _push_format_violations(refs: bytes, original: dict[str, str]) -> list[tuple[str, str, list[str]]]:
    """pushする未公開のcommitのうち、エージェントが作ったcommitの書式の違反を古い順に返す。pyfltr: allow-comment"""
    updates = []
    for line in refs.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 4 and not _ZERO_OID.fullmatch(fields[1]):
            updates.append((fields[1], fields[3]))
    return _publication_format_violations(updates, lambda *args: _git_text(original, *args))


def _publication_format_violations(
    updates: Iterable[tuple[str, str]], git: Callable[..., str]
) -> list[tuple[str, str, list[str]]]:
    if not git("for-each-ref", "--format=%(refname)", "refs/remotes").strip():
        return []
    commits: dict[str, None] = {}
    for local_oid, remote_oid in updates:
        excluded = [] if _ZERO_OID.fullmatch(remote_oid) else [remote_oid]
        listed = git("rev-list", "--reverse", local_oid, "--not", *excluded, "--remotes")
        commits.update(dict.fromkeys(listed.split()))
    found = []
    for oid in commits:
        message = git("log", "-1", "--format=%B", oid).rstrip("\n")
        if not _AGENT_TRAILER.search(message):
            continue
        violations = shell_checks_git._git_commit_format_violations((message,))  # noqa: SLF001  # pylint: disable=protected-access
        if violations:
            found.append((oid, message.partition("\n")[0], [violation.body for violation in violations]))
    return found


def verify_publication_candidate(worktree: pathlib.Path, candidate: str, destination_branch: str) -> dict[str, str]:
    """取得済みの公開基点と候補を、pre-pushと同じ書式で検査する。pyfltr: allow-comment"""
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}

    def git(*args: str) -> str:
        return _git_text(env, "-C", str(worktree), *args)

    try:
        if _push_check_disabled(env, worktree=worktree):
            return {"status": "unverified", "reason": f"{_PUSH_CHECK_KEY}がfalse"}
        destination = f"refs/heads/{destination_branch}"
        tracking = git("for-each-ref", "--format=%(upstream)", destination).strip()
        if not tracking.startswith("refs/remotes/"):
            return {"status": "unverified", "reason": "公開先のリモート追跡refを確定できない"}
        base = git("rev-parse", "--verify", f"{tracking}^{{commit}}").strip()
        found = _publication_format_violations([(candidate, base)], git)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"公開候補のcommit書式を検査できない: {error}。公開先の取得済みの基点を確かめる") from error
    if found:
        raise ValueError(
            f"公開候補の未公開commitの書式に誤りがある（基点: {tracking} {base}）:\n" + "\n".join(_violation_lines(found))
        )
    return {"status": "passed", "tracking_ref": tracking, "base": base, "candidate": candidate}


def _violation_lines(found: Iterable[tuple[str, str, list[str]]]) -> list[str]:
    return [f"- {oid[:12]} {subject}: {' '.join(violations)}" for oid, subject, violations in found]


_PUSH_CHECK_KEY = "agent-toolkit.pushFormatCheck"


def _push_check_disabled(original: dict[str, str], *, worktree: pathlib.Path | None = None) -> bool:
    """別の場所で公開済みの履歴を取り込むリポジトリが、設定で検査を外したかを返す。pyfltr: allow-comment"""
    result = git_command.run(
        ["config", "--type=bool", "--get", _PUSH_CHECK_KEY],
        worktree,
        env=original,
        capture_output=True,
        check=False,
        text=True,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "false"


def _check_push(refs: bytes, original: dict[str, str]) -> int:
    if _push_check_disabled(original):
        next_action.report(
            f"情報: `{_PUSH_CHECK_KEY}`がfalseのため、pushするcommitの書式を検査しない。",
            next_action=f"検査を戻す時は`git config --unset {_PUSH_CHECK_KEY}`を実行してください。",
        )
        return 0
    try:
        found = _push_format_violations(refs, original)
        head = _git_text(original, "rev-parse", "HEAD").strip() if found else ""
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        next_action.report(
            f"警告: pushするcommitの書式を検査できなかった（{error}）。pushは止めない",
            next_action="pushしたcommitの本文を`git log`で確かめ、書式の誤りがあれば直して再度pushしてください。",
        )
        return 0
    if not found:
        return 0
    lines = ["pushを拒否した: commitメッセージの書式に誤りのある未公開のcommitがある。"]
    lines.extend(_violation_lines(found))
    oldest = found[0][0]
    fix = (
        "HEADだけなら`git commit --amend`で本文を直してください。"
        if [oid for oid, _, _ in found] == [head]
        else f"`git rebase -i {oldest[:12]}^`の`reword`で該当のcommitの本文を直してください。"
    )
    next_action.report("\n".join(lines), next_action=f"{fix}直した後に同じpushを再実行してください。")
    return 1


def _delegates_active(original: dict[str, str]) -> bool:
    """同じ作業ツリーで自分の委譲先が稼働中なら、既存hookの退避の前に理由を出して真を返す。  pyfltr: allow-comment"""
    try:
        worktree = pathlib.Path(_git_text(original, "rev-parse", "--show-toplevel").strip())
    except (OSError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"commitの作業ツリーを特定できず、稼働中の委譲先を確かめていません: {error}",
            next_action="委譲先が同じ作業ツリーで作業中でないかを`atk agents list`で確かめてからcommitしてください。",
            source="commit_delegate_guard",
        )
        return False
    finding = commit_delegate_guard.inspect(worktree, os.environ)
    if finding.warning is not None:
        outcome.report_warning(
            finding.warning,
            next_action="委譲先が同じ作業ツリーで作業中でないかを`atk agents list`で確かめてからcommitしてください。",
            source="commit_delegate_guard",
        )
    if not finding.blocking:
        return False
    sessions = ", ".join(f"{session}（{label}）" if label else session for session, label in finding.blocking)
    next_action.report(
        f"同じ作業ツリー（{worktree}）で自分の委譲先が稼働中のため、commitを止めました: {sessions}。"
        "commitのhookは未stageの変更を一時的に退避し、その間に委譲先の試験やアプリが古い内容を読みます",
        next_action=(
            "`atk agents wait`で委譲先の終了を待ってからcommitするか、委譲先自身にcommitさせる"
            "（`agent-toolkit:delegate/SKILL.md`「作業ツリーの保護」）"
        ),
    )
    return True


def has_agent_commit_context() -> bool:
    return bool(os.environ.get("CODEX_THREAD_ID") or os.environ.get(commit_hook_environment.HOOKS_ENV))


def run_hook(name: str, arguments: list[str], directory: pathlib.Path) -> int:
    original = commit_hook_environment.original_environment(directory, os.environ)
    inherited_venv.restore_launch_environment(original)
    if name == "pre-push" and has_agent_commit_context():
        # 既存hookが標準入力を先に消費すると検査へrefの行が届かないため、先に読んで両方へ渡す。  # pyfltr: allow-comment
        refs = sys.stdin.buffer.read()
        status = _forward_existing(name, arguments, directory, original, stdin=refs)
        return status or _check_push(refs, original)
    if name == "pre-commit" and has_agent_commit_context() and _delegates_active(original):
        return 1
    status = _forward_existing(name, arguments, directory, original)
    if status:
        return status
    if name != "commit-msg" or len(arguments) != 1:
        return 0
    command = _parent_git_command()
    if command is None or command[0] != "commit" or not shell_checks_git.is_new_commit_message(command[1]):
        return 0
    _warn_message(pathlib.Path(arguments[0]).read_bytes(), original)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=pathlib.Path)
    parser.add_argument("hook")
    parser.add_argument("cwd", type=pathlib.Path)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not _HOOK_NAME.fullmatch(args.hook) or not args.directory.is_absolute() or not args.cwd.is_absolute():
        parser.error("Git hookの絶対配置先と名前を指定する")
    try:
        os.chdir(args.cwd)
        return run_hook(args.hook, args.arguments, args.directory)
    except (OSError, subprocess.SubprocessError) as error:
        if args.hook == "commit-msg":
            recovery = "既存Git hookと検査の起動先を確認し、commitだけを再実行してください。"
        else:
            recovery = (
                "Git設定のincludeIfとcore.hooksPath、既存hookの配置先を確認してください。"
                "原因を確認するまでは同じGit操作を再実行しないでください。"
            )
        next_action.report(str(error), next_action=recovery)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
