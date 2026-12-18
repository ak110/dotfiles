from __future__ import annotations

import pathlib
import tomllib

from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.shell_cwd import bash_invocation_cwds
from agent_toolkit._common.shell_segments import extract_execution_segments, resolve_execution_segment
from agent_toolkit._hooks.notice import _WARN_TAG
from agent_toolkit._hooks.notice_text import PYFLTR_SHORT_STATIC_FILE
from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_SHORT_CHECKS = {"ruff-format", "ruff-check", "ty", "file-lines", "claude-plugin-validate"}
_FILE_SUFFIXES = {
    ".py",
    ".pyi",
    ".md",
    ".c",
    ".h",
    ".js",
    ".json",
    ".ts",
    ".tsx",
    ".toml",
    ".yaml",
    ".yml",
    ".sh",
    ".ps1",
    ".rs",
}


def _names(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def _option(args: tuple[str, ...], flag: str) -> str | None:
    value = None
    for index, word in enumerate(args):
        if word.startswith(flag + "="):
            value = word.partition("=")[2]
        elif word == flag and index + 1 < len(args):
            value = args[index + 1]
    return value


def _static_location(root: pathlib.Path, parts: tuple[str, ...]) -> pathlib.Path | None:
    for value in parts:
        if not value or is_unknown_word(value) or any(char in value for char in "$`~*?"):
            return None
        root /= value
    return root


def _execution_cwd(command: str, words: tuple[str, ...], location: str) -> pathlib.Path | None:
    if not location:
        return None
    path = pathlib.Path(location)
    directories: tuple[str, ...] = ()
    if any(flag in command for flag in ("--directory", "--chdir", "-C")):
        positions = {
            parsed.directories
            for segment in extract_execution_segments(command)
            if (parsed := resolve_execution_segment(list(segment.raw_tokens), runtime_options=True)).resolved
            and parsed.tokens == words
        }
        if len(positions) != 1:
            return None
        (directories,) = positions
    return _static_location(path, directories)


def _registered(cwd: pathlib.Path) -> set[str] | None:
    project = cwd / "pyproject.toml"
    if not project.exists():
        return set()
    try:
        if project.is_symlink() or not project.is_file() or project.stat().st_size > 1024 * 1024:
            return None
        with project.open("rb") as stream:
            tool = tomllib.load(stream).get("tool", {}).get("pyfltr", {})
        keys = {key.replace("_", "-"): value for key, value in tool.items()}
        return {name.replace("_", "-") for name in keys.get("custom-commands", {})}
    except AttributeError, OSError, TypeError, ValueError:
        return None


def short_static_file_warning(command: str, cwd: str) -> str | None:
    for inv, position in bash_invocation_cwds(command, cwd, effects=True):
        words = inv.static_tokens
        if (
            not inv.execution_known
            or len(words) < 4
            or pathlib.PurePath(words[0]).name not in {"pyfltr", "pyfltr.exe"}
            or words[1] != "run"
        ):
            continue
        args = words[2 : words.index("--")] if "--" in words else words[2:]
        if "--help" in args or "-h" in args:
            continue
        checks = _SHORT_CHECKS | _names(_option(args, "--commands") or "")
        location = _execution_cwd(command, words, position.path) if position.resolved else None
        if location is None:
            continue
        work_dir = _option(args, "--work-dir")
        config_dir = _static_location(location, (work_dir,)) if work_dir is not None else location
        if config_dir is None:
            continue
        for option, value in zip(args, args[1:], strict=False):
            if option != "--short-static" or not value or value.startswith("-") or is_unknown_word(value):
                continue
            names = _names(value)
            if not names or names <= checks:
                continue
            path = pathlib.Path(value)
            if not ("/" in value or "\\" in value or path.suffix.lower() in _FILE_SUFFIXES or (location / path).is_file()):
                continue
            known = _registered(config_dir)
            if known is not None and not names <= (known | checks):
                return _llm_notice(PYFLTR_SHORT_STATIC_FILE, tag=_WARN_TAG, subject=command, removable_cause=True)
    return None
