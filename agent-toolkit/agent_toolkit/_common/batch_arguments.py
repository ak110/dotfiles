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
_COMMAND = re.compile(
    r"\s*(?:\"[^\"]*cmd(?:\.exe)?\"|\S*cmd(?:\.exe)?)(?:\s+/\w\S*)*\s+/c\s*(?P<command>.*)", re.IGNORECASE | re.DOTALL
)
_ENTRY = re.compile(r"\s*(?:\"(?P<quoted>[^\"]*)\"|(?P<bare>[^\s\"]+))")
_NAMES = frozenset({"atk", "atk.cmd"})
_OPERATORS = frozenset("&|<>")


def recover(arguments: list[str], command_line: str) -> list[str]:
    """起動した側が渡した引数を返す。cmd.exeの文法で書かれた命令では、`%*`から得た`arguments`を返す。  pyfltr: allow-comment

    値が欠けたか、元の区切りを決められない時は、`ActionableError`で断る。
    """
    implicit = _IMPLICIT.fullmatch(command_line)
    rest = _after_entry(implicit["command"]) if implicit else None
    if rest is None:
        typed = _COMMAND.fullmatch(command_line)
        if typed and "\n" in command_line and _after_entry(typed["command"]) is not None:
            raise _refusal("cmd.exeの命令に改行があり、改行から後ろの引数が消えた")
        return arguments
    parsed, operator = _split(rest)
    if operator is None:
        return parsed
    if "\n" in rest or operator:
        raise _refusal("値の中の`&`・`|`・`<`・`>`をcmd.exeが命令の区切りとして扱い、値の後ろが消えた")
    return arguments


def _after_entry(command: str) -> str | None:
    """命令が`atk.cmd`を起動するなら、その後ろの引数の並びを返す。  pyfltr: allow-comment"""
    if command.startswith('""'):
        # `/c`は、命令の全体を囲む引用符を1組だけ外す。  # pyfltr: allow-comment
        command = command[1:].rstrip().removesuffix('"')
    entry = _ENTRY.match(command)
    if entry is None:
        return None
    name = entry["bare"] if entry["quoted"] is None else entry["quoted"]
    return command[entry.end() :] if ntpath.basename(name).lower() in _NAMES else None


def _split(text: str) -> tuple[list[str], bool | None]:
    """Windowsの引数の規則で分ける。  pyfltr: allow-comment

    引用符の外に命令の区切りがあれば、2つ目に、それが値の途中にあるか（`a&b`）を返す。
    """
    words: list[str] = []
    word: list[str] | None = None
    quoted = False
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t" and not quoted:
            if word is not None:
                words.append("".join(word))
                word = None
            index += 1
            continue
        if char in _OPERATORS and not quoted:
            following = text[index + 1 : index + 2]
            return words, word is not None and not "".join(word).isdigit() and following not in {"", " ", "\t"}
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
                index += 1
            continue
        if char == '"':
            if quoted and text[index + 1 : index + 2] not in {"", " ", "\t"}:
                raise _refusal('値の中の`"`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
            quoted = not quoted
        else:
            word.append(char)
        index += 1
    if quoted:
        raise _refusal('値の中の`"`か末尾の`\\`を起動した側が区別できる形で渡しておらず、値の区切りが分からない')
    if word is not None:
        words.append("".join(word))
    return words, None


def _refusal(reason: str) -> next_action.ActionableError:
    return next_action.ActionableError(
        rejection.Check.MISTAKE.explain(f"{reason}ため、`atk`を実行しなかった"),
        next_action="値をUTF-8のファイルへ書き、`--note-file`・`--arguments-file`などのファイルで渡すオプションで再実行する。"
        "PowerShellがスクリプトを実行できる環境では、`atk.cmd`と同じ場所の`atk.ps1`に同じ引数を渡してもよい",
    )
