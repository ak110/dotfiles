import re
import subprocess
from pathlib import Path

from agent_toolkit._common import process_tree
from agent_toolkit._git import command


def private_repository(repo: str, cwd: Path) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
        return False
    try:
        result = process_tree.run_with_timeout(
            ["gh", "api", "--hostname", "github.com", f"repos/{repo}", "--jq", ".private"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return result.returncode == 0 and result.stdout.strip() == b"true"


def github_repo(url: str) -> str:
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?", url, re.I
    )
    return match[1] if match else ""


def default_repo(cwd: Path) -> str:
    try:
        return github_repo(command.output(["remote", "get-url", "origin"], cwd))
    except OSError, subprocess.SubprocessError:
        return ""
