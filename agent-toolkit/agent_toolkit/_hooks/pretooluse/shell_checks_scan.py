from __future__ import annotations

import pathlib
import re
lazy import ast
lazy import itertools
lazy import warnings
lazy from collections.abc import Iterable, Iterator, Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import storage_locations
lazy from agent_toolkit._common.bash_invocations import BashInvocation, SubstitutionScope, extract_bash_effects, is_upstream
lazy from agent_toolkit._hooks.notice_text import HOME_SCANNED, RECORDS_SCANNED
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _first_for_actor
lazy from agent_toolkit._hooks.pretooluse.shell_checks_search import _SEARCH_VALUE_OPTIONS, _bundled_search_value_option

_WALKER_RE = re.compile(r"\b(?:find|[ef]?grep|rg|glob|rglob|iglob|walk)\b", re.ASCII)
_PYTHON_RE = re.compile(r"python[\d.]*(?:\.exe)?")
_GREPS = frozenset({"grep", "egrep", "fgrep"})
_HOME_VARIABLE_RE = re.compile(r"\$(?:HOME(?!\w)|\{HOME\})", re.ASCII)
_HOME_ASSIGNED_RE = re.compile(r"(?<!\w)HOME=", re.ASCII)
_WHOLE_NAME_RE = re.compile(r"\*+(?:\.jsonl)?|rollout-\*\.jsonl")
_RECORD_ROOTS = frozenset(
    {
        (".claude",),
        (".claude", "projects"),
        (".codex",),
        (".codex", "sessions"),
        (".gemini",),
        (".gemini", "antigravity-cli"),
        (".gemini", "antigravity-cli", "brain"),
    }
)
_FIND_NAME_TESTS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-regex", "-iregex"})
_FIND_RUNS_COMMAND = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_PRINTED_NAME_RE = re.compile(r"%[-+ #\d.]*[pPfhH]")
_TEXT_FILTERS = frozenset(
    {"sort", "uniq", "cut", "tr", "sed", "cat", "column", "numfmt", "awk", "gawk", "mawk", "grep", "egrep", "fgrep", "rg"}
)
_NARROWING = frozenset({"wc", "head", "tail"})
_NAME_READERS = frozenset({"xargs", "parallel", "read", "mapfile", "readarray"})
_AWK_READS_RE = re.compile(r"getline|system\s*\(", re.ASCII)
_PYTHON_READS_RE = re.compile(r"(?<![A-Za-z0-9_])open\(|\.read_(?:text|bytes)\(")
_FIND_TIME_TEST_RE = re.compile(r"-(?:[amcB](?:time|min)|newer\w*|used)")
_GLOB_OPTIONS = frozenset({"-g", "--glob", "--iglob", "--include"})
_HOME = "~"
_DISK = "/"
_DISK_WALKED_RE = re.compile(r"(?<![^\s=\"'(])/[/.*]*(?![\w-])", re.ASCII)
_PATH_WRAPPERS = frozenset(
    {"Path", "PurePath", "PosixPath", "str", "fspath", "expanduser", "expandvars", "abspath", "realpath", "resolve", "absolute"}
)
_MAX_VALUES = 64
_SHORT_FIND_DEPTH = 5
"""ホームの`find`は、深さ5までは1秒以内に終わり（circe）、7では2分で終わらなかった（euryale、2026年12月）。
ディスク全体でも、深さ5までは2.6秒で終わった（euryale、2027年1月）。
pyfltr: allow-comment(判断の理由)
"""

type _Parts = tuple[str, ...]


def _place(path: str, base: _Parts | None) -> _Parts | None:
    """ホームからの場所を返し、ホームの外の絶対パスは`_DISK`から始める。`base`は`cd`で移った場所で、決められなければ`None`。
    pyfltr: allow-comment(判断の理由)
    """
    text = path.replace("\\", "/")
    home = storage_locations.process_home().as_posix()
    drive, separator, rest = home.partition(":/")
    prefixes = (_HOME, "$HOME", "${HOME}", home, *((f"/{drive.lower()}/{rest}",) if separator else ()))
    for prefix in prefixes:
        if text == prefix or text.startswith(f"{prefix}/"):
            parts = tuple(part for part in text[len(prefix) :].split("/") if part not in {"", "."})
            return None if ".." in parts else parts
    if text.startswith("/"):
        base = (_DISK,)
    elif base is None or text[:1] in {"~", "$"} or re.match(r"[A-Za-z]:", text):
        return None
    parts = tuple(part for part in text.split("/") if part not in {"", "."})
    return None if ".." in parts else (*base, *parts)


def _split_whole(parts: _Parts) -> tuple[_Parts, _Parts]:
    end = len(parts)
    while end and _WHOLE_NAME_RE.fullmatch(parts[end - 1]):
        end -= 1
    return parts[:end], parts[end:]


