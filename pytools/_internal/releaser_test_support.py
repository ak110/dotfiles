import subprocess
from pathlib import Path


def setup_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
    for key, value in [
        ("user.email", "test@example.com"),
        ("user.name", "test"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)


def make_commit(path: Path, message: str) -> None:
    subprocess.run(
        ["git", "-C", str(path), "commit", "--allow-empty", "-m", message],
        check=True,
    )
