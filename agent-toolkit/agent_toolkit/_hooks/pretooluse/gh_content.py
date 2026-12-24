"""公開前にghの投稿内容を取り出して照合し、読めなかった内容は照合していないと知らせる。  pyfltr: allow-comment"""

import codecs
import contextlib
import dataclasses
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from agent_toolkit._atk.config_settings import saved_private_terms
from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN, BashInvocation, StdoutConnection, SubstitutionScope
from agent_toolkit._common.powershell_commands import powershell_commands
from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
from agent_toolkit._git.public_destination import default_repo, private_repository
from agent_toolkit._hooks.notice import NoticeText
from agent_toolkit._hooks.notice_render import posted_content_not_checked
from agent_toolkit._hooks.notice_text import PRIVATE_TERMS_UNAVAILABLE

_ACTIONS = {
    "issue": {"create", "edit", "comment", "close", "reopen"},
    "pr": {"create", "edit", "comment", "review", "merge", "close", "reopen"},
    "release": {"create", "edit"},
    "gist": {"create", "edit"},
    "repo": {"create", "edit"},
    "label": {"create", "edit"},
}
_FILE_FLAGS = {"--body-file", "--notes-file", "-F"}
_FIELDS = {"--field", "--raw-field", "-f", "-F"}
_TEXT_FLAGS = {"--title", "--body", "--notes", "--subject"}
_PROSE_FIELDS = {"title", "body", "description", "name", "message", "query"}
_FILE_READERS = {"cat", "head", "tail"}
_COUNT_FLAGS = {"-n", "-c", "--lines", "--bytes"}
_PRINTERS = {"echo", "printf"}
_SILENT_COMMANDS = {
    *("cd", "set", "shopt", "export", "declare", "local", "readonly", "unset", "shift", "trap", "exit", "return"),
    *(":", "true", "false", "test", "[", "[[", "sleep", "mkdir", "touch", "rm", "cp", "mv"),
}
_GIST_FLAGS = {"--desc", "-d", "--filename", "-f"}
_GIST_FILE_FLAGS = {"--add", "-a"}
_CD_COMMANDS = {"cd", "chdir", "sl", "pushd", "set-location", "push-location"}
_POWERSHELL_READERS = ("get-", "test-", "select-", "write-", "resolve-", "cat", "gc", "type", "gh", "git")
# 内容を読んだコマンド置換を、引数の中で指す文字の先頭。  # pyfltr: allow-comment
_FIRST_SUBSTITUTION = 0xF0000
_UNREAD_VALUE = re.compile(rf"[{STATIC_UNKNOWN}\U000f0000-\U000ffffd]")


class _Unread(NamedTuple):
    location: str


type _Part = Content | _Unread


class _Substitution(NamedTuple):
    parts: tuple[_Part, ...]
    process: bool


class _Write(NamedTuple):
    """同じコマンドで先に書くファイル。`replaces`は、`conditions`が満たされた時に元の内容を消すか。  pyfltr: allow-comment"""

    path: Path
    parts: tuple[_Part, ...]
    replaces: bool = False
    conditions: frozenset[object] = frozenset()


@dataclasses.dataclass(frozen=True)
class _Post:
    tokens: tuple[str, ...]
    position: CwdResolution
    stdin: tuple[_Part, ...] | None = None
    """標準入力の内容。何も渡していないか、渡すものが分からなければ`None`。  pyfltr: allow-comment"""

    substitutions: Mapping[str, _Substitution] = dataclasses.field(default_factory=dict)
    """`tokens`の中の文字が指すコマンド置換の出力。  pyfltr: allow-comment"""

    writes: tuple[_Write, ...] = ()
    """同じコマンドで先に行う書き込み。古い順に並べる。  pyfltr: allow-comment"""

    conditions: frozenset[object] = frozenset()


def _known(location: str, text: str, post: _Post) -> Iterator[_Part]:
    """引数に直接書いた値と、その中のコマンド置換の出力を返す。  pyfltr: allow-comment"""
    yield Content(location, text)
    for mark in _UNREAD_VALUE.findall(text):
        found = post.substitutions.get(mark)
        yield from _located(location, found.parts if found else (_Unread(location),))


def _located(location: str, parts: Iterable[_Part]) -> Iterator[_Part]:
    """読めない所を、投稿の引数の名前で示す。  pyfltr: allow-comment"""
    return (part if isinstance(part, Content) else _Unread(location) for part in parts)


def _absolute(value: str, position: CwdResolution) -> Path | None:
    if _UNREAD_VALUE.search(value):
        return None
    if not position.resolved and not os.path.isabs(value):
        return None
    return Path(os.path.normpath(Path(position.path) / value))