def _reads_every_file(wildcards: Sequence[str]) -> bool:
    return bool(wildcards) and ("**" in wildcards or "." in wildcards[-1])


def _is_whole_name(pattern: str) -> bool:
    return all(_WHOLE_NAME_RE.fullmatch(part) for part in pattern.split("/") if part)


def _command_name(item: BashInvocation) -> str:
    return pathlib.PurePosixPath(item.displayed_tokens[0]).name


def _only_filters_text(item: BashInvocation) -> bool:
    """知らないコマンドは、受け取った名前のファイルを読むとみなす。 pyfltr: allow-comment(判断の理由)"""
    if item.from_xargs:
        return False
    if (source := _python_source(item)) is not None:
        return _PYTHON_READS_RE.search(source) is None
    name = _command_name(item)
    if name.endswith("awk") and _AWK_READS_RE.search(" ".join(item.displayed_tokens)):
        return False
    return name in _TEXT_FILTERS or name in _NARROWING


def _find_feeds_reader(item: BashInvocation, invocations: Sequence[BashInvocation]) -> bool:
    """名前や大きさだけを集める`find`は、全部の記録でも1秒以内に終わる（euryaleの約1万6千件で0.27秒、2026年12月）ため、
    見つけた名前が、件数や先頭・末尾に絞られる前に、中身を読むコマンドへ届くかを見る。 pyfltr: allow-comment(判断の理由)
    """
    arguments = item.displayed_tokens
    if not _FIND_RUNS_COMMAND.isdisjoint(arguments):
        return True
    formats = [value for option, value in itertools.pairwise(arguments) if option == "-printf"]
    if formats and {"-print", "-print0", "-ls"}.isdisjoint(arguments) and not any(map(_PRINTED_NAME_RE.search, formats)):
        return False
    others = [other for other in invocations if other.variable_tokens and other is not item]
    # `grep w $(find …) | head`の`head`は、`find`の名前でなく`grep`の結果を受け取る。 pyfltr: allow-comment(判断の理由)
    substitution = [scope for scope in item.cwd_scope if isinstance(scope, SubstitutionScope)][-1:]
    last = item
    for last in (other for other in others if is_upstream(item, other) and set(substitution) <= set(other.cwd_scope)):
        if not _only_filters_text(last):
            return True
        if _command_name(last) in _NARROWING and not any(word.startswith("+") for word in last.displayed_tokens[1:]):
            return False
    saved = last.outputs[0]
    if not isinstance(saved, str) or saved == "/dev/null":
        return last.captured
    return any(
        other.from_xargs
        or _command_name(other) in _NAME_READERS
        or saved in {*other.displayed_tokens, other.stdin_path}
        and (other.captured or not _only_filters_text(other))
        for other in others
    )


def _scanned_by_shell(item: BashInvocation, base: _Parts | None, invocations: Sequence[BashInvocation]) -> Iterator[bool]:
    """見つけた対象ごとに、ホームかディスクの全体なら真、会話の記録の全体なら偽を返す。 pyfltr: allow-comment(判断の理由)"""
    name, *arguments = item.displayed_tokens
    name = pathlib.PurePosixPath(name).name
    if name == "find":
        paths, limit, narrowed = _find_targets(arguments)
        narrowed = narrowed or not _find_feeds_reader(item, invocations)
        recursive = limit is None or limit > 2
        whole = limit is None or limit > _SHORT_FIND_DEPTH
        tops: tuple[_Parts, ...] = ((), (_DISK,))
    elif name == "rg" or name in _GREPS:
        paths, limit, narrowed, recursive = _search_targets(arguments, command="rg" if name == "rg" else "grep")
        recursive = whole = recursive and (limit is None or limit > 1)
        tops = ((),)
        if paths is None:
            paths = [] if any(stage for _, stage in item.pipelines) else ["."]
    else:
        return
    for path in paths:
        if (parts := _place(path, base)) is None:
            continue
        root, wildcards = _split_whole(parts)
        if root in tops:
            if whole and set(wildcards) <= {"*", "**"}:
                yield True
        elif root in _RECORD_ROOTS and not narrowed and (recursive or name in _GREPS and _reads_every_file(wildcards)):
            yield False


def _depth(value: str) -> int | None:
    return int(value) if value.isdecimal() else None


def _find_targets(arguments: Sequence[str]) -> tuple[list[str], int | None, bool]:
    start = next((index for index, word in enumerate(arguments) if word not in {"-H", "-L", "-P"}), len(arguments))
    end = next((index for index in range(start, len(arguments)) if arguments[index][:1] in {"-", "(", "!"}), len(arguments))
    limit = None
    narrowed = False
    for option, value in itertools.pairwise((*arguments[end:], "")):
        if option == "-maxdepth":
            limit = _depth(value)
        elif option in _FIND_NAME_TESTS:
            narrowed = narrowed or not _is_whole_name(value)
        elif _FIND_TIME_TEST_RE.fullmatch(option):
            narrowed = True
    return list(arguments[start:end]) or ["."], limit, narrowed


