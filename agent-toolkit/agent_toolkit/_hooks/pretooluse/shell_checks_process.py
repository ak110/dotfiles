from __future__ import annotations

import itertools
import pathlib
import re
import shlex
import warnings
lazy from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common.bash_invocations import (
    BashInvocation,
    captured_in,
    extract_bash_effects,
    is_upstream,
)
lazy from agent_toolkit._common.bash_tokens import BASH_REDIRECTION, STATIC_UNKNOWN, BashToken, bash_tokens
lazy from agent_toolkit._common.session_state import update_state
lazy from agent_toolkit._hooks.notice_text import (
    ERREXIT_IGNORED,
    NEWEST_OUTPUT_IS_OWN,
    PROCESS_OWNER_NOT_CONFIRMED,
    PROCESS_SEARCH_MATCHES_SELF,
)
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice

_KILL_NAMES = frozenset({"pkill", "killall"})
_USAGE_ARGUMENTS = frozenset({("--help",), ("-h",), ("--version",), ("-V",)})
_PARENT_PID_RE = re.compile(rf"[1-9]\d+|{STATIC_UNKNOWN}")
_SSH_VALUE_OPTIONS = frozenset(f"-{letter}" for letter in "BbcDEeFIiJLlmOoPpQRSWw")
_XARGS_VALUE_OPTIONS = frozenset(f"-{letter}" for letter in "adEILnPs")


def _name(item: BashInvocation) -> str:
    return pathlib.PurePosixPath(item.variable_tokens[0]).name if item.variable_tokens else ""


def _kills_only_known_children(item: BashInvocation) -> bool:
    """`pkill -P <PID>`と使い方の表示は、パターンに一致した他者のプロセスへ届かない。
    pyfltr: allow-comment(判断の理由)
    """
    tokens = item.variable_tokens
    if _name(item) != "pkill":
        return False
    return tuple(tokens[1:]) in _USAGE_ARGUMENTS or any(
        option in {"-P", "--parent"} and not scopes and _PARENT_PID_RE.fullmatch(value)
        for (option, _), (value, scopes) in itertools.pairwise(zip(tokens[1:], item.token_substitutions[1:], strict=True))
    )


def _launched_names(item: BashInvocation) -> list[str]:
    name, arguments = _name(item), item.variable_tokens[1:]
    launched = [name]
    if name == "find":
        launched.extend(
            word for option, word in itertools.pairwise(arguments) if option in {"-exec", "-execdir", "-ok", "-okdir"}
        )
    return [pathlib.PurePosixPath(word).name for word in launched]


def _after_options(arguments: Sequence[str], valued: frozenset[str]) -> Sequence[str]:
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        index += 2 if arguments[index] in valued else 1
    return arguments[index:]


def _passed_script(item: BashInvocation) -> str | None:
    name, arguments = _name(item), item.variable_tokens[1:]
    if name == "eval":
        return " ".join(arguments)
    if name == "xargs":
        return shlex.join(_after_options(arguments, _XARGS_VALUE_OPTIONS))
    if name != "ssh":
        return None
    script = " ".join(_after_options(arguments, _SSH_VALUE_OPTIONS)[1:]).removeprefix("-- ")
    if item.stdin_text is None:
        return script
    return f"{script} <<'ATK_STDIN'\n{item.stdin_text}\nATK_STDIN" if script else item.stdin_text


def _kills_by_pattern(command: str) -> bool:
    if not any(name in command for name in _KILL_NAMES):
        return False
    for item in extract_bash_effects(command):
        if not _KILL_NAMES.isdisjoint(_launched_names(item)) and not _kills_only_known_children(item):
            return True
        if (script := _passed_script(item)) and _kills_by_pattern(script):
            return True
    return False


def _check_bash_process_kill_by_pattern(command: str) -> str | None:
    """コマンドの名前だけを見る。見逃しが実際に害を出すまで、文字列の中で実行される語を推定しない。
    推定する形は限りなくあり、足すたびに別の書き方の誤遮断か見逃しが残った。 pyfltr: allow-comment(判断の理由)
    """
    return _block_notice(PROCESS_OWNER_NOT_CONFIRMED, check=Check.OWNER) if _kills_by_pattern(command) else None


