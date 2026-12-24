"""応答の費用を、使い道（手順書の読み取り、待つだけの応答など）へ分ける。

応答の入力は、それまでの会話の全体である。応答ごとの入力の増分を、その間に会話へ加わったもの（自分の出力、ツールの結果、発言）へ
割り当てて会話の並びを作り、後の応答の費用も並びの順に割り当てる。
並びの先頭から順にキャッシュの読込・書込・通常の入力の単価が当たるため、読み取りの費用は、最初に読んだ時と読み直した時の両方を含む。
ツールの結果が複数ある増分は本文のバイト数で分けるため、区分ごとの額は推定である。合計は応答の費用と一致する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import itertools
import json
import re
import shlex
from collections.abc import Iterator
from typing import Any

from agent_toolkit._common import model_pricing, session_cost
from agent_toolkit._common.agy_records import normalize_tool_call
from agent_toolkit._common.record_rows import is_codex_item
from agent_toolkit._common.session_record_data import _Record
from session_evidence_stats import _compaction_event

DOCUMENT = "手順書の読み取り"
HELP = "`--help`"
WAIT = "待つだけの応答"
TOOL = "その他のツールの結果"
OUTPUT = "自分の出力"
BASE = "起動時の土台"
UNSPLIT = "分けられなかった分"
USES = (DOCUMENT, HELP, WAIT, TOOL, OUTPUT, BASE, UNSPLIT)

_READ_COMMAND = re.compile(r"^\s*(?:cat|sed\s+-n|nl|head|tail)\s")
_PATH_WORD = re.compile(r"/|\.[A-Za-z0-9]{1,6}$")
_COMMAND_SPLIT = re.compile(r"\s*(?:;|&&|\|\||\||\n)\s*")
_STATEMENT_SPLIT = re.compile(r"\s*(?:;|&&|\|\||\n)\s*")
_JS_STRING = r"(`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
_EXEC_CELL_COMMAND = re.compile(rf"\bcmd\s*:\s*{_JS_STRING}", re.DOTALL)
_CELL_STRING = re.compile(_JS_STRING, re.DOTALL)
_CELL_TOOL = re.compile(r"\btools(?:\.(\w+)|\[\s*[\"'`]([^\"'`]+))")
_CELL_FILE = re.compile(r"\bfile\(((?:[^()]|\([^()]*\))*)\)")
_DOCUMENT_PATH = re.compile(
    r"(?:(?:^|/)(?:SKILL|AGENTS|CLAUDE)|(?:^|/)(?:skills|references|roles|rules)/(?:.*/)?[^/]*)\.md(?:\.tmpl)?$"
)
"""エージェントの手順書（スキルとその参照資料、役割、規範）のパス。 pyfltr: allow-comment(判断の理由)"""
_SKILL_FILE = re.compile(r"[^/${}]+/(?:SKILL\.md|(?:references|roles)/.+)$")
_DOCUMENT_SEPARATOR = "\0"
MANY_DOCUMENTS = "分けられない複数の手順書"
_FILE_NAME = re.compile(r"[^\s'\"`()\[\]]+\.[A-Za-z]{2,4}(?![\w.])")
_HELP_OPTION = re.compile(r"(?:^|\s)--help(?=\s|$)")
_PREFIX = re.compile(r"^(?:(?:timeout\s+\S+|bash\s+-l?c|do|then|else|!|[A-Za-z_]\w*=\S*)\s+[\"']?(?=\S))+")
_SILENT = re.compile(
    r"^(?:#|\[|(?:cd|export|set|echo|printf|true|test|mkdir|for|while|until|if|fi|done|esac)\b|[A-Za-z_]\w*=\S*$|[\"'})]*$)"
)
"""結果の本文をほとんど増やさない文。区分の判定に使わない。 pyfltr: allow-comment(判断の理由)"""
_TO_FILE = re.compile(r"(?<![\d&>])>>?\s*(?!/dev/|&)\S")
_WAIT_COMMAND = re.compile(
    r"^(?:(?:sleep|wait|ps|pgrep|jobs)\b|kill\s+-0\b|gh\s+(?:run\s+(?:watch|view|list)|pr\s+checks)\b"
    r"|[\"']?(?:\S*/|\$\{?)?atk[}\"']*\s+(?:agents\s+(?:wait|list|show)|(?:\S+\s+)*status)\b)"
)
_TASK_OUTPUT = re.compile(r"^(?:cat|head|tail)\s.*/tasks/\S+\.output\b")
_DISPATCHED = re.compile(r"\(dispatched #(\d+)\)")
_EVENT = re.compile(r"<event nonce=[^>]*>")
_EVENT_CELL = re.compile(r' eval="(\d+)"')
_WAIT_TOOLS = frozenset({"Poll", "Monitor", "TaskOutput", "BashOutput", "ScheduleWakeup", "wait", "schedule"})
_AGENT_STATUS_TOOLS = frozenset({"list", "show", "start_status"})
_STATUS_ACTIONS = frozenset({"list", "status"})


def split_document(use: str) -> tuple[str, str | None]:
    """応答の費用の区分を、使い道と、手順書の読み取りなら手順書の名前に分ける。 pyfltr: allow-comment(判断の理由)"""
    kind, separator, document = use.partition(_DOCUMENT_SEPARATOR)
    return kind, document if separator else None


def _document_use(path: str) -> str:
    """手順書の区分。配布物・作業ツリーなど置き場所が違う同じ手順書を、同じ名前にそろえる。
    pyfltr: allow-comment(判断の理由)
    """
    path = path.removesuffix(".tmpl")
    if found := _SKILL_FILE.search(path):
        name = f"skills/{found[0]}"
    else:
        name = "rules/" + path.rpartition("/")[2] if "rules/" in path else path.rpartition("/")[2]
    return f"{DOCUMENT}{_DOCUMENT_SEPARATOR}{name}"


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            _text_of(item.get("text", item.get("content")) if isinstance(item, dict) else item) for item in content
        )
    return ""


def _statements(command: str) -> Iterator[str]:
    """結果の本文を増やす文だけを、前置き（環境変数・`timeout`など）を除いて返す。 pyfltr: allow-comment(判断の理由)"""
    for part in _STATEMENT_SPLIT.split(command.replace("\\\n", " ")):
        statement = _PREFIX.sub("", part.strip())
        if not _SILENT.match(statement) and not _TO_FILE.search(statement):
            yield statement


def _read_use(statement: str, source: str) -> str:
    """表示コマンドが読む資料の区分。 pyfltr: allow-comment(判断の理由)"""
    command = statement.split("|", 1)[0]
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    names = [word for word in words[1:] if not word.startswith("-") and ">" not in word]
    if words[0] == "sed":
        names = names[1:]
    return _one_use(_path_uses([name for name in names if _PATH_WORD.search(name) or "$" in name], source))


def _path_uses(paths: list[str], source: str) -> set[str]:
    """読む資料の区分。ファイル名が変数（`$`）のパスは、入力`source`に現れるファイル名で決める。
    pyfltr: allow-comment(判断の理由)
    """
    if any("$" in path.rpartition("/")[2] and not _DOCUMENT_PATH.search(path) for path in paths):
        paths = _FILE_NAME.findall(source) or paths
    return {_document_use(path) if _DOCUMENT_PATH.search(path) else TOOL for path in paths}


def _cell_path(argument: str) -> str:
    """`file(変数+'/a.md')`の引数を、変数を`$`に置き換えたパスにする。 pyfltr: allow-comment(判断の理由)"""
    parts = _CELL_STRING.split(argument)
    return "".join(part[1:-1] if n % 2 else "$" * bool(re.search(r"\w", part)) for n, part in enumerate(parts))


def _one_use(uses: set[str]) -> str:
    """1つの結果に入った区分。複数の区分の本文は、結果の中の境目が分からないため分けない。
    pyfltr: allow-comment(判断の理由)
    """
    if len(uses) > 1 and all(split_document(use)[0] == DOCUMENT for use in uses):
        return f"{DOCUMENT}{_DOCUMENT_SEPARATOR}{MANY_DOCUMENTS}"
    return TOOL if not uses else uses.pop() if len(uses) == 1 else UNSPLIT


def _command_uses(commands: list[str], source: str) -> set[str]:
    uses = set()
    for command in commands:
        for statement in _statements(command):
            if _HELP_OPTION.search(statement):
                uses.add(HELP)
            else:
                uses.add(_read_use(statement, source) if _READ_COMMAND.match(statement) else TOOL)
    return uses


def _commands_wait(commands: list[str]) -> bool:
    """全ての文が待ちか状態の照会か。待った後に背景の処理の出力を見る文も含める。 pyfltr: allow-comment(判断の理由)"""
    statements = [statement for command in commands for statement in _statements(command)]
    waits = [bool(_WAIT_COMMAND.match(statement)) for statement in statements]
    return any(waits) and all(wait or _TASK_OUTPUT.match(statement) for wait, statement in zip(waits, statements, strict=True))


def _tool_waits(name: str, tool_input: dict[str, Any]) -> bool:
    if name in _WAIT_TOOLS:
        return True
    if name in {"manage_task", "manage_subagents"}:
        return str(tool_input.get("Action", tool_input.get("action"))).lower() in _STATUS_ACTIONS
    if name == "write_stdin":
        return not tool_input.get("chars")
    server, _, tool = name.rpartition("__")
    return "agents" in server and tool in _AGENT_STATUS_TOOLS


def _cell_call(source: str) -> tuple[str, bool]:
    """JavaScriptのセル（Codexの`exec`、Claude Codeの`REPL`）の区分と、待つだけかどうか。
    pyfltr: allow-comment(判断の理由)
    """
    literals = _CELL_STRING.findall(source)
    strings = _EXEC_CELL_COMMAND.findall(source) or [text for text in literals if re.search(r"\s", text[1:-1].strip())]
    commands = [text[1:-1] for text in strings]
    uses = _command_uses(commands, "\n".join(literals))
    names = "\n".join(text for text in literals if not re.search(r"\s", text))
    uses |= _path_uses([_cell_path(argument) for argument in _CELL_FILE.findall(source)], names)
    tools = [first or second for first, second in _CELL_TOOL.findall(source)]
    typed = re.search(r"\bchars\s*:\s*(?!\"\"|''|``)", source) is not None
    others = [name for name in tools if name != "exec_command"]
    tools_wait = all(_tool_waits(name, {"chars": typed}) for name in others)
    runs = any(True for command in commands for _ in _statements(command)) or "exec_command" in tools
    waits = tools_wait and not _CELL_FILE.search(source) and (_commands_wait(commands) if runs else bool(others))
    return _one_use(uses), waits


def _call(name: str, tool_input: dict[str, Any]) -> tuple[str, bool]:
    """ツール呼び出しの結果の区分と、待ち・状態の照会だけかどうか。 pyfltr: allow-comment(判断の理由)"""
    if _tool_waits(name, tool_input):
        return TOOL, True
    if name == "Skill":
        return _document_use(str(tool_input.get("skill") or "").rpartition(":")[2] + "/SKILL.md"), False
    name, tool_input = normalize_tool_call(name, tool_input)
    if name in {"exec", "REPL"}:
        return _cell_call(str(tool_input.get("input") or tool_input.get("code") or ""))
    if name == "Read":
        path = str(tool_input.get("file_path") or tool_input.get("AbsolutePath") or "")
        return (_document_use(path) if _DOCUMENT_PATH.search(path) else TOOL), False
    command = tool_input.get("command") or tool_input.get("cmd")
    command = shlex.join(map(str, command)) if isinstance(command, list) else command
    if not isinstance(command, str):
        return TOOL, False
    return _one_use(_command_uses([command], command)), _commands_wait([command])


def _calls(entry: dict[str, Any], runtime: str) -> Iterator[tuple[object, str, dict[str, Any]]]:
    if runtime == "codex":
        payload = entry.get("payload")
        if not isinstance(payload, dict) or not str(payload.get("type")).endswith("_call"):
            return
        tool_input: object = {"input": payload.get("input")}
        if payload.get("type") == "function_call":
            try:
                tool_input = json.loads(payload.get("arguments") or "{}")
            except ValueError:
                tool_input = {}
        yield payload.get("call_id"), str(payload.get("name")), tool_input if isinstance(tool_input, dict) else {}
        return
    for block in _blocks(entry):
        if block.get("type") == "tool_use":
            tool_input = block.get("input")
            yield block.get("id"), str(block.get("name")), tool_input if isinstance(tool_input, dict) else {}


def _blocks(entry: dict[str, Any]) -> list[dict[str, Any]]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _tool_output(entry: dict[str, Any], runtime: str) -> list[tuple[object, str]]:
    if runtime == "codex":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") in {"function_call_output", "custom_tool_call_output"}:
            return [(payload.get("call_id"), _text_of(payload.get("output")))]
        return []
    return [
        (block.get("tool_use_id"), _text_of(block.get("content")))
        for block in _blocks(entry)
        if block.get("type") == "tool_result"
    ]


def _said(entry: dict[str, Any], runtime: str) -> tuple[object, str]:
    """会話へ加わった発言と、それを加えたツール呼び出し（スキルの本文など）。 pyfltr: allow-comment(判断の理由)"""
    if runtime == "codex":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") != "assistant":
            return None, _text_of(payload.get("content"))
        return None, ""
    if entry.get("type") != "user":
        return None, ""
    return entry.get("sourceToolUseID"), _text_of([block for block in _blocks(entry) if block.get("type") == "text"])


def _generated(entry: dict[str, Any]) -> bool:
    payload = entry.get("payload")
    if not is_codex_item(entry) or not isinstance(payload, dict):
        return False
    kind = str(payload.get("type"))
    return kind == "reasoning" or kind.endswith("_call") or (kind == "message" and payload.get("role") == "assistant")


def _starts(runtime: str, entries: list[dict[str, Any]], prices: list[session_cost.ResponsePrice]) -> list[int]:
    """応答ごとに、出力の最初の行。それより前の行が、その応答の入力になる。

    Codexは応答の消費量をツールの結果の後に書き、Claude Codeは1つの応答を複数の行に分け、その間にツールの結果を書く。
    pyfltr: allow-comment(判断の理由)
    """
    if runtime == "codex":
        starts = []
        previous = 0
        for price in prices:
            lines = range(previous, price.index)
            starts.append(next((line for line in lines if _generated(entries[line])), price.index))
            previous = price.index + 1
        return starts
    if runtime == "claude":
        first: dict[object, int] = {}
        for line, entry in enumerate(entries):
            if entry.get("type") == "assistant" and isinstance(message := entry.get("message"), dict):
                first.setdefault(message.get("id") or line, line)
        return [first[(entries[price.index]["message"]).get("id") or price.index] for price in prices]
    return [price.index for price in prices]


class _Context:
    """会話に残っている内容の並び。区分とトークン数の組を、古い順に持つ。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self) -> None:
        self._parts: list[tuple[str, float]] = []
        self._output = 0

    def compact(self) -> None:
        """圧縮で、起動時の土台だけが残る。圧縮の要約は区分を決められない。 pyfltr: allow-comment(判断の理由)"""
        self._parts = self._parts[:1]
        self._output = 0

    def _add(self, use: str, tokens: float) -> None:
        if tokens <= 0:
            return
        if len(self._parts) > 1 and self._parts[-1][0] == use:
            tokens += self._parts.pop()[1]
        self._parts.append((use, tokens))

    def advance(self, tokens: dict[str, int], added: list[tuple[str, int]]) -> None:
        """応答の入力の大きさに合わせて、前の応答の出力と、その後に加わった本文を並びへ足す。
        pyfltr: allow-comment(判断の理由)
        """
        total = sum(tokens[key] for key in model_pricing.TOKEN_COMPONENTS[:3])
        output, self._output = self._output, tokens["output_tokens"]
        if not self._parts:
            self._parts = [(BASE, total)]
            return
        size = sum(amount for _, amount in added)
        rest = total - sum(amount for _, amount in self._parts)
        if rest >= 0:
            own = min(output, rest)
            given = min(rest - own, size / 2)
            self._add(OUTPUT, own)
            for use, amount in added:
                self._add(use, given * amount / size if size else 0)
            self._add(UNSPLIT, rest - own - given)
            return
        self._add(OUTPUT, output)
        for use, amount in added:
            self._add(use, amount / 4)
        base = min(self._parts[0][1], total)
        others = sum(amount for _, amount in self._parts[1:])
        scale = (total - base) / others if others else 0
        self._parts = [(BASE, total - others * scale), *((use, amount * scale) for use, amount in self._parts[1:])]

    def charge(self, price: session_cost.ResponsePrice) -> dict[str, float]:
        """新しい内容から通常の入力、書込の順に割り当て、残りをキャッシュの読込とする。
        pyfltr: allow-comment(判断の理由)
        """
        costs = model_pricing.component_prices(price.model, price.tokens, short_write_tokens=price.short_write)
        assert costs is not None
        fresh, write, read, output = costs
        fresh_tokens, write_tokens, read_tokens = (price.tokens[key] for key in model_pricing.TOKEN_COMPONENTS[:3])
        uses: dict[str, float] = collections.defaultdict(float)
        uses[OUTPUT] += output
        left: dict[str, float] = collections.defaultdict(float)
        for use, amount in self._parts:
            left[use] += amount
        position = len(self._parts) - 1
        available = self._parts[position][1]
        for needed, usd in ((fresh_tokens, fresh), (write_tokens, write)):
            rate = usd / needed if needed else 0.0
            remaining: float = needed
            while remaining > 0 and position >= 0:
                use = self._parts[position][0]
                taken = min(remaining, available)
                uses[use] += taken * rate
                left[use] -= taken
                remaining -= taken
                available -= taken
                if available <= 0:
                    position -= 1
                    available = self._parts[position][1] if position >= 0 else 0.0
        if read_tokens:
            for use, amount in left.items():
                uses[use] += max(amount, 0.0) * read / read_tokens
        return dict(uses)