def _search_targets(arguments: Sequence[str], *, command: str) -> tuple[list[str] | None, int | None, bool, bool]:
    """対象を省いた検索は、対象に`None`を返す。 pyfltr: allow-comment(判断の理由)"""
    recursive = command == "rg"
    pattern_given = narrowed = False
    limit = None
    words: list[str] = []
    remaining = iter(arguments)
    for token in remaining:
        if token == "--":
            words.extend(remaining)
            break
        if not token.startswith("-") or token == "-":
            words.append(token)
            continue
        short = _bundled_search_value_option(token, command=command)
        option, separator, value = token.partition("=")
        if not token.startswith("--"):
            letters = token[1:] if short is None else token[1:].partition(short[0][1])[0]
            recursive = recursive or not {"r", "R"}.isdisjoint(letters)
        if short is not None:
            option, value = short
            value = value or next(remaining, "")
        elif (
            not separator
            and (option in _SEARCH_VALUE_OPTIONS or option in {"--regexp", "--file", "--color"} and command == "rg")
            or not separator
            and option in {"--regexp", "--file"}
        ):
            value = next(remaining, "")
        pattern_given = pattern_given or option in {"-e", "-f", "--regexp", "--file", "--files"}
        recursive = recursive or option in {"--recursive", "--dereference-recursive"}
        recursive = recursive or option in {"-d", "--directories"} and command == "grep" and value == "recurse"
        if option in {"--max-depth", "--maxdepth"} or option == "-d" and command == "rg":
            limit = _depth(value)
        if option in _GLOB_OPTIONS and value and not value.startswith("!"):
            narrowed = narrowed or not _is_whole_name(value)
    pattern_given = pattern_given or bool(words and words.pop(0))
    return words or (None if pattern_given else []), limit, narrowed, recursive


def _python_source(item: BashInvocation) -> str | None:
    tokens = item.variable_tokens
    if not tokens or not _PYTHON_RE.fullmatch(pathlib.PurePosixPath(tokens[0].replace("\\", "/")).name):
        return None
    for index, token in enumerate(tokens[1:], 1):
        if re.fullmatch(r"-[A-Za-z]*c", token):
            return tokens[index + 1] if index + 1 < len(tokens) else None
        if token == "-":
            break
        if not token.startswith("-"):
            return None
    return item.stdin_text


def _joined(groups: Iterable[Sequence[str]], separator: str = "") -> tuple[str, ...]:
    return tuple(separator.join(group) for group in itertools.islice(itertools.product(*groups), _MAX_VALUES))