_ERREXIT_STATE = "errexit_guided_actors"
_CLOSING_WORDS = frozenset({"do", "done", "then", "elif", "else", "fi", "esac"})


def _continues_after_errexit(command: str) -> bool:
    active = following = condition = False
    start = 0
    tokens = bash_tokens(command)
    for index, token in enumerate((*tokens, BashToken(";", operator=True))):
        if not token.operator or BASH_REDIRECTION.fullmatch(token.value):
            continue
        words = [word.value for word in tokens[start:index]]
        start = index + 1
        while words and words[0] in _CLOSING_WORDS:
            word = words.pop(0)
            if word == "then":
                condition = False
            elif word in {"else", "elif"}:
                condition, following = word == "elif", False
        condition = condition or words[:1] == ["if"]
        if words[:1] == ["set"]:
            if (enabled := _set_errexit(words[1:])) is not None:
                active, following = enabled, False
        elif words and active:
            if following:
                return True
        else:
            continue
        # `&&`などで続く操作は、前の失敗で止まるか、失敗した時のために書かれている。`if`の条件の失敗は、分岐に使われる。
        # pyfltr: allow-comment(判断の理由)
        following = active and not condition and words[0] != "set" and token.value in {";", "\n"}
    return False


def _set_errexit(arguments: list[str]) -> bool | None:
    enabled = None
    remaining = iter(arguments)
    for option in remaining:
        if not re.fullmatch(r"[-+][A-Za-z]+", option):
            break
        if "e" in option or "o" in option and next(remaining, "") == "errexit":
            enabled = option.startswith("-")
    return enabled


def _check_bash_ignored_errexit(command: str, session_id: str, actor: str) -> str | None:
    """Claude Codeは渡されたコマンドを`&&`の並びの中で動かし、bashはそこで`set -e`を無視する（2.1.358で確認）。
    `PreToolUse`の警告は実行の後に届くため、会話で1回だけ止めて、実行の前に知らせる。 pyfltr: allow-comment(外部制約)
    """
    if "set" not in command:
        return None
    try:
        if not _continues_after_errexit(command):
            return None
    except ValueError:
        return None

    if not _first_time(session_id, _ERREXIT_STATE, actor):
        return None
    return _block_notice(ERREXIT_IGNORED, check=Check.MISTAKE)


def _first_time(session_id: str, key: str, actor: str) -> bool:
    def claim(state: dict) -> dict | None:
        actors = state.get(key, [])
        return None if actor in actors else {**state, key: [*actors, actor]}

    return update_state(session_id, claim)


_PGREP_VALUE_OPTIONS = frozenset(
    {
        "-d",
        "-g",
        "-G",
        "-P",
        "-s",
        "-t",
        "-u",
        "-U",
        "-F",
        "-O",
        "--delimiter",
        "--pgroup",
        "--group",
        "--parent",
        "--session",
        "--terminal",
        "--euid",
        "--uid",
        "--pidfile",
        "--older",
        "--ns",
        "--nslist",
        "--signal",
        "-r",
        "--runstates",
        "--cgroup",
        "--env",
    }
)


def _pgrep_full_pattern(tokens: Sequence[str]) -> str | None:
    full = False
    pattern: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            pattern = tokens[index + 1] if index + 1 < len(tokens) else None
            break
        if token in {"-x", "--exact", "-v", "--inverse"}:
            return None
        if token in {"-f", "--full"}:
            full = True
        elif token in _PGREP_VALUE_OPTIONS:
            index += 1
        elif token.startswith("--") and "=" in token:
            pass
        elif token.startswith("-") and len(token) > 1:
            letters = token[1:]
            if any(f"-{letter}" in _PGREP_VALUE_OPTIONS for letter in letters) or "x" in letters or "v" in letters:
                return None
            full = full or "f" in letters
        elif pattern is None:
            pattern = token
        index += 1
    return pattern if full else None


def _check_bash_self_matching_pgrep(command: str) -> str | None:
    """Bashツールのコマンドはラッパーのシェルが引数として受け取るため、`pgrep -f`はそのシェルのコマンド行にも一致する。
    パターンがコマンド本文に一致する場合は、自身を囲むシェルを必ず検出する。
    この結果で待機するループ（`until ! pgrep -f X`、`kill -0 $(pgrep -f X)`）は終わらない（2026年11月12日、待機ループ
    が自身に一致して最長38分残った事例を複数観測した）。
    一覧を見るだけなら自分の行が混じっても害がないため、ループの条件と`kill`の引数にある時だけ警告する。
    pyfltr: allow-comment(判断の理由)
    """
    if "pgrep" not in command:
        return None
    if any(_matches_itself(item, command) for item in _loop_conditions_and_kill_arguments(extract_bash_effects(command))):
        return _llm_notice(PROCESS_SEARCH_MATCHES_SELF, tag="warn")
    return None


