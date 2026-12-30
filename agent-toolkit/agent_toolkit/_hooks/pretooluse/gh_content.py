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
from agent_toolkit._common.bash_invocations import (
    STATIC_UNKNOWN,
    BashInvocation,
    StdoutConnection,
    SubstitutionScope,
    extract_bash_effects,
    unread_sources,
)
from agent_toolkit._common.powershell_commands import powershell_commands, powershell_unread_sources
from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
from agent_toolkit._git.public_destination import default_repo, private_repository
from agent_toolkit._hooks.notice import NoticeText
from agent_toolkit._hooks.notice_render import posted_content_not_checked, private_term, shell_not_executed
from agent_toolkit._hooks.notice_text import GITHUB_COMMAND_NOT_READ, PRIVATE_TERMS_UNAVAILABLE
from agent_toolkit._hooks.pretooluse.file_reads import read_regular_file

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
_FIRST_SUBSTITUTION = 0xF0000
_UNREAD_VALUE = re.compile(rf"[{STATIC_UNKNOWN}\U000f0000-\U000ffffd]")
_SPREAD = "\U000ffffd"
_BASH_SPREAD = re.compile(r"\$[@*]|\$\{[@*][^}]*\}|\$\{\w+\[[@*]\][^}]*\}")
# `@me`と`@copilot`は、ghが担当者の名前として読む値である。 pyfltr: allow-comment(外部制約)
_POWERSHELL_SPREAD = re.compile(r"@(?!(?:me|copilot)$)[A-Za-z_]\w*")
_ALIASES = {"new": "create"}
_GAP = r"[\s\"',]+"
_WORDS = {group: "|".join(sorted(actions | set(_ALIASES))) for group, actions in _ACTIONS.items()}
_ACTION = "|".join(rf"{group}(?:{_GAP}(?:-R|--repo)[ =]\S+)*{_GAP}(?:{words})\b" for group, words in _WORDS.items())
_ANY_ACTION = re.compile(rf"\b(?:{_ACTION}|api{_GAP})", re.ASCII)
_WRITTEN_POST = re.compile(rf"\b(?i:gh(?:\.exe)?)(?:{_GAP}(?:-R|--repo|--hostname)[ =]\S+)*{_GAP}(?:{_ACTION}|api\b)", re.ASCII)
_LINE_CONTINUATION = re.compile(r"[\\`]\r?\n")
_WITHOUT_TEXT = re.compile(
    r"--(?:(?:add|remove|enable|allow)-.+|repo|hostname|web|merge|squash|rebase|delete-branch|auto|disable-auto|admin"
    r"|match-head-commit|author-email|reason|duplicate-of|approve|delete-last|milestone|remove|base|draft|latest|prerelease|tag"
    r"|target|verify-tag|discussion-category|visibility|accept-visibility-change-consequences|default-branch|homepage"
    r"|delete-branch-on-merge|template|color)|-[RwmsrdaBAhc]"
)


class _Unread(NamedTuple):
    location: str


class _File(NamedTuple):
    location: str
    path: Path
    name: str
    payload: bool


type _Part = Content | _Unread | _File


class _Substitution(NamedTuple):
    parts: tuple[_Part, ...]
    process: bool


class _Write(NamedTuple):
    path: Path
    parts: tuple[_Part, ...]
    replaces: bool = False
    conditions: frozenset[object] = frozenset()


@dataclasses.dataclass(frozen=True)
class _Post:
    tokens: tuple[str, ...]
    position: CwdResolution
    stdin: tuple[_Part, ...] | None = None

    substitutions: Mapping[str, _Substitution] = dataclasses.field(default_factory=dict)

    writes: tuple[_Write, ...] = ()

    conditions: frozenset[object] = frozenset()


def _known(location: str, text: str, post: _Post) -> Iterator[_Part]:
    yield Content(location, text)
    for mark in _UNREAD_VALUE.findall(text):
        found = post.substitutions.get(mark)
        yield from _located(location, found.parts if found else (_Unread(location),))


def _located(location: str, parts: Iterable[_Part]) -> Iterator[_Part]:
    return (part if isinstance(part, Content) else part._replace(location=location) for part in parts)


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
    writes = [write for write in post.writes if write.path == path]
    for write in reversed(writes):
        yield from _located(flag, write.parts)
        if write.replaces and write.conditions <= post.conditions:
            return
    if writes and not path.exists():
        return
    yield _File(flag, path, value, payload)


def _read(parts: Iterable[_Part]) -> Iterator[Content | _Unread]:
    for part in parts:
        if isinstance(part, _File):
            yield from _read_file(part)
        else:
            yield part


