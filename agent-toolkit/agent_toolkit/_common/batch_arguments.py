"""Windowsで`atk`が受け取った引数が、起動した側かcmd.exeに変えられていないかを、元の命令から判定する。

`atk.exe`は、自分の命令と、起動元がcmd.exeの時はその命令を、環境変数で渡す。
`atk.cmd`は、cmd.exeが引数を読み替えてから動くため、元の命令（`%CMDCMDLINE%`）だけを渡す。
人かスクリプトがcmd.exeの文法で書いた命令は、cmd.exeの解釈に従う。 pyfltr: allow-comment(外部制約)
"""

import ntpath
import re
from collections.abc import MutableMapping

from agent_toolkit._common import next_action, rejection

# Windowsが`.cmd`の起動を置き換えた命令は、引用符のない絶対パスと`/c`だけを持つ（5.1と7.7で観測）。
# pyfltr: allow-comment(外部制約)
_IMPLICIT = re.compile(r"[A-Za-z]:\\(?:[^\s\"\\]+\\)*cmd\.exe /c (?P<command>.*)", re.IGNORECASE | re.DOTALL)
# `/r`は`/c`と同じ意味で、`/k`は命令の後も同じ窓で人の入力を受ける。 pyfltr: allow-comment(外部制約)
_TYPED = re.compile(r"\s*(?:\"[^\"]*\"|[^\s\"/]+)[^\"]*?/(?P<mode>[ckr])\s*(?P<command>.*)", re.IGNORECASE | re.DOTALL)
_ENTRY = re.compile(r"\s*(?:\"(?P<quoted>[^\"]*)\"|(?P<bare>[^\s\"]+))")
_BATCH_LINE_ENV = "AGENT_TOOLKIT_BATCH_COMMAND_LINE"
_OWN_LINE_ENV = "AGENT_TOOLKIT_COMMAND_LINE"
_NAMES = frozenset({"atk", "atk.cmd", "atk.exe"})
_WRITTEN_OPERATOR = re.compile(
    r"(?P<separator>&&?|\|\|?)(?=\s|$)|(?:>>?|<)(?:&[0-9](?=\s|$)|\s+(?=\S)|nul(?=\s|$))", re.IGNORECASE
)

STOP_CMD = 22222
"""`atk.cmd`が受け取ると、値の中の`&`の後ろを実行させずに、cmd.exeごと終了2で終える。 pyfltr: allow-comment(外部制約)"""


class WrappedCommandError(next_action.ActionableError):
    pass


def refuse_changed(arguments: list[str], environment: MutableMapping[str, str]) -> int | None:
    own_line, command_line = (environment.pop(name, None) for name in (_OWN_LINE_ENV, _BATCH_LINE_ENV))
    try:
        if own_line is not None:
            check_own_line(own_line)
        if command_line is not None:
            check_cmd_line(arguments, command_line, batch=own_line is None)
    except next_action.ActionableError as exc:
        next_action.report(f"失敗: {exc.reason}", next_action=exc.next_action)
        return STOP_CMD if own_line is None and isinstance(exc, WrappedCommandError) else 2
    return None


def check_own_line(own_line: str) -> None:
    """`atk.exe`が受け取った命令を調べる。cmd.exeを通らないので、`"`のほかの記号は値の一部である。
    pyfltr: allow-comment(外部制約)
    """
    if entry := _ENTRY.match(own_line):
        _scan(own_line[entry.end() :], batch=False)


def check_cmd_line(arguments: list[str], command_line: str, *, batch: bool) -> None:
    """`batch`は、`atk.cmd`から起動されたかを表す。 pyfltr: allow-comment(判断の理由)"""
    if batch and (implicit := _IMPLICIT.fullmatch(command_line)):
        command = implicit["command"]
        rest = _after_entry(_unwrap(command) if command.startswith('""') else command)
        if rest is not None:
            _check_implicit(rest, arguments)
            return
    typed = _TYPED.fullmatch(command_line)
    if typed and _is_cut(typed["command"], arguments, stays_open=typed["mode"] in "kK"):
        raise _refusal("cmd.exeの命令に改行があり、改行から後ろが消えた")


