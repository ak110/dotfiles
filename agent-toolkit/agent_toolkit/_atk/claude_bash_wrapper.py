"""Claude CodeのBashツールが本文へ付ける前置きと後置きを、作る側と同じ形に限って分ける。pyfltr: allow-comment

Bashツールは`bash -c`の本文を、shell-snapshotの`source`、SessionStartのhookが書いた環境の`export`行、
本体の初期化、`eval`したユーザーのコマンド、cwdの記録（`pwd -P >|`）の順に組み立てる。
agent-toolkitの`export`行は`$PATH`などの展開を含むため、本文全体を走査すると参照先を確定できない語になる。
試行worktreeの回収はこの関数で前置きを外し、前置きの静的な値と、残りの本文・ユーザーのコマンドを走査する。
"""

import dataclasses
import re
import shlex

from agent_toolkit._common import commit_hook_environment, plugin_environment

# `shlex.quote`が返す静的な語。展開を含む語は一致しない。  # pyfltr: allow-comment
_STATIC_WORD = r"""(?:[\w@%+=:,./-]+|'[^']*'(?:"'"'[^']*')*)"""
_HEAD = re.compile(rf"source (?P<snapshot>{_STATIC_WORD}) 2>/dev/null \|\| true && ", re.ASCII)
_TAIL = re.compile(
    rf" && eval (?P<command>'[^']*'(?:\"'\"'[^']*')*)(?: < /dev/null)? && pwd -P >\| (?P<record>{_STATIC_WORD})\Z",
    re.ASCII,
)
_EXPORT_LINE = re.compile(rf"export (?P<name>[A-Z_][A-Z0-9_]*)=(?P<value>{_STATIC_WORD})\n", re.ASCII)


def _path_exports_pattern() -> re.Pattern[str]:
    scripts, data = "\x00scripts\x00", "\x00data\x00"
    template = re.escape(plugin_environment.claude_exports(scripts, data).lstrip("\n"))
    for name, placeholder in (("scripts", scripts), ("data", data)):
        template = template.replace(re.escape(placeholder), f"(?P<{name}>{_STATIC_WORD})")
    return re.compile(template, re.ASCII)


_PATH_EXPORTS = _path_exports_pattern()


@dataclasses.dataclass(frozen=True)
class Parts:
    bodies: tuple[str, ...]
    paths: tuple[str, ...]


def split(body: str) -> Parts | None:
    head = _HEAD.match(body)
    if head is None:
        return None
    words = [head["snapshot"]]
    index = head.end()
    while True:
        while body.startswith("\n", index):
            index += 1
        end = _environment_block(body, index, words)
        if end is None:
            break
        index = end
    bodies = [body[: head.end()] + body[index:]]
    tail = _TAIL.search(bodies[0])
    if tail is not None:
        bodies = [bodies[0][: tail.start()], _unquote(tail["command"])]
        words.append(tail["record"])
    return Parts(tuple(bodies), tuple(_unquote(word) for word in words))


def _environment_block(body: str, index: int, words: list[str]) -> int | None:
    if (match := _PATH_EXPORTS.match(body, index)) is not None:
        words.extend((match["scripts"], match["data"]))
        return match.end()
    values: dict[str, str] = {}
    end = index
    while (line := _EXPORT_LINE.match(body, end)) is not None and line["name"] in commit_hook_environment.CLAUDE_EXPORTS:
        values[line["name"]] = _unquote(line["value"])
        end = line.end()
    if set(values) != set(commit_hook_environment.CLAUDE_EXPORTS):
        return None
    rendered = commit_hook_environment.claude_exports(values)
    if not body.startswith(rendered, index):
        return None
    words.extend(shlex.quote(value) for value in values.values())
    return index + len(rendered)


def _unquote(word: str) -> str:
    (value,) = shlex.split(word)
    return value
