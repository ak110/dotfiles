"""公開前にghの投稿内容を取り出して照合し、読めなかった内容は照合していないと知らせる。  pyfltr: allow-comment"""

import codecs
import contextlib
import dataclasses
import json
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from agent_toolkit._atk.config_settings import saved_private_terms
from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN, BashInvocation
from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
from agent_toolkit._common.shell_segments import extract_execution_segments
from agent_toolkit._git.public_destination import default_repo, private_repository
from agent_toolkit._hooks.notice import NoticeText
from agent_toolkit._hooks.notice_render import posted_content_not_checked
from agent_toolkit._hooks.notice_text import PRIVATE_TERMS_UNAVAILABLE

_ACTIONS = {
    "issue": {"create", "edit", "comment", "close", "reopen"},
    "pr": {"create", "edit", "comment", "review", "merge", "close", "reopen"},
    "release": {"create", "edit"},
    "gist": {"create"},
    "repo": {"create", "edit"},
    "label": {"create", "edit"},
}
_FILE_FLAGS = {"--body-file", "--notes-file", "-F"}
_FIELDS = {"--field", "--raw-field", "-f", "-F"}
_TEXT_FLAGS = {"--title", "--body", "--notes", "--subject"}
_PROSE_FIELDS = {"title", "body", "description", "name", "message", "query"}
_FILE_READERS = {"cat", "head", "tail"}
_GIST_FLAGS = {"--desc", "-d", "--filename", "-f"}
_CD_COMMANDS = {"cd", "chdir", "sl", "pushd", "set-location", "push-location"}


@dataclasses.dataclass(frozen=True)
class _Post:
    tokens: tuple[str, ...]
    position: CwdResolution
    stdin: tuple[Content, ...] | None = None
    """標準入力の内容。読めなければ`None`。  pyfltr: allow-comment"""

    substitutions: tuple[tuple[Content, ...], ...] = ()
    """引数の`$(cat …)`などが読む内容。  pyfltr: allow-comment"""

    written: Mapping[Path, tuple[Content, ...] | None] = dataclasses.field(default_factory=dict)
    """同じコマンドで先に書き出すファイルの内容。読めなければ`None`。  pyfltr: allow-comment"""


class _Unread(NamedTuple):
    location: str


def _known(location: str, text: str) -> Iterator[Content | _Unread]:
    yield Content(location, text)
    for _ in range(text.count(STATIC_UNKNOWN)):
        yield _Unread(location)


def _absolute(value: str, position: CwdResolution) -> Path | None:
    if STATIC_UNKNOWN in value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return Path(os.path.normpath(Path(position.path) / path)) if position.resolved else None


def _file_content(flag: str, value: str, post: _Post, *, payload: bool = False) -> Iterator[Content | _Unread]:
    if value == "-":
        yield from post.stdin if post.stdin is not None else (_Unread(f"{flag} -"),)
        return
    path = _absolute(value, post.position)
    if path is None or path in post.written:
        written = post.written.get(path) if path is not None else None
        yield from written if written is not None else (_Unread(flag),)
        return
    try:
        raw = path.read_bytes()
    except OSError, ValueError:
        yield _Unread(flag)
        return
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
    data = raw.decode(encoding, errors="replace")
    if payload:
        with contextlib.suppress(ValueError):
            data = json.dumps(json.loads(data), ensure_ascii=False)
    for number, line in enumerate(data.splitlines(), 1):
        yield Content(f"{value}:{number}", line)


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


def _api_content(post: _Post) -> Iterator[Content | _Unread]:
    values = list(_options(post.tokens[1:], _FIELDS | {"--input", "--method", "-X"}))
    for key, value in values:
        if key == "--input":
            yield from _file_content(key, value, post, payload=True)
        elif key in _FIELDS:
            field, _, text = value.partition("=")
            if key in {"-F", "--field"} and text.startswith("@"):
                yield from _file_content(f"{key} {field}", text[1:], post)
            elif field in _PROSE_FIELDS:
                yield from _known(field, text)
            else:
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
    if positionals[0] == "gist":
        return _GIST_FLAGS
    if positionals[0] in {"repo", "label"}:
        return {
            "--description",
            "-d",
            "--homepage",
            "-h",
            "--color",
            "-c",
            "--name",
            "-n",
            "--source",
            "-s",
            "--team",
            "--clone",
        }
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
    if args[0] == "gist":
        return ""
    if args[0] == "repo" and len(args) > 2:
        return args[2]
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


def _contents(args: tuple[str, ...], post: _Post) -> Iterator[Content | _Unread]:
    tokens = post.tokens[1:]
    if args[0] == "api":
        yield from _api_content(post)
        return
    if args[0] == "gist":
        for flag, value in _options(tokens, _GIST_FLAGS):
            yield from _known(flag, value)
        for path in args[2:] or ("-",):
            yield from _file_content("gist", path, post)
        return
    if args[0] in {"repo", "label"}:
        for flag, value in _options(tokens, {"--description", "-d", "--name", "-n"}):
            yield from _known(flag, value)
        if args[1] == "create":
            yield from (Content(args[0], name) for name in args[2:])
        return
    text = _TEXT_FLAGS | ({"-n", "-t"} if args[0] == "release" else {"-b", "-t"})
    if args[1] in {"close", "reopen"}:
        text |= {"-c", "--comment"}
    for flag, value in _options(tokens, text | _FILE_FLAGS | {"--repo", "-R"}):
        if flag in {"--repo", "-R"}:
            continue
        if flag in _FILE_FLAGS:
            yield from _file_content(flag, value, post)
        else:
            yield from _known(flag, value)


