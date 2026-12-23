"""`atk.cmd`を起動した時の引数を、cmd.exeが読み替える前の命令から取り出す。  pyfltr: allow-comment

PowerShellなどが`.cmd`を引数の配列で起動すると、Windowsは`cmd.exe /c "..."`の1つの命令にして渡す。
cmd.exeは最初の改行で命令を打ち切り、`%名前%`を値に置き換えるため、`%*`には欠けた引数しか残らない。
元の命令は`%CMDCMDLINE%`に残り、`atk.cmd`が環境変数で渡す。
人かスクリプトがcmd.exeの文法で書いた命令は、cmd.exeの解釈に従う。
"""

import ntpath
import re

from agent_toolkit._common import next_action, rejection

# Windowsが`.cmd`の起動を置き換えた命令は、引用符のない絶対パスと`/c`だけを持つ（5.1と7.7で観測）。  pyfltr: allow-comment
_IMPLICIT = re.compile(r"[A-Za-z]:\\(?:[^\s\"\\]+\\)*cmd\.exe /c (?P<command>.*)", re.IGNORECASE | re.DOTALL)
# `/r`は`/c`と同じ意味で、`/k`は命令の後も同じ窓で人の入力を受ける。  pyfltr: allow-comment
_TYPED = re.compile(r"\s*(?:\"[^\"]*\"|[^\s\"/]+)[^\"]*?/(?P<mode>[ckr])\s*(?P<command>.*)", re.IGNORECASE | re.DOTALL)
_ENTRY = re.compile(r"\s*(?:\"(?P<quoted>[^\"]*)\"|(?P<bare>[^\s\"]+))")
_NAMES = frozenset({"atk", "atk.cmd"})
_OPERATORS = frozenset("&|<>")
# 値の一部ではなく、cmd.exeの記号として書かれたと分かる形。  pyfltr: allow-comment
_WRITTEN_OPERATOR = re.compile(
    r"(?P<separator>&&?|\|\|?)(?=\s|$)|(?:>>?|<)(?:&[0-9](?=\s|$)|\s+(?=\S)|nul(?=\s|$))", re.IGNORECASE
)

STOP_CMD = 22222
"""`atk.cmd`が受け取ると、値の中の`&`の後ろを実行させずに、cmd.exeごと終了2で終える。  pyfltr: allow-comment"""


class WrappedCommandError(next_action.ActionableError):
    """Windowsが置き換えた命令で、値の区切りを決められない。値の後ろが命令として動きうる。  pyfltr: allow-comment"""


def recover(arguments: list[str], command_line: str) -> list[str]:
    """起動した側が渡した引数を返す。cmd.exeの文法で書かれた命令では、`%*`から得た`arguments`を返す。  pyfltr: allow-comment

    値が欠けたか、元の区切りを決められない時は、`ActionableError`で断る。
    """
    if implicit := _IMPLICIT.fullmatch(command_line):
        command = implicit["command"]
        rest = _after_entry(_unwrap(command) if command.startswith('""') else command)
        if rest is not None:
            restored = _split(rest)
            return arguments if restored is None else restored
    typed = _TYPED.fullmatch(command_line)
    if typed and _is_cut(typed["command"], arguments, stays_open=typed["mode"] in "kK"):
        raise _refusal("cmd.exeの命令に改行があり、改行から後ろが消えた")
    return arguments


def _unwrap(command: str) -> str:
    """`/c`と同じく、命令の全体を囲む引用符を1組だけ外す。  pyfltr: allow-comment"""
    return command[1:].rstrip().removesuffix('"')


def _after_entry(command: str) -> str | None:
    """命令が`atk.cmd`を起動するなら、その後ろの引数の並びを返す。  pyfltr: allow-comment"""
    entry = _ENTRY.match(command)
    if entry is None:
        return None
    name = entry["bare"] if entry["quoted"] is None else entry["quoted"]
    return command[entry.end() :] if ntpath.basename(name).lower() in _NAMES else None


def _is_cut(command: str, arguments: list[str], *, stays_open: bool) -> bool:
    """cmd.exeが改行で打ち切った命令から、この`atk`が起動されたかを返す。  pyfltr: allow-comment

    別のバッチファイルが起動した`atk`と、`/k`の窓で後から打った`atk`は欠けないので、受け取った引数が
    打ち切られた行にあるかで見分ける。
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


def _compact(text: str) -> str:
    return re.sub(r'[\s"^\\]', "", text)


def _split(text: str) -> list[str] | None:
    """Windowsの引数の規則で分ける。cmd.exeの記号として書かれた命令なら`None`を返す。  pyfltr: allow-comment

    cmd.exeは`\\"`も引用符として数えるため、引用の内外を両方の規則で調べ、どちらかで説明できない記号があれば断る。
    """
    words: list[str] = []
    word: list[str] | None = None
    quoted = cmd_quoted = written = False
    index = 0
    while index < len(text):
        char = text[index]
        if char in _OPERATORS and not cmd_quoted:
            operator = None if quoted else _WRITTEN_OPERATOR.match(text, index)
            descriptor = word is None or (len(word) == 1 and word[0] in "0123456789")
            if operator is None or not (word is None if operator["separator"] else descriptor) or re.search(r"[\r\n]", text):
                raise _split_command()
            if operator["separator"]:
                return None
            written, word, index = True, None, operator.end()
            continue
        if char in " \t" and not quoted:
            if word is not None:
                words.append("".join(word))
                word = None
            index += 1
            continue
        word = [] if word is None else word
        if char == "\\":
            end = index
            while text[end : end + 1] == "\\":
                end += 1
            count = end - index
            escaped = text[end : end + 1] == '"'
            word.append("\\" * (count // 2 if escaped else count))
            index = end
            if escaped and count % 2:
                word.append('"')
                cmd_quoted = not cmd_quoted
                index += 1
            continue
        if char == '"':
            if quoted and text[index + 1 : index + 2] not in {"", " ", "\t"}:
                raise _wrapped_refusal('値の中の`"`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
            quoted = not quoted
            cmd_quoted = not cmd_quoted
        else:
            word.append(char)
        index += 1
    if quoted:
        raise _wrapped_refusal('値の中の`"`か末尾の`\\`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
    if word is not None:
        words.append("".join(word))
    return None if written else words


_NEXT_ACTION = (
    "値をUTF-8のファイルへ書き、`--note-file`・`--arguments-file`などのファイルで渡すオプションで再実行する。"
    "PowerShellがスクリプトを実行できる環境では、`atk.cmd`と同じ場所の`atk.ps1`に同じ引数を渡してもよい"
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