class _Conversation:
    """会話の記録を順に読み、会話へ加わった本文を区分ごとに集める。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, runtime: str) -> None:
        self._runtime = runtime
        self._results: dict[object, str] = {}
        self.added: list[tuple[str, int]] = []
        self.waits: list[bool] = []

    def _add(self, use: str, text: str) -> None:
        if text:
            self.added.append((use, len(text.encode("utf-8", errors="replace"))))

    def _add_result(self, use: str, text: str) -> None:
        """REPLの結果は、実行の番号だけを先に返し、後の`Poll`の結果か添付の`event`で届く。
        pyfltr: allow-comment(判断の理由)
        """
        dispatched = _DISPATCHED.match(text)
        if dispatched:
            self._results[dispatched[1]] = use
        starts = [0, *(match.start() for match in _EVENT.finditer(text)), len(text)]
        for start, end in itertools.pairwise(starts):
            event = _EVENT.match(text, start)
            evaluated = _EVENT_CELL.search(event[0]) if event else None
            self._add(self._results.get(evaluated[1], TOOL) if evaluated else use, text[start:end])

    def read(self, entry: dict[str, Any]) -> None:
        for call_id, name, tool_input in _calls(entry, self._runtime):
            self._results[call_id], waits = _call(name, tool_input)
            self.waits.append(waits)
        for call_id, text in _tool_output(entry, self._runtime):
            self._add_result(self._results.get(call_id, TOOL), text)
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "poll_events":
            self._add_result(TOOL, _text_of(attachment.get("envelopes")))
        source, text = _said(entry, self._runtime)
        self._add(self._results.get(source, UNSPLIT), text)


def response_uses(runtime: str, records: list[_Record], prices: list[session_cost.ResponsePrice]) -> list[dict[str, float]]:
    """1つの記録の応答ごとに、費用の区分別の額を`prices`と同じ順で返す。費用が不明な応答は空にする。

    区分は`split_document`で使い道と手順書の名前に分ける。 pyfltr: allow-comment(判断の理由)
    """
    if not prices:
        return []
    starts = _starts(runtime, [record.entry for record in records], prices)
    order = sorted(range(len(prices)), key=starts.__getitem__)
    ends = [*(starts[number] for number in order[1:]), len(records)]
    result: list[dict[str, float]] = [{} for _ in prices]
    context = _Context()
    conversation = _Conversation(runtime)
    for number, end in zip(order, ends, strict=True):
        price = prices[number]
        if any(price.tokens.values()):
            context.advance(price.tokens, conversation.added)
            conversation.added = []
            if price.usd is not None:
                result[number] = context.charge(price)
        conversation.waits = []
        for record in records[starts[number] : end]:
            if _compaction_event(record, "") is not None:
                context.compact()
                conversation.added = []
            conversation.read(record.entry)
        if result[number] and conversation.waits and all(conversation.waits):
            result[number] = {WAIT: sum(result[number].values())}
    return result
