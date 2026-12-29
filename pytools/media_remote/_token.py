import os
import pathlib
import re
import secrets

import filelock

from pytools._internal import common

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def default_token_path() -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "media-remote" / "token.txt"


def load_or_create_token(path: pathlib.Path) -> str:
    if existing := _read_token(path):
        return existing
    path.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(f"{path}.lock", timeout=5, preserve_lock_file=True):
        if existing := _read_token(path):
            return existing
        token = secrets.token_urlsafe(32)
        if not common.atomic_write_text(path, token + "\n", tag="media-remote"):
            raise OSError(f"トークンを保存できない: {path}")
        return token


def _read_token(path: pathlib.Path) -> str | None:
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return existing if _TOKEN_PATTERN.fullmatch(existing) else None
