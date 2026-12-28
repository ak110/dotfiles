import pathlib
import subprocess

from agent_toolkit._git import command as _command

WORKTREE_PARENT = pathlib.PurePosixPath(".claude/worktrees")
IGNORE_PATTERN = "/.claude/worktrees/"
_TIMEOUT = 120


class ExcludeError(Exception):
    def __init__(self, stage: str, path: pathlib.Path, detail: str = "") -> None:
        super().__init__(f"{stage}: {path}" + (f" ({detail})" if detail else ""))
        self.stage = stage
        self.path = path
        self.detail = detail


def _check_ignored(repo: pathlib.Path) -> subprocess.CompletedProcess[str]:
    args = ["check-ignore", "-q", f"{WORKTREE_PARENT}/"]
    try:
        return _command.run(args, repo, capture_output=True, text=True, check=False, timeout=_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(_command.command_line(args), returncode=127, stdout="", stderr=str(error))


def ensure_excluded(repo: pathlib.Path) -> None:
    check = _check_ignored(repo)
    if check.returncode == 0:
        return
    if check.returncode != 1:
        raise ExcludeError("check", repo, check.stderr.strip())
    try:
        path_text = _command.query(
            ["rev-parse", "--path-format=absolute", "--git-path", "info/exclude"], repo, timeout=_TIMEOUT
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ExcludeError("path", repo, str(error)) from error
    if not path_text:
        raise ExcludeError("path", repo)
    exclude = pathlib.Path(path_text.strip())
    try:
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if IGNORE_PATTERN not in existing.splitlines():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            prefix = "" if not existing or existing.endswith(("\n", "\r")) else "\n"
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write(f"{prefix}{IGNORE_PATTERN}\n")
    except (OSError, UnicodeError) as error:
        raise ExcludeError("write", exclude, str(error)) from error
    if _check_ignored(repo).returncode != 0:
        raise ExcludeError("verify", repo)