_BACKGROUND_OUTPUTS_RE = re.compile(r"(?:^|/)tasks/[^/]*\.output$")
_ONE_LINE = frozenset({("-1",), ("-n1",), ("-n", "1"), ("--lines=1",)})


_NEWEST_OUTPUT_STATE = "newest_output_guided_actors"


def _check_bash_waits_on_newest_output(command: str, session_id: str, actor: str) -> str | None:
    """Claude Codeは、実行中のコマンド自身の出力も同じ`tasks`に作る。
    `PreToolUse`の警告は待機が終わった後に届くため、会話で1回だけ止めて、実行の前に知らせる。 pyfltr: allow-comment(外部制約)
    """
    if ".output" not in command or "sleep" not in command:
        return None
    items = extract_bash_effects(command)
    newest: set[str] = set()
    watched: set[object] = set()
    for item in items:
        for binding in item.bindings:
            (newest.add if _selects_newest_output(captured_in(binding.scopes, items)) else newest.discard)(binding.name)
        scopes = [scope for found in item.token_substitutions for scope in found]
        if not newest.isdisjoint(item.references) or _selects_newest_output(captured_in(scopes, items)):
            watched.update(item.loops)
    if not any(_name(item) == "sleep" and not watched.isdisjoint(item.loops) for item in items):
        return None
    if not _first_time(session_id, _NEWEST_OUTPUT_STATE, actor):
        return None
    return _block_notice(NEWEST_OUTPUT_IS_OWN, check=Check.MISTAKE)


def _selects_newest_output(items: Sequence[BashInvocation]) -> bool:
    if [_name(item) for item in items] not in (["ls", "head"], ["ls", "tail"]):
        return False
    listing, chosen = items
    letters = "".join(token[1:] for token in listing.variable_tokens[1:] if re.fullmatch(r"-[A-Za-z1]+", token))
    return (
        "t" in letters
        and ("r" in letters) == (_name(chosen) == "tail")
        and tuple(chosen.variable_tokens[1:]) in _ONE_LINE
        and any(
            "*" in literal and _BACKGROUND_OUTPUTS_RE.search(token) is not None
            for literal, token in zip(listing.literals, listing.variable_tokens, strict=True)
        )
    )


def _loop_conditions_and_kill_arguments(items: Sequence[BashInvocation]) -> list[BashInvocation]:
    found: list[BashInvocation] = []
    variables: dict[str, list[BashInvocation]] = {}
    for item in items:
        variables.update((binding.name, captured_in(binding.scopes, items)) for binding in item.bindings)
        names = {pathlib.PurePosixPath(token).name for token in item.variable_tokens}
        if _name(item) == "read":
            variables[item.variable_tokens[-1]] = [source for source in items if is_upstream(source, item)]
        if item.loop_condition:
            found.append(item)
        if _name(item) == "kill" or "kill" in names and not names.isdisjoint({"sudo", "doas", "xargs"}):
            found.extend(captured_in((scope for scopes in item.token_substitutions for scope in scopes), items))
            found.extend(source for source in items if is_upstream(source, item))
            for name in item.references:
                found.extend(variables.get(name, ()))
    return found


def _matches_itself(item: BashInvocation, command: str) -> bool:
    if not item.execution_known or not item.arguments_known or _name(item) != "pgrep":
        return False
    pattern = _pgrep_full_pattern(item.segment.tokens)
    # pgrepのEREにあるPOSIXの文字クラス（`[[:alpha:]]`）はPythonの正規表現と解釈が異なる。
    # 単一引用符はラッパーの引用で別の文字列へ置き換わり、本文に一致しても実際のコマンド行に一致しない。
    # pyfltr: allow-comment(外部制約)
    if pattern is None or "[:" in pattern or "'" in pattern:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return re.search(pattern, command) is not None
    except re.error:
        return False
