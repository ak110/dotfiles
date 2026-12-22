"""公開前に読める投稿内容だけをghの引数から取り出す。  pyfltr: allow-comment"""

import codecs
import contextlib
import json
import re
from collections.abc import Iterator
from pathlib import Path

from agent_toolkit._atk.config_settings import saved_private_terms
from agent_toolkit._common.bash_invocations import is_unknown_word
from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
from agent_toolkit._git.public_destination import default_repo, private_repository

_ACTIONS = {
    "issue": {"create", "edit", "comment", "close", "reopen"},
    "pr": {"create", "edit", "comment", "review", "merge", "close", "reopen"},
    "release": {"create", "edit"},
}
_FILE_FLAGS = {"--body-file", "--notes-file", "-F"}
_FIELDS = {"--field", "--raw-field", "-f", "-F"}
_TEXT_FLAGS = {"--title", "--body", "--notes", "--subject"}


def _file_content(value: str, cwd: CwdResolution, *, payload: bool = False) -> Iterator[Content]:
    if value == "-" or is_unknown_word(value):
        return
    path = Path(value)
    if not path.is_absolute():
        if not cwd.resolved:
            return
        path = Path(cwd.path) / path
    try:
        if path.is_file():
            raw = path.read_bytes()
            encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
            data = raw.decode(encoding, errors="replace")
            if payload:
                with contextlib.suppress(ValueError):
                    data = json.dumps(json.loads(data), ensure_ascii=False)
            for number, line in enumerate(data.splitlines(), 1):
                yield Content(f"{value}:{number}", line)
    except OSError:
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
            yield from _file_content(value, cwd, payload=True)
        elif key in _FIELDS:
            field, _, text = value.partition("=")
            if key in {"-F", "--field"} and text.startswith("@"):
                yield from _file_content(text[1:], cwd)
            elif not is_unknown_word(text):
                yield Content(field, text)


def _value_flags(positionals: list[str]) -> set[str]:
    if not positionals:
        return {"--hostname"}
    if positionals[0] == "api":
        return _FIELDS | {
            "--input",
            "-H",
            "--header",
            "--method",
            "-X",
            "--hostname",
            "--jq",
            "-q",
            "--template",
            "-t",
            "--cache",
        }
    flags = _TEXT_FLAGS | _FILE_FLAGS | {"--target", "--template", "--milestone", "--project"}
    if positionals[0] == "release":
        return flags | {"-n", "-t"}
    if positionals[1:2] in (["review"], ["merge"], ["comment"]):
        return flags | {"-b", "-t", "-A", "--author-email", "--match-head-commit"}
    if positionals[1:2] in (["close"], ["reopen"]):
        return flags | {"-c", "--comment", "--reason", "-r"}
    return flags | {"-b", "-t", "--base", "--head", "--label", "--assignee", "--reviewer", "-H", "-B", "-l", "-a", "-r"}


def _arguments(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], str | None]:
    # 宛先オプションはコマンド名の前後に置ける。本文などの値は位置引数から除く。  pyfltr: allow-comment
    positionals = []
    repo = None
    it = iter(tokens)
    for token in it:
        if token == "--":
            positionals.extend(it)
            break
        if not token.startswith("-"):
            positionals.append(token)
            continue
        name, sep, value = token.partition("=")
        if name in {"-R", "--repo"}:
            repo = value if sep else next(it, "")
        elif token.startswith("-R"):
            repo = token[2:]
        elif not sep and name in _value_flags(positionals):
            next(it, None)
    return tuple(positionals), repo


def _destination(args: tuple[str, ...], repo: str | None, cwd: CwdResolution) -> str:
    if args[0] == "api":
        match = re.match(r"^/?repos/([^/]+/[^/?]+)/", args[1] if len(args) > 1 else "")
        return match[1] if match else ""
    if (
        args[0] in {"pr", "issue"}
        and args[1] != "create"
        and len(args) > 2
        and (match := re.match(r"^https://github.com/([^/]+/[^/]+)/(?:issues|pull)/", args[2]))
    ):
        return match[1] if repo is None or repo == match[1] else ""
    if repo is not None:
        return repo
    return default_repo(Path(cwd.path)) if cwd.resolved else ""


def _contents(args: tuple[str, ...], tokens: tuple[str, ...], position: CwdResolution) -> Iterator[Content]:
    if args[0] == "api":
        yield from _api_content(tokens, position)
        return
    text = _TEXT_FLAGS | ({"-n", "-t"} if args[0] == "release" else {"-b", "-t"})
    if args[1] in {"close", "reopen"}:
        text |= {"-c", "--comment"}
    for flag, value in _options(tokens, text | _FILE_FLAGS | {"--repo", "-R"}):
        if flag in {"--repo", "-R"}:
            continue
        if flag in _FILE_FLAGS:
            yield from _file_content(value, position)
        elif not is_unknown_word(value):
            yield Content(flag, value)


def check_posts(command: str, cwd: str) -> tuple[str, str]:
    for invocation, position in bash_invocation_cwds(command, cwd):
        tokens = invocation.segment.tokens
        if not tokens or Path(tokens[0]).name not in {"gh", "gh.exe"}:
            continue
        args, explicit_repo = _arguments(tokens[1:])
        if not args or "--help" in args:
            continue
        if args[0] == "api":
            options = list(_options(tokens[1:], _FIELDS | {"--method", "-X", "--input"}))
            if not options or any(k in {"--method", "-X"} and v.upper() in {"GET", "HEAD", "OPTIONS"} for k, v in options):
                continue
            if "graphql" in args and any(v.startswith("query=") and "mutation" not in v for _, v in options):
                continue
        elif len(args) < 2 or args[1] not in _ACTIONS.get(args[0], set()):
            continue
        terms = saved_private_terms()
        if not terms:
            return "", "非公開の語の一覧が空か読めないため、投稿内容を照合していません。"
        matches = find_matches(_contents(args, tokens[1:], position), terms)
        if not matches:
            continue
        repo = _destination(args, explicit_repo, position)
        if repo and private_repository(repo, Path(cwd)):
            continue
        match = matches[0]
        return f"{match.location}: 非公開の語 {match.term!r} を取り除いてから投稿してください。", ""
    return "", ""