def _texts(node: ast.AST | None, names: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """式が取りうる文字列。決められない部分があれば空を返す。 pyfltr: allow-comment(判断の理由)"""
    match node:
        case ast.Constant(value=str(text)):
            return (text,)
        case ast.Name(id=name):
            return names.get(name, ())
        case ast.List(elts=items) | ast.Tuple(elts=items) | ast.Set(elts=items):
            return tuple(text for item in items for text in _texts(item, names))
        case ast.BinOp(left=left, op=ast.Add() | ast.Div() as operator, right=right):
            return _joined((_texts(left, names), _texts(right, names)), "/" if isinstance(operator, ast.Div) else "")
        case ast.JoinedStr(values=values):
            return _joined(_texts(value, names) for value in values)
        case ast.FormattedValue(value=value):
            return _texts(value, names)
        case ast.Subscript(value=ast.Attribute(attr="environ"), slice=ast.Constant(value="HOME" | "USERPROFILE")):
            return (_HOME,)
        case ast.Call(func=ast.Name(id=name), args=[first, *_]) if name in _PATH_WRAPPERS:
            return _texts(first, names)
        case ast.Call(func=ast.Name(id="Path") | ast.Attribute(attr="Path"), args=[]):
            return (".",)
        case ast.Call(func=ast.Attribute(attr="home"), args=[]):
            return (_HOME,)
        case ast.Call(func=ast.Attribute(attr="getenv" | "get"), args=[ast.Constant(value="HOME" | "USERPROFILE"), *_]):
            return (_HOME,)
        case ast.Call(func=ast.Attribute(value=receiver, attr=name), args=arguments) if name in _PATH_WRAPPERS:
            return _texts(arguments[0] if arguments else receiver, names)
        case ast.Call(func=ast.Attribute(attr="join"), args=[_, _, *_] as arguments):
            return _joined((_texts(argument, names) for argument in arguments), "/")
        case ast.Call(func=ast.Attribute(value=receiver, attr="joinpath"), args=arguments):
            return _joined((_texts(argument, names) for argument in (receiver, *arguments)), "/")
    return ()


def _known_names(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    bindings: list[tuple[int, str, ast.AST]] = []
    for node in ast.walk(tree):
        match node:
            case ast.Assign(targets=[ast.Name(id=name)], value=value, lineno=line):
                bindings.append((line, name, value))
            case ast.For(target=ast.Name(id=name), iter=value, lineno=line):
                bindings.append((line, name, value))
            case ast.comprehension(target=ast.Name(id=name), iter=value):
                bindings.append((getattr(value, "lineno", 0), name, value))
    names: dict[str, tuple[str, ...]] = {}
    for _, name, value in sorted(bindings, key=lambda found: found[0]):
        names[name] = (*names.get(name, ()), *_texts(value, names))[:_MAX_VALUES]
    return names


def _walked_patterns(call: ast.Call, names: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    match call:
        case ast.Call(func=ast.Attribute(attr="walk") | ast.Name(id="walk"), args=[top, *_]):
            return _joined((_texts(top, names), ("/**",)))
        case ast.Call(func=ast.Attribute(value=receiver, attr="rglob"), args=[pattern, *_]):
            return _joined((_texts(receiver, names), ("**",), _texts(pattern, names)), "/")
        case (
            ast.Call(func=ast.Attribute(value=ast.Name(id="glob"), attr="glob" | "iglob"), args=[pattern, *_])
            | ast.Call(func=ast.Name(id="glob" | "iglob"), args=[pattern, *_])
        ):
            found = _texts(pattern, names)
            recursive = any(
                option.arg == "recursive" and not (isinstance(option.value, ast.Constant) and not option.value.value)
                for option in call.keywords
            )
            return found if recursive else tuple(text.replace("**", "*") for text in found)
        case ast.Call(func=ast.Attribute(value=receiver, attr="glob"), args=[pattern, *_]):
            return _joined((_texts(receiver, names), _texts(pattern, names)), "/")
    return ()


def _scanned_by_python(source: str, base: _Parts | None) -> Iterator[bool]:
    if _WALKER_RE.search(source) is None:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        names = _known_names(tree)
        patterns = [
            pattern for node in ast.walk(tree) if isinstance(node, ast.Call) for pattern in _walked_patterns(node, names)
        ]
    except SyntaxError, ValueError, RecursionError:
        return
    for pattern in patterns:
        if (parts := _place(pattern, base)) is None:
            continue
        root, wildcards = _split_whole(parts)
        if parts[:1] == ("**",):
            yield True
        elif root in _RECORD_ROOTS and _reads_every_file(wildcards) and "mtime" not in source:
            yield False


def _changed_directory(tokens: Sequence[str], base: _Parts | None) -> _Parts | None:
    targets = [token for token in tokens[1:] if token not in {"--", "-L", "-P"}]
    return _place(targets[0], base) if targets else ()


def _scans_whole(command: str) -> bool | None:
    if _WALKER_RE.search(command) is None:
        return None
    home = storage_locations.process_home()
    named = any(word in command for word in (_HOME, "HOME", "home()", "USERPROFILE", home.as_posix(), str(home)))
    if not named and ("find" not in command or _DISK_WALKED_RE.search(command) is None):
        return None
    if _HOME_ASSIGNED_RE.search(command) is None:
        command = _HOME_VARIABLE_RE.sub(_HOME, command)
    found: list[bool] = []
    directories: dict[tuple[object, ...], _Parts | None] = {(): None}
    invocations = list(extract_bash_effects(command))
    for item in invocations:
        scope = item.cwd_scope
        for length in range(1, len(scope) + 1):
            directories.setdefault(scope[:length], directories[scope[: length - 1]])
        if not item.variable_tokens or not item.execution_known:
            continue
        base = directories[scope]
        if item.displayed_tokens[0] == "cd":
            directories[scope] = _changed_directory(item.displayed_tokens, base)
            continue
        source = _python_source(item)
        found.extend(_scanned_by_shell(item, base, invocations) if source is None else _scanned_by_python(source, base))
    return any(found) if found else None


def _check_bash_whole_scan(command: str, session_id: str, actor: str) -> str | None:
    """ホーム全体と会話の記録の全体の走査は2〜5分かかり、時間切れとやり直しが続いた（2026年12月30日、3時間で7件・約24分）。
    ディスク全体の`find`も、20秒以上かかった120回の中央値が86秒だった（euryale、2026年12月18日〜2027年1月1日）。
    文書の案内では防げず、警告は実行の後に届くため、会話で1回だけ実行の前に止める。 pyfltr: allow-comment(判断の理由)
    """
    if (whole := _scans_whole(command)) is None:
        return None
    if not _first_for_actor(session_id, "whole_scan_guided_actors", actor):
        return None
    return _block_notice(HOME_SCANNED if whole else RECORDS_SCANNED, check=Check.MISTAKE)