def _file_content(flag: str, value: str, post: _Post, *, payload: bool = False) -> Iterator[_Part]:
    if value == "-":
        parts = post.stdin if post.stdin is not None else (_Unread(""),)
        yield from _located(f"{flag} -", parts)
        return
    if (found := post.substitutions.get(value)) is not None and found.process:
        yield from _located(flag, found.parts)
        return
    path = _absolute(value, post.position)
    if path is None:
        yield _Unread(flag)
        return
    # 投稿の前に必ず行う上書きだけが、前の内容を消す。ほかは、書いた内容と元の内容の両方を読む。  # pyfltr: allow-comment
    writes = [write for write in post.writes if write.path == path]
    for write in reversed(writes):
        yield from _located(flag, write.parts)
        if write.replaces and write.conditions <= post.conditions:
            return
    if writes and not path.exists():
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


def _api_content(post: _Post) -> Iterator[_Part]:
    values = list(_options(post.tokens[1:], _FIELDS | {"--input", "--method", "-X"}))
    for key, value in values:
        if key == "--input":
            yield from _file_content(key, value, post, payload=True)
        elif key in _FIELDS:
            field, _, text = value.partition("=")
            if key in {"-F", "--field"} and text.startswith("@"):
                yield from _file_content(f"{key} {field}", text[1:], post)
            elif field in _PROSE_FIELDS:
                yield from _known(field, text, post)
            else:
                yield from (part for part in _known(field, text, post) if isinstance(part, Content))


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
        return _GIST_FLAGS | _GIST_FILE_FLAGS | {"--remove", "-r"}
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


def _contents(args: tuple[str, ...], post: _Post) -> Iterator[_Part]:
    tokens = post.tokens[1:]
    if args[0] == "api":
        yield from _api_content(post)
        return
    if args[0] == "gist":
        for flag, value in _options(tokens, _GIST_FLAGS):
            yield from _known(flag, value, post)
        # 編集は、番号の次の引数と`--add`のファイルを読む。どちらもなければ内容を送らない。  # pyfltr: allow-comment
        added = [path for _, path in _options(tokens, _GIST_FILE_FLAGS)]
        for path in [*args[3:], *added] if args[1] == "edit" else args[2:] or ("-",):
            yield from _file_content("gist", path, post)
        return
    if args[0] in {"repo", "label"}:
        for flag, value in _options(tokens, {"--description", "-d", "--name", "-n"}):
            yield from _known(flag, value, post)
        if args[1] == "create":
            for name in args[2:]:
                yield from _known(args[0], name, post)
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
            yield from _known(flag, value, post)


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
    return not queries or any(_may_mutate(value.removeprefix("query="), post) for value in queries)


def _may_mutate(query: str, post: _Post) -> bool:
    """読めない所があれば、読めた先頭が読み取りの操作でない限り、更新とみなす。  pyfltr: allow-comment"""
    parts = list(_file_content("query", query[1:], post) if query.startswith("@") else _known("query", query, post))
    text = "\n".join(_UNREAD_VALUE.sub("", part.text) for part in parts if isinstance(part, Content)).lstrip()
    unread = any(isinstance(part, _Unread) for part in parts)
    return "mutation" in text or unread and not re.match(r"query\b|\{", text)


def _output(post: _Post) -> tuple[_Part, ...]:
    """`cat <ファイル>`・`echo`・`tee`などが標準出力へ書く内容を返す。ほかのコマンドの出力は読めない。  pyfltr: allow-comment"""
    name, *args = post.tokens
    if name in _SILENT_COMMANDS:
        return ()
    if name in _PRINTERS:
        return tuple(_known(name, " ".join(args), post))
    paths = [
        arg
        for before, arg in zip(post.tokens, args, strict=False)
        if arg == "-" or not arg.startswith("-") and (name == "cat" or before not in _COUNT_FLAGS)
    ]
    if name in _FILE_READERS and paths:
        return tuple(part for path in paths for part in _file_content(path, path, post))
    if name in _FILE_READERS or name == "tee":
        return post.stdin if post.stdin is not None else (_Unread(name),)
    return (_Unread(name),)


