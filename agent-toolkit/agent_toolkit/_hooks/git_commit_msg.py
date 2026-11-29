"""既存のGit hookを先に実行し、新規commitの本文を検査して帰属を補正する。pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import stat
import subprocess
import sys

import psutil

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import commit_hook_environment, fixture_commit_scope, inherited_venv, next_action
from agent_toolkit._common.runtime_identity import co_author_trailer
from agent_toolkit._common.shell_segments import ExecutionSegment
from agent_toolkit._git import command as git_command
from agent_toolkit._hooks.pretooluse import commit_identity, shell_checks_git

_HOOK_NAME = re.compile(r"[a-z][a-z-]*")
_CO_AUTHOR_LINE = re.compile(rb"^Co-Authored-By[ \t]*:[^\n]*(?:\n[ \t]+[^\s\n][^\n]*)*(?:\n|$)", re.IGNORECASE | re.MULTILINE)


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


def _forward_existing(name: str, arguments: list[str], directory: pathlib.Path, original: dict[str, str]) -> tuple[bool, int]:
    path = _existing_hook(name, directory, original)
    if path is None:
        return False, 0
    return True, subprocess.run(  # noqa: S603
        ["sh", "-c", 'exec "$@"', name, str(path), *arguments],  # noqa: S607
        env=original,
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
        for parent in psutil.Process().parents():
            if parent.name().lower() not in {"git", "git.exe"}:
                continue
            argv = parent.cmdline()
            if not argv:
                return None
            return shell_checks_git.git_subcommand_tokens(ExecutionSegment(("git", *argv[1:]), resolved=True))
    except psutil.Error:
        return None
    return None


def _identity_environment() -> tuple[dict[str, str], bool]:
    thread = os.environ.get("CODEX_THREAD_ID", "")
    claude = os.environ.get(commit_hook_environment.CLAUDE_ACTOR_ENV, "")
    if claude:
        return commit_identity.read_commit_observation("claude", claude), False
    if thread:
        return commit_identity.read_commit_observation("codex", thread), True
    return {}, False


def _validate_message(body: bytes, original: dict[str, str], *, stage: str, message_path: pathlib.Path | None = None) -> int:
    if not has_agent_commit_context():
        return 0
    cleaned = git_command.run(["stripspace", "--strip-comments"], input=body, env=original, capture_output=True, check=True)
    if notice := shell_checks_git._git_commit_block(  # noqa: SLF001  # pylint: disable=protected-access
        (cleaned.stdout.decode("utf-8", errors="replace"),),
        prepared=True,
    ):
        next_action.report(
            f"{notice}\n{stage}",
            next_action="上記の指摘に従って本文を直し、commitだけを再実行してください。",
        )
        return 1
    if message_path is not None and cleaned.stdout:
        return _correct_attribution(message_path, body, original)
    return 0


def _correct_attribution(message_path: pathlib.Path, body: bytes, original: dict[str, str]) -> int:
    payload, is_codex = _identity_environment()
    if not is_codex and commit_identity.claude_commit_attribution_disabled(str(pathlib.Path.cwd())):
        return 0
    if _is_fixture_commit(original):
        return 0
    identity = commit_identity.hook_observed_identity(payload, is_codex=is_codex)
    if identity is None:
        next_action.report(
            "実行ターンのモデルと推論量を観測できず、通常commitの帰属行を確定できません。",
            next_action="ホストの実行記録とhookの設定を確認し、帰属を観測できるターンでcommitだけを再実行してください。",
        )
        return 1
    trailer = co_author_trailer(identity)
    encoded = trailer.encode("utf-8")
    if trailer.splitlines() != [trailer] or "\0" in trailer:
        next_action.report(
            "観測したモデルと推論量から1行の帰属を作れません。",
            next_action="ホストの実行記録を確認してからcommitだけを再実行してください。",
        )
        return 1
    if [line.rstrip(b"\r\n") for line in _CO_AUTHOR_LINE.findall(body)] != [encoded]:
        updated = git_command.run(
            [
                "interpret-trailers",
                "--no-divider",
                "--where",
                "end",
                "--if-exists",
                "add",
                "--if-missing",
                "add",
                "--trailer",
                trailer,
            ],
            input=_CO_AUTHOR_LINE.sub(b"", body),
            env=original,
            capture_output=True,
            check=True,
        )
        if [line.rstrip(b"\r\n") for line in _CO_AUTHOR_LINE.findall(updated.stdout)] != [encoded]:
            next_action.report(
                "Gitのtrailer設定により、観測した帰属行を本文へ1行だけ追加できません。",
                next_action="Gitのtrailer設定を確認してからcommitだけを再実行してください。",
            )
            return 1
        message_path.write_bytes(updated.stdout)
        next_action.report(f"コミットの帰属行を自動補正しました: {trailer}", next_action="追加の操作は不要です。")
    return 0


def session_fixture_scope(cwd: pathlib.Path, session_id: str) -> pathlib.Path | None:
    try:
        if not session_id or not cwd.is_relative_to(paths.temp_root_path()):
            return None
        session_root = find_session_temp(session_id)
        if session_root is None:
            return None
        resolved = cwd.resolve(strict=True)
        relative = resolved.relative_to(session_root.resolve(strict=True))
        if len(relative.parts) >= 3 and relative.parts[1] == "pytest":
            return resolved.parents[len(relative.parts) - 2]
    except OSError, ValueError, ManagedTempError:
        return None
    return None


def is_fixture_repository(root: pathlib.Path, cwd: pathlib.Path, session_id: str, environment: dict[str, str]) -> bool:
    if not cwd.is_relative_to(root):
        return False
    try:
        result = git_command.run(
            [
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--absolute-git-dir",
                "--git-common-dir",
                "--git-path",
                "objects",
            ],
            cwd=cwd,
            env=environment,
            text=True,
            capture_output=True,
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    locations = result.stdout.splitlines()
    if result.returncode != 0 or len(locations) != 4:
        return False
    worktree, git_dir, common_dir, objects = map(pathlib.Path, locations)
    return fixture_commit_scope.initialized_repository(root, worktree, git_dir, common_dir, objects, session_id, environment)


def _is_fixture_commit(original: dict[str, str]) -> bool:
    cwd = pathlib.Path.cwd()
    session_id = fixture_commit_scope.session(original)
    root = fixture_commit_scope.process_scope(original) or session_fixture_scope(cwd, session_id)
    return root is not None and is_fixture_repository(root, cwd, session_id, original)


def _explicit_message(arguments: tuple[str, ...], original: dict[str, str]) -> bytes | None:
    options = tuple(shell_checks_git.git_commit_options(arguments))
    names = {name for name, _ in options}
    message_options = {"-m", "--message", "-F", "--file"}
    if names - message_options - {"-q", "--quiet", "-a", "--all", "--allow-empty", "--amend"}:
        return None
    if names & {"-m", "--message"}:
        if names & {"-F", "--file"}:
            return None
        messages = [value for name, value in options if name in {"-m", "--message"} and value is not None]
        return os.fsencode("\n\n".join(messages)) if messages else None
    message_files = [value for name, value in options if name in {"-F", "--file"}]
    if len(message_files) != 1 or message_files[0] in (None, "-"):
        return None
    assert message_files[0] is not None
    path = pathlib.Path(message_files[0])
    if not path.is_absolute():
        prefix = original.get("GIT_PREFIX")
        if prefix is None:
            return None
        path = pathlib.Path.cwd() / prefix / path
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def has_agent_commit_context() -> bool:
    return bool(os.environ.get("CODEX_THREAD_ID") or os.environ.get(commit_hook_environment.CLAUDE_ACTOR_ENV))


def precheck_explicit_message(
    arguments: tuple[str, ...],
    directory: pathlib.Path,
    original: dict[str, str],
    *,
    stage: str,
) -> int:
    body = _explicit_message(arguments, original)
    if body is None:
        return 0
    if any(_existing_hook(name, directory, original) for name in ("prepare-commit-msg", "commit-msg")):
        return 0
    if _is_fixture_commit(original):
        return 0
    return _validate_message(body, original, stage=stage)


def precheck_before_slot(arguments: tuple[str, ...]) -> int:
    hooks = pathlib.Path(os.environ.get(commit_hook_environment.HOOKS_ENV, ""))
    if not hooks.is_absolute() or not has_agent_commit_context():
        return 0
    original = commit_hook_environment.original_environment(hooks, os.environ)
    inherited_venv.restore_launch_environment(original)
    prefix = git_command.run(["rev-parse", "--show-prefix"], env=original, capture_output=True, check=False)
    if prefix.returncode != 0 or prefix.stdout.strip():
        return 0
    original["GIT_PREFIX"] = ""
    return precheck_explicit_message(arguments, hooks, original, stage="検証枠を待つ前に止めた。")


def _precheck(directory: pathlib.Path, original: dict[str, str]) -> int:
    if not has_agent_commit_context():
        return 0
    command = _parent_git_command()
    if command is None or command[0] != "commit":
        return 0
    return precheck_explicit_message(command[1], directory, original, stage="既存のpre-commitを実行する前に止めた。")


def run_hook(name: str, arguments: list[str], directory: pathlib.Path) -> int:
    original = commit_hook_environment.original_environment(directory, os.environ)
    inherited_venv.restore_launch_environment(original)
    if name == "pre-commit" and (failure := _precheck(directory, original)):
        return failure
    forwarded, status = _forward_existing(name, arguments, directory, original)
    if status:
        return status
    if name == "reference-transaction" and arguments == ["committed"] and original.get(fixture_commit_scope.SCOPE_ENV):
        command = _parent_git_command()
        if command is not None and command[0] == "init" and (git_dir := original.get("GIT_DIR")):
            fixture_commit_scope.observe_initialization(pathlib.Path(git_dir), pathlib.Path.cwd(), original)
    if name != "commit-msg" or len(arguments) != 1:
        return 0
    command = _parent_git_command()
    if command is None or command[0] != "commit" or not shell_checks_git.is_new_commit_message(command[1]):
        return 0
    stage = "既存のcommit-msgは終了0。" if forwarded else "既存のcommit-msgはありません。"
    message_path = pathlib.Path(arguments[0])
    return _validate_message(message_path.read_bytes(), original, stage=stage, message_path=message_path)


def main() -> int:
    if sys.argv[1:3] == ["--precheck-before-slot", "--"]:
        try:
            return precheck_before_slot(tuple(sys.argv[3:]))
        except (OSError, subprocess.SubprocessError) as error:
            next_action.report(
                str(error),
                next_action=(
                    "Gitの設定とメッセージの取得先を確認し、atk run-script commit-with-timeout を同じ引数で実行してください。"
                ),
            )
            return 1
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
