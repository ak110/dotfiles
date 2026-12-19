"""公開前に読める投稿内容だけをghの引数から取り出す。  pyfltr: allow-comment"""

import re
from collections.abc import Iterator
from pathlib import Path

from agent_toolkit._atk.config_settings import saved_private_terms
from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
from agent_toolkit._git.public_destination import default_repo, private_repository

_ACTIONS = {
    "issue": {"create", "edit", "comment"},
    "pr": {"create", "edit", "comment", "review", "merge"},
    "release": {"create", "edit"},
}
_FILE_FLAGS = {"--body-file", "--notes-file", "-F"}
_FIELDS = {"--field", "--raw-field", "-f", "-F"}
_TEXT_FLAGS = {"--title", "--body", "--notes", "--subject"}


def _file_content(value: str, cwd: CwdResolution) -> Iterator[Content]:
    if value == "-" or is_unknown_word(value):
        return
    path = Path(value)
    if not path.is_absolute():
        if not cwd.resolved:
            return
        path = Path(cwd.path) / path
    try:
        if path.is_file():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                yield Content(f"{value}:{number}", line)
    except OSError, UnicodeError:
        return


def _options(args: tuple[str, ...], names: set[str]) -> Iterator[tuple[str, str]]:
    it = iter(args)
    for token in it:
        if token == "--":
            break
        name, sep, value = token.partition("=")
        if name in names:
            yield name, value if sep else next(it, "")
        elif token[:2] in names and len(token) > 2:
            yield token[:2], token[2:]


def _api_content(args: tuple[str, ...], cwd: CwdResolution) -> Iterator[Content]:
    values = list(_options(args, _FIELDS | {"--input", "--method", "-X"}))
    method = next((v.upper() for k, v in values if k in {"--method", "-X"}), "POST")
    if method in {"GET", "HEAD", "OPTIONS"}:
        return
    for key, value in values:
        if key == "--input":
            yield from _file_content(value, cwd)
        elif key in _FIELDS:
            field, _, text = value.partition("=")
            if key in {"-F", "--field"} and text.startswith("@"):
                yield from _file_content(text[1:], cwd)
            elif not is_unknown_word(text):
                yield Content(field, text)


def _destination(args: tuple[str, ...], cwd: CwdResolution) -> str:
    if "api" in args[:1]:
        for part in args[1:]:
            if match := re.match(r"^/?repos/([^/]+/[^/?]+)/", part):
                return match[1]
        return ""
    for _, repo in _options(args, {"--repo", "-R"}):
        return repo
    for token in args:
        if match := re.match(r"^https://github.com/([^/]+/[^/]+)/(?:issues|pull)/", token):
            return match[1]
    return default_repo(Path(cwd.path)) if cwd.resolved else ""


def _contents(args: tuple[str, ...], position: CwdResolution) -> Iterator[Content]:
    if args[0] == "api":
        yield from _api_content(args[1:], position)
        return
    text = _TEXT_FLAGS | ({"-n", "-t"} if args[0] == "release" else {"-b", "-t"})
    for flag, value in _options(args[2:], text | _FILE_FLAGS):
        if flag in _FILE_FLAGS:
            yield from _file_content(value, position)
        elif not is_unknown_word(value):
            yield Content(flag, value)


def check_posts(command: str, cwd: str) -> tuple[str, str]:
    for invocation, position in bash_invocation_cwds(command, cwd):
        tokens = invocation.segment.tokens
        if not tokens or Path(tokens[0]).name not in {"gh", "gh.exe"}:
            continue
        args = tokens[1:]
        while args and args[0].startswith("-"):
            args = args[2:] if args[0] in {"--repo", "-R", "--hostname"} else args[1:]
        if not args or "--help" in args:
            continue
        if args[0] == "api":
            options = list(_options(args[1:], _FIELDS | {"--method", "-X", "--input"}))
            if not options or any(k in {"--method", "-X"} and v.upper() in {"GET", "HEAD", "OPTIONS"} for k, v in options):
                continue
            if "graphql" in args and any(v.startswith("query=") and "mutation" not in v for _, v in options):
                continue
        elif len(args) < 2 or args[1] not in _ACTIONS.get(args[0], set()):
            continue
        terms = saved_private_terms()
        if not terms:
            return "", "非公開の語の一覧が空か読めないため、投稿内容を照合していません。"
        matches = find_matches(_contents(args, position), terms)
        if not matches:
            continue
        repo = _destination(args if args[0] == "api" else tokens[1:], position)
        if repo and private_repository(repo, Path(cwd)):
            continue
        match = matches[0]
        return f"{match.location}: 非公開の語 {match.term!r} を取り除いてから投稿してください。", ""
    return "", ""