class _BashFlow:
    """1つのBashコマンドの中で、出力がコマンド置換・パイプ・ファイルのどこへ渡るかを順に追う。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.substituted: dict[SubstitutionScope, tuple[_Part, ...]] = {}
        self.pipes: dict[SubstitutionScope | None, tuple[StdoutConnection, tuple[_Part, ...]]] = {}
        self.writes: list[_Write] = []
        self.opened: set[StdoutConnection] = set()

    def post(self, invocation: BashInvocation, position: CwdResolution) -> _Post:
        scope = _substitution_scope(invocation)
        stdin = self._stdin(invocation)
        pipe = self.pipes.get(scope)
        if stdin is None and pipe is not None and pipe[0] is not invocation.stdout_connection:
            stdin = pipe[1]
        marks: dict[str, _Substitution] = {}
        tokens = []
        for token, scopes in zip(invocation.variable_tokens, invocation.token_substitutions, strict=True):
            if scopes:
                parts = [part for found in scopes for part in self._substituted(found)]
                # 置換の数を超える読めない所は、読めない変数である。  # pyfltr: allow-comment
                if token.count(STATIC_UNKNOWN) > len(scopes):
                    parts.append(_Unread(""))
                mark = chr(_FIRST_SUBSTITUTION + len(marks))
                marks[mark] = _Substitution(tuple(parts), any(found.process for found in scopes))
                token = token.replace(STATIC_UNKNOWN, mark)
            tokens.append(token)
        return _Post(tuple(tokens), position, stdin, marks, tuple(self.writes), invocation.conditions)

    def _substituted(self, scope: SubstitutionScope) -> tuple[_Part, ...]:
        return self.substituted.get(scope, (_Unread(""),))

    def _stdin(self, invocation: BashInvocation) -> tuple[_Part, ...] | None:
        text = invocation.stdin_text
        if text is None:
            return None
        parts: list[_Part] = [Content(f"stdin:{number}", line) for number, line in enumerate(text.splitlines(), 1)]
        if invocation.stdin_expands:
            for display, scope in invocation.stdin_substitutions:
                text = text.replace(display, "", 1)
                parts.extend(self._substituted(scope))
            if re.search(r"(?<!\\)[$`]", text):
                parts.append(_Unread(""))
        return tuple(parts)

    def record(self, invocation: BashInvocation, post: _Post) -> None:
        """呼び出しの出力を、渡す先へ加える。  pyfltr: allow-comment"""
        if invocation.function_call:
            return
        scope = _substitution_scope(invocation)
        connection = invocation.stdout_connection
        output = invocation.variable_outputs[0]
        if post.tokens:
            content = _output(post)
        else:
            # `$(<file)`は読めない。代入だけの文と`> file`は何も出力しない。  # pyfltr: allow-comment
            content = () if invocation.standalone_assignments or connection is not None else (_Unread(""),)
        if post.tokens[:1] == ("tee",):
            options = [value for value in post.tokens[1:] if value.startswith("-")]
            # 追記を含まないと分かる指定だけを、上書きとみなす。  # pyfltr: allow-comment
            replaces = all(re.fullmatch(r"--|-[ip]+|--[io].*", option) for option in options)
            for value in post.tokens[1:]:
                if value not in options and (path := _absolute(value, post.position)) is not None:
                    self.writes.append(_Write(path, content, replaces, invocation.conditions))
        pipe = self.pipes.pop(scope, None)
        if scope is not None:
            self.substituted[scope] = (*self.substituted.get(scope, ()), *(content if connection is None else ()))
        if connection is None:
            return
        if isinstance(output, str):
            path = _absolute(output, post.position)
            if path is not None:
                if connection not in self.opened:
                    self.writes.append(_Write(path, (), not connection.append, invocation.stdout_conditions))
                self.writes.append(_Write(path, content))
            self.opened.add(connection)
        elif invocation.output_pipe:
            self.pipes[scope] = connection, (*(pipe[1] if pipe is not None and pipe[0] is connection else ()), *content)


def _substitution_scope(invocation: BashInvocation) -> SubstitutionScope | None:
    return next((scope for scope in reversed(invocation.cwd_scope) if isinstance(scope, SubstitutionScope)), None)


def _bash_posts(command: str, cwd: str) -> Iterator[_Post]:
    flow = _BashFlow()
    # 変数で名前を渡すコマンドが場所を移すことはまれなので、元の場所のファイルを読む。  # pyfltr: allow-comment
    for invocation, position in bash_invocation_cwds(command, cwd, effects=True, script_bodies=True, unknown_moves=False):
        post = flow.post(invocation, position)
        if post.tokens and Path(post.tokens[0]).name in {"gh", "gh.exe"}:
            yield post
        flow.record(invocation, post)


def _powershell_posts(command: str, cwd: str) -> Iterator[_Post]:
    """投稿のほかに書き換えうるファイルは、今の内容に加えて、読めない内容もあるものとして扱う。  pyfltr: allow-comment"""
    commands, outputs = powershell_commands(command)
    names = [Path(tokens[0].replace("\\", "/")).name.lower() for tokens in commands]
    position = CwdResolution(cwd, bool(cwd) and _CD_COMMANDS.isdisjoint(names))
    changed = [
        word
        for name, tokens in zip(names, commands, strict=True)
        if not name.startswith(_POWERSHELL_READERS)
        for word in tokens[1:]
    ]
    paths = {_absolute(value.replace("\\", "/"), position) for value in (*outputs, *changed)}
    writes = tuple(_Write(path, (_Unread(""),)) for path in paths if path is not None)
    for name, tokens in zip(names, commands, strict=True):
        if name in {"gh", "gh.exe"}:
            # `\`はパスの区切りなので、Windows以外でも同じパスとして読めるよう直す。  # pyfltr: allow-comment
            yield _Post(tuple(token.replace("\\", "/") for token in tokens), position, writes=writes)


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
        unread = list(dict.fromkeys(part.location for part in parts if isinstance(part, _Unread)))
        matches = find_matches([part for part in parts if isinstance(part, Content)], terms)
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