def _is_post(args: tuple[str, ...], post: _Post) -> bool:
    if not args or "--help" in args:
        return False
    if args[0] != "api":
        return (
            len(args) > 1 and args[1] in _ACTIONS.get(args[0], set()) and not (args[0] == "repo" and "--private" in post.tokens)
        )
    options = list(_options(post.tokens[1:], _FIELDS | {"--method", "-X", "--input"}))
    if not options or any(k in {"--method", "-X"} and v.upper() in {"GET", "HEAD", "OPTIONS"} for k, v in options):
        return False
    if "graphql" not in args:
        return True
    queries = [value for _, value in options if value.startswith("query=")]
    return not queries or any("mutation" in _query_text(value, post) for value in queries)


def _query_text(value: str, post: _Post) -> str:
    text = value.removeprefix("query=")
    if not text.startswith("@"):
        return text
    lines = []
    for part in _file_content("query", text[1:], post):
        if isinstance(part, _Unread):
            return "mutation"
        lines.append(part.text)
    return "\n".join(lines)


def _reader_content(
    invocation: BashInvocation, position: CwdResolution, written: Mapping[Path, tuple[Content, ...] | None]
) -> tuple[Content, ...] | None:
    """`cat <ファイル>`などが出力しうる内容を返す。読むだけの操作でないか、内容を読めなければ`None`。  pyfltr: allow-comment"""
    tokens = invocation.variable_tokens
    if not tokens or tokens[0] not in _FILE_READERS:
        return None
    paths = [token for token in tokens[1:] if not re.fullmatch(r"-.*|\+?\d+", token)]
    if not paths:
        return _stdin_content(invocation)
    parts = [part for path in paths for part in _file_content(path, path, _Post((), position, written=written))]
    contents = tuple(part for part in parts if isinstance(part, Content))
    return contents if len(contents) == len(parts) else None


def _stdin_content(invocation: BashInvocation) -> tuple[Content, ...] | None:
    text = invocation.stdin_text
    if text is None or invocation.stdin_expands and re.search(r"(?<!\\)[$`]", text):
        return None
    return tuple(Content(f"stdin:{number}", line) for number, line in enumerate(text.splitlines(), 1))


def _bash_posts(command: str, cwd: str) -> Iterator[_Post]:
    captured: list[tuple[Content, ...]] = []
    piped: tuple[Content, ...] | None = None
    written: dict[Path, tuple[Content, ...] | None] = {}
    for invocation, position in bash_invocation_cwds(command, cwd, effects=True):
        tokens = invocation.variable_tokens
        content = _reader_content(invocation, position, written)
        if tokens and Path(tokens[0]).name in {"gh", "gh.exe"}:
            stdin = piped if invocation.stdin_text is None else _stdin_content(invocation)
            yield _Post(tokens, position, stdin, tuple(captured), dict(written))
        elif invocation.captured:
            captured.extend([content] if content is not None else [])
            continue
        output = invocation.variable_outputs[0]
        if isinstance(output, str) and (path := _absolute(output, position)) is not None:
            written[path] = content
        captured = []
        piped = content if invocation.output_pipe else None


def _powershell_posts(command: str, cwd: str) -> Iterator[_Post]:
    """区切りごとの語で読む。`\\`はパスの区切りなので、エスケープと解釈しないよう`/`へ直す。  pyfltr: allow-comment"""
    segments = extract_execution_segments(command.replace("\\", "/"))
    moved = any(segment.tokens and segment.tokens[0].lower() in _CD_COMMANDS for segment in segments)
    for segment in segments:
        if segment.resolved and segment.tokens and Path(segment.tokens[0]).name.lower() in {"gh", "gh.exe"}:
            tokens = tuple(
                re.sub(r"\$[({]?[\w:]+[)}]?", STATIC_UNKNOWN, str(token)) if getattr(token, "expansion", False) else str(token)
                for token in segment.tokens
            )
            yield _Post(tokens, CwdResolution(cwd, bool(cwd) and not moved))


def check_posts(command: str, cwd: str, *, powershell: bool = False) -> tuple[str, NoticeText | None]:
    notice = None
    for post in (_powershell_posts if powershell else _bash_posts)(command, cwd):
        args, explicit_repo = _arguments(post.tokens[1:])
        if not _is_post(args, post):
            continue
        terms = saved_private_terms()
        if not terms:
            return "", PRIVATE_TERMS_UNAVAILABLE
        parts = list(_contents(args, post))
        # 値を読めない箇所が、内容を読めた置換の数に収まれば、全てを照合できている。  # pyfltr: allow-comment
        unread = [part.location for part in parts if isinstance(part, _Unread)]
        unread = list(dict.fromkeys(unread)) if len(unread) > len(post.substitutions) else []
        contents = [part for part in parts if isinstance(part, Content)]
        matches = find_matches([*contents, *(line for content in post.substitutions for line in content)], terms)
        if not matches and not unread:
            continue
        repo = _destination(args, explicit_repo, post.position)
        if repo and private_repository(repo, Path(cwd)):
            continue
        if matches:
            match = matches[0]
            return f"{match.location}: 非公開の語 {match.term!r} を取り除いてから投稿してください。", None
        notice = notice or posted_content_not_checked(unread)
    return "", notice