def _read_file(file: _File) -> Iterator[Content | _Unread]:
    raw = read_regular_file(file.path)
    if raw is None:
        yield _Unread(file.location)
        return
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
    data = raw.decode(encoding, errors="replace")
    if file.payload:
        with contextlib.suppress(ValueError):
            data = json.dumps(json.loads(data), ensure_ascii=False)
    for number, line in enumerate(data.splitlines(), 1):
        yield Content(f"{file.name}:{number}", line)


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
                yield from (part for part in _read(_known(field, text, post)) if isinstance(part, Content))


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
            "--preview",
            "-p",
        }
    flags = _TEXT_FLAGS | _FILE_FLAGS
    if positionals[0] == "release":
        return flags | {"-n", "-t", "--target", "--discussion-category", "--notes-start-tag", "--tag"}
    if positionals[0] == "gist":
        return _GIST_FLAGS | _GIST_FILE_FLAGS | {"--remove", "-r"}
    if positionals[0] == "label":
        return {"--description", "-d", "--color", "-c", "--name", "-n"}
    if positionals[0] == "repo":
        common = {"--description", "-d", "--homepage", "-h"}
        if positionals[1:2] == ["edit"]:
            return common | {
                "--add-topic",
                "--remove-topic",
                "--default-branch",
                "--squash-merge-commit-message",
                "--visibility",
            }
        return common | {
            "--gitignore",
            "-g",
            "--license",
            "-l",
            "--remote",
            "-r",
            "--source",
            "-s",
            "--team",
            "-t",
            "--template",
            "-p",
        }
    flags |= {"--attach", "-b", "-t"}
    if positionals[1:2] in (["review"], ["merge"], ["comment"]):
        return flags | {"-A", "--author-email", "--match-head-commit"}
    if positionals[1:2] in (["close"], ["reopen"]):
        return flags | {"-c", "--comment", "--reason", "-r", "--duplicate-of"}
    flags |= {"--milestone", "-m", "--type", "--parent", "--base", "-B"}
    if positionals[1:2] == ["edit"]:
        return flags | {
            f"--{action}-{field}"
            for action in ("add", "remove")
            for field in ("label", "assignee", "project", "reviewer", "blocked-by", "blocking", "sub-issue")
        }
    flags |= {"--template", "-T", "--project", "-p", "--recover", "--blocked-by", "--blocking"}
    return flags | {"--head", "--label", "--assignee", "--reviewer", "-H", "-l", "-a", "-r"}


def _arguments(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], str | None] | None:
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
        elif token in {"--help", "-h"}:
            return None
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


def _unread_arguments(args: tuple[str, ...], post: _Post, *, found: bool) -> Iterator[_Unread]:
    if _SPREAD in args:
        yield _Unread("まとめて渡した引数")
    if args[0] == "api":
        return
    plain = [
        token
        for before, token in zip(post.tokens, post.tokens[1:], strict=False)
        if not token.startswith("-") and not before.startswith("-")
    ]
    if args[0] in {"pr", "issue"}:
        # 本文を取らない位置に、中身の分からない語があれば、1つの変数に入れたオプションの並びとみなす。
        # pyfltr: allow-comment(判断の理由)
        expected = 2 if args[1] == "create" else 3
        if any(len(token) == 1 and token != _SPREAD and _UNREAD_VALUE.match(token) for token in plain[expected:]):
            yield _Unread("変数で渡した引数")
    if found:
        return
    options = [token.partition("=")[0] if token.startswith("--") else token[:2] for token in post.tokens if token[:1] == "-"]
    if args[1] in {"create", "comment"}:
        if not {"--web", "-w", "--delete-last"}.intersection(options):
            yield _Unread("本文")
        return
    if not options and args[1] == "edit" and any(_UNREAD_VALUE.search(token) for token in args[2:]):
        yield _Unread("変数で渡した引数")
    yield from (_Unread(option) for option in options if not _WITHOUT_TEXT.fullmatch(option))


def _is_post(args: tuple[str, ...], post: _Post) -> bool:
    if not args:
        return False
    if args[0] != "api":
        return (
            len(args) > 1 and args[1] in _ACTIONS.get(args[0], set()) and not (args[0] == "repo" and "--private" in post.tokens)
        )
    options = list(_options(post.tokens[1:], _FIELDS | {"--method", "-X", "--input"}))
    if any(k in {"--method", "-X"} and v.upper() in {"GET", "HEAD", "OPTIONS"} for k, v in options):
        return False
    if not options:
        return _SPREAD in args
    if "graphql" not in args:
        return True
    queries = [value for _, value in options if value.startswith("query=")]
    return not queries or any(_may_mutate(value.removeprefix("query="), post) for value in queries)


def _may_mutate(query: str, post: _Post) -> bool:
    parts = list(_read(_file_content("query", query[1:], post) if query.startswith("@") else _known("query", query, post)))
    text = "\n".join(_UNREAD_VALUE.sub("", part.text) for part in parts if isinstance(part, Content)).lstrip()
    unread = any(isinstance(part, _Unread) for part in parts)
    return "mutation" in text or unread and not re.match(r"query\b|\{", text, re.ASCII)


