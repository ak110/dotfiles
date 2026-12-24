import os
import pathlib
import re
import secrets

from pytools._internal import common

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def default_token_path() -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "media-remote" / "token.txt"


def load_or_create_token(path: pathlib.Path) -> str:
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if existing and _TOKEN_PATTERN.fullmatch(existing):
        return existing
    token = secrets.token_urlsafe(32)
    common.atomic_write_text(path, token + "\n", tag="media-remote")
    return token