def _check_implicit(rest: str, arguments: list[str]) -> None:
    end = _scan(rest, batch=True)
    if re.search(r"[\r\n]", rest):
        raise _wrapped_refusal("値に改行があり、cmd.exeが改行から後ろを消した")
    expected, received = (_compact(text, removed=r'[\s"\\]') for text in (rest[:end], " ".join(arguments)))
    if received != expected if end is None else not received.startswith(expected):
        raise _wrapped_refusal("値の中の`%`か`^`を、cmd.exeが別の値に変えた")


def _unwrap(command: str) -> str:
    return command[1:].rstrip().removesuffix('"')


def _after_entry(command: str) -> str | None:
    entry = _ENTRY.match(command)
    if entry is None:
        return None
    name = entry["bare"] if entry["quoted"] is None else entry["quoted"]
    return command[entry.end() :] if ntpath.basename(name).lower() in _NAMES else None


def _is_cut(command: str, arguments: list[str], *, stays_open: bool) -> bool:
    """cmd.exeが改行で打ち切った命令から、この`atk`が起動されたかを返す。

    別のバッチファイルが起動した`atk`と、`/k`の窓で後から打った`atk`は欠けないので、受け取った引数が
    打ち切られた行にあるかで見分ける。 pyfltr: allow-comment(判断の理由)
    """
    if command.startswith('"') and _after_entry(command) is None:
        command = _unwrap(command)
    line, *lost = re.split(r"[\r\n]", command, maxsplit=1)
    if not lost or (not lost[0].strip() and line.count('"') % 2 == 0):
        return False
    if _after_entry(command) is not None and not stays_open:
        return True
    received = _compact(" ".join(arguments))
    _, *expanded = re.split(r"%[^%]+%", line)
    return received in _compact(line) or (bool(expanded) and received.endswith(_compact(expanded[-1])))


def _compact(text: str, removed: str = r'[\s"^\\]') -> str:
    return re.sub(removed, "", text)


def _scan(text: str, *, batch: bool) -> int | None:
    r"""値の区切りが決まらない`"`があれば断る。
    `batch`では、値の一部かcmd.exeの記号か分からない記号も断り、cmd.exeの記号として書いた最初の語の位置を返す。
    cmd.exeは`\"`も引用符として数えるため、記号は引用の内外を両方の規則で調べる。 pyfltr: allow-comment(外部制約)
    """
    quoted = cmd_quoted = False
    word = resume = 0
    written = None
    for token in re.finditer(r'\\*"|[ \t]|[&|<>]', text):
        start, end = token.span()
        if start < resume:
            continue
        if token[0].endswith('"'):
            cmd_quoted = not cmd_quoted
            if len(token[0]) % 2 == 0:
                continue
            if quoted and text[end : end + 1] not in {"", " ", "\t"}:
                raise _wrapped_refusal('値の中の`"`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
            quoted = not quoted
        elif token[0] in " \t":
            word = word if quoted else end
        elif batch and not cmd_quoted:
            operator = None if quoted else _WRITTEN_OPERATOR.match(text, start)
            before = text[word:start]
            if operator is None or not (not before if operator["separator"] else re.fullmatch("[0-9]?", before)):
                raise _split_command()
            written = word if written is None else written
            if operator["separator"]:
                return written
            word = resume = operator.end()
    if quoted:
        raise _wrapped_refusal('値の中の`"`か末尾の`\\`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
    return written


_NEXT_ACTION = (
    "値をUTF-8のファイルへ書き、`--note-file`・`--arguments-file`などのファイルで渡すオプションで再実行する。"
    "PowerShellがスクリプトを実行できる環境では、配布物の`scripts/atk.ps1`に同じ引数を渡してもよい"
)


def _refusal(reason: str) -> next_action.ActionableError:
    return next_action.ActionableError(_explain(reason), next_action=_NEXT_ACTION)


def _wrapped_refusal(reason: str) -> WrappedCommandError:
    return WrappedCommandError(_explain(reason), next_action=_NEXT_ACTION)


def _split_command() -> WrappedCommandError:
    return WrappedCommandError(
        _explain("引数にある`&`・`|`・`<`・`>`が、値の一部かcmd.exeの記号か分からない"),
        next_action=f"{_NEXT_ACTION}。cmd.exeの記号として書いた時は、`> ファイル`・`& 命令`のように前後へ空白を置く",
    )


def _explain(reason: str) -> str:
    return rejection.Check.MISTAKE.explain(f"{reason}ため、`atk`を実行しなかった")