def _output(post: _Post) -> tuple[_Part, ...]:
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
        for token, source, scopes in zip(
            invocation.variable_tokens, invocation.sources, invocation.token_substitutions, strict=True
        ):
            if _BASH_SPREAD.fullmatch(source.strip('"')):
                token = _SPREAD
            elif scopes:
                parts = [part for found in scopes for part in self._substituted(found)]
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
        if invocation.function_call:
            return
        scope = _substitution_scope(invocation)
        connection = invocation.stdout_connection
        output = invocation.variable_outputs[0]
        if post.tokens:
            content = _output(post)
        else:
            content = () if invocation.standalone_assignments or connection is not None else (_Unread(""),)
        if post.tokens[:1] == ("tee",):
            options = [value for value in post.tokens[1:] if value.startswith("-")]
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
    # 変数で名前を渡すコマンドが場所を移すことはまれなので、元の場所のファイルを読む。
    # pyfltr: allow-comment(判断の理由)
    for invocation, position in bash_invocation_cwds(command, cwd, effects=True, unknown_moves=False):
        post = flow.post(invocation, position)
        if post.tokens and Path(post.tokens[0]).name in {"gh", "gh.exe", _SPREAD}:
            yield post
        flow.record(invocation, post)


def _powershell_posts(command: str, cwd: str) -> Iterator[_Post]:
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
            # `\`はパスの区切りなので、Windows以外でも同じパスとして読めるよう直す。 pyfltr: allow-comment(判断の理由)
            values = (_SPREAD if _POWERSHELL_SPREAD.fullmatch(token) else token.replace("\\", "/") for token in tokens)
            yield _Post(tuple(values), position, writes=writes)


def _hidden_action(args: tuple[str, ...], post: _Post) -> re.Pattern[str] | None:
    if post.tokens[0] == _SPREAD:
        return _WRITTEN_POST
    if args[:1] == (_SPREAD,):
        return _ANY_ACTION
    if args[1:2] == (_SPREAD,) and args[0] in _WORDS:
        return re.compile(rf"\b(?:{_WORDS[args[0]]})\b", re.ASCII)
    return None


def frequent_run_watch(command: str, cwd: str, *, powershell: bool) -> bool:
    for invocation in (_powershell_posts if powershell else _bash_posts)(command, cwd):
        tokens = invocation.tokens[1:]
        parsed = _arguments(tokens)
        if invocation.tokens[0] == _SPREAD or not parsed or parsed[0][:2] != ("run", "watch"):
            continue
        intervals = [value for _, value in _options(tokens, {"-i", "--interval"})]
        try:
            interval = int(intervals[-1], 0) if intervals else 0
        except ValueError:
            return True
        if interval < 15:
            return True
    return False


def post_not_executed(command: str, *, powershell: bool) -> str:
    if powershell:
        commands, outputs = powershell_commands(command)
        return shell_not_executed(chained=len(commands) > 1, file_output=bool(outputs))
    effects = extract_bash_effects(command)
    file_output = any(isinstance(target, str) for item in effects for target in item.variable_outputs)
    return shell_not_executed(chained=len(effects) > 1, file_output=file_output)


def check_posts(command: str, cwd: str, *, powershell: bool = False) -> tuple[str, NoticeText | None]:
    notice = None
    hidden: list[re.Pattern[str]] = []
    posted = False
    for post in (_powershell_posts if powershell else _bash_posts)(command, cwd):
        parsed = _arguments(post.tokens[1:])
        if parsed is None:
            continue
        args, explicit_repo = parsed
        args = (*args[:1], *(_ALIASES.get(word, word) for word in args[1:2]), *args[2:])
        if post.tokens[0] == _SPREAD or not _is_post(args, post):
            if (pattern := _hidden_action(args, post)) is not None:
                hidden.append(pattern)
            continue
        posted = True
        terms = saved_private_terms()
        if not terms:
            return "", PRIVATE_TERMS_UNAVAILABLE
        parts = list(_read(_contents(args, post)))
        parts.extend(_unread_arguments(args, post, found=bool(parts)))
        unread = list(dict.fromkeys(part.location for part in parts if isinstance(part, _Unread)))
        matches = find_matches([part for part in parts if isinstance(part, Content)], terms)
        if not matches and not unread:
            continue
        repo = _destination(args, explicit_repo, post.position)
        if repo and private_repository(repo, Path(cwd)):
            continue
        if matches:
            match = matches[0]
            return private_term(match.location, match.term), None
        notice = notice or posted_content_not_checked(unread)
    text = _LINE_CONTINUATION.sub(" ", command)
    unread_command = (powershell_unread_sources if powershell else unread_sources)(command)
    if (unread_command and _WRITTEN_POST.search(text)) or (not posted and any(pattern.search(text) for pattern in hidden)):
        if not saved_private_terms():
            return "", PRIVATE_TERMS_UNAVAILABLE
        notice = notice or GITHUB_COMMAND_NOT_READ
    return "", notice
