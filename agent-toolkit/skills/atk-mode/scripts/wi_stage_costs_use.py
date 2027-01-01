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
import re
import shlex
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from agent_toolkit._common import model_pricing, session_cost
from agent_toolkit._common.agy_records import normalize_tool_call
from agent_toolkit._common.bash_invocations import BashInvocation, extract_bash_effects
from agent_toolkit._common.bash_tokens import STATIC_UNKNOWN, UNKNOWN_BASH_WORD
from agent_toolkit._common.record_operations import codex_call, codex_result
from agent_toolkit._common.record_rows import is_codex_item
from agent_toolkit._common.session_record_data import _Record
from session_evidence_execution import read_operands
from session_evidence_stats import _compaction_event

DOCUMENT = "手順書の読み取り"
HELP = "`--help`"
WAIT = "待つだけの応答"
TOOL = "その他のツールの結果"
OUTPUT = "自分の出力"
BASE = "起動時の土台"
UNSPLIT = "分けられなかった分"
USES = (DOCUMENT, HELP, WAIT, TOOL, OUTPUT, BASE, UNSPLIT)

_JS_STRING = r"(`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
_EXEC_CELL_COMMAND = re.compile(rf"\bcmd\s*:\s*{_JS_STRING}", re.DOTALL | re.ASCII)
_CELL_STRING = re.compile(_JS_STRING, re.DOTALL)
_CELL_TOOL = re.compile(r"\btools(?:\.(\w+)|\[\s*[\"'`]([^\"'`]+))", re.ASCII)
_CELL_FILE = re.compile(r"\bfile\(((?:[^()]|\([^()]*\))*)\)", re.ASCII)
_DOCUMENT_PATH = re.compile(
    r"(?:(?:^|/)(?:SKILL|AGENTS|CLAUDE)|(?:^|/)(?:skills|references|roles|rules)/(?:.*/)?[^/]*)\.md(?:\.tmpl)?$"
)
"""エージェントの手順書（スキルとその参照資料、役割、規範）のパス。 pyfltr: allow-comment(判断の理由)"""
_SKILL_FILE = re.compile(
    r"(?:^|/|})((?![.]{1,2}/)[^/$`'\"(){}\s\x00-\x1f\x7f-\x9f\u2028\u2029\ue000]+"
    r"/(?:SKILL\.md|(?:references|roles)/[^$`'\"(){}\s\x00-\x1f\x7f-\x9f\u2028\u2029\ue000]+))$"
)
_CONTROL_OR_SENTINEL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ue000]")
_LINE_BREAK_OR_TAB = re.compile(r"[\r\n\t\u2028\u2029]+")
_EXPANSION_CHARS = ("$", UNKNOWN_BASH_WORD, STATIC_UNKNOWN)
_DYNAMIC_CHARS = (*_EXPANSION_CHARS, "*", "?")
_DOCUMENT_SEPARATOR = "\0"
UNKNOWN_TOOL = "不明な結果"
BASE_SYSTEM = "起動時の土台（システム等）"
BASE_PROMPT = "起動時の依頼文"
_FILE_NAME = re.compile(r"[^\s'\"`()\[\]]+\.[A-Za-z]{2,4}(?![\w.])", re.ASCII)
_BRACE_GROUP = re.compile(r"\{([^{},]+(?:,[^{},]+)+)\}")
_ATK_AUTO_TAG = re.compile(r"(?<!`)(?:<atk-auto(\s[^>]*)?>|</atk-auto>)", re.ASCII)
_ATK_AUTO_KIND = re.compile(r'\bkind="([^"]+)"', re.ASCII)
_STARTUP_DOC_PATH = re.compile(r"^資料:\s*(\S+)", re.MULTILINE)
_SUBCOMMAND_WORD = re.compile(r"^[a-z][a-z0-9_-]{0,31}$", re.ASCII)
_HEX_OID = re.compile(r"^(?=[0-9a-f]*\d)[0-9a-f]{7,}$", re.ASCII)
_SUBCOMMAND_COMMANDS = frozenset(
    {
        "apt",
        "atk",
        "aws",
        "az",
        "brew",
        "cargo",
        "chezmoi",
        "docker",
        "dotnet",
        "gcloud",
        "gh",
        "git",
        "go",
        "journalctl",
        "just",
        "kubectl",
        "make",
        "mise",
        "npm",
        "pip",
        "pnpm",
        "podman",
        "pre-commit",
        "prek",
        "ruff",
        "rustup",
        "systemctl",
        "terraform",
        "uv",
        "yarn",
    }
)
_ATK_TWO_LEVEL = frozenset({"wi", "agents", "config", "lane", "run-script", "review-table"})
_OPTION_WITH_ARG = frozenset({"-C", "-c", "-f", "-m", "-p", "--cwd", "--config", "--git-dir", "--work-tree", "--directory"})
_ID_PATTERNS = (
    re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", re.ASCII),
    re.compile(r"\d{8}-\d{6}(?:-\d{3,6})?", re.ASCII),
    re.compile(r"\d{4}-\d{2}-\d{2}(?:[T_-]\d{2}[:-]\d{2}(?:[:-]\d{2})?)?", re.ASCII),
    re.compile(r"\ba2-[0-9a-fA-F-]+\b", re.ASCII),
    re.compile(r"(?:^|[-_.])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}(?=$|[-_.])", re.ASCII),
    re.compile(r"(?:^|[-_.])(?!(?:[a-z]+\d{1,3})$)(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{8,}(?=$|[-_.])", re.ASCII),
    re.compile(r"(?:^|[-_])\d{3,}(?=$|[-_])", re.ASCII),
)
_HELP_OPTION = re.compile(r"(?:^|\s)--help(?=\s|$)")
_SILENT = frozenset({"[", "[[", "cd", "echo", "export", "mkdir", "printf", "set", "test", "true"})
"""結果の本文をほとんど増やさない文。区分の判定に使わない。 pyfltr: allow-comment(判断の理由)"""
_WAIT_COMMAND = re.compile(
    r"^(?:(?:sleep|wait|ps|pgrep|jobs)\b|kill\s+-0\b|gh\s+(?:run\s+(?:watch|view|list)|pr\s+checks)\b"
    r"|[\"']?(?:\S*/|\$\{?)?atk[}\"']*\s+(?:agents\s+(?:wait|list|show)|(?:\S+\s+)*status)\b)",
    re.ASCII,
)
_TASK_OUTPUT = re.compile(r"^(?:cat|head|tail)\s.*/tasks/\S+\.output\b", re.ASCII)
_DISPATCHED = re.compile(r"\(dispatched #(\d+)\)")
_EVENT = re.compile(r"<event nonce=[^>]*>")
_EVENT_CELL = re.compile(r' eval="(\d+)"')
_WAIT_TOOLS = frozenset({"Poll", "Monitor", "TaskOutput", "BashOutput", "ScheduleWakeup", "wait", "schedule"})
_AGENT_STATUS_TOOLS = frozenset({"list", "show", "start_status"})
_STATUS_ACTIONS = frozenset({"list", "status"})


def split_use(use: str) -> tuple[str, str | None]:
    """応答の費用の区分を、使い道と、名前ごとの細目（あれば）に分ける。 pyfltr: allow-comment(判断の理由)"""
    kind, separator, item = use.partition(_DOCUMENT_SEPARATOR)
    return kind, item if separator else None


def _strip_ids(text: str) -> str:
    cleaned = text
    for pattern in _ID_PATTERNS:
        cleaned = pattern.sub("-", cleaned)
    cleaned = re.sub(r"[-_]{2,}", "-", cleaned)
    return cleaned.strip("-_ .")


def has_control_or_sentinel(text: str) -> bool:
    return _CONTROL_OR_SENTINEL.search(text) is not None


def sanitize_item_name(name: str, *, fallback: str = UNKNOWN_TOOL) -> str:
    """名前ごとの表や日次記録へ出す項目名から内部プレースホルダと制御文字を除く。
    pyfltr: allow-comment(判断の理由)
    """
    cleaned = _LINE_BREAK_OR_TAB.sub(" ", name)
    cleaned = _CONTROL_OR_SENTINEL.sub("", cleaned)
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    cleaned = re.sub(r" {2,}", " ", cleaned).strip()
    return cleaned or fallback


def _has_expansion(text: str) -> bool:
    return any(ch in text for ch in _EXPANSION_CHARS)


def _has_dynamic(text: str) -> bool:
    return any(ch in text for ch in _DYNAMIC_CHARS)


def _variable_path_name(filename: str) -> str:
    _, dot, ext = filename.rpartition(".")
    clean_ext = ext.strip("'\"`{}()") if dot and re.fullmatch(r"[A-Za-z0-9]{1,8}", ext.strip("'\"`{}()")) else ""
    return f"変数パス/*.{clean_ext}" if clean_ext else "変数パス"


def _normalize_path_name(path: str) -> str:
    """ファイルパスから日付やIDを除いたファイル名を作る。種類の一覧を先に決めない。
    pyfltr: allow-comment(判断の理由)
    """
    normalized = path.replace("\\", "/").strip().strip("'\"`{}()")
    if not normalized or normalized == "-":
        return "標準入力"
    parts = [part for part in normalized.split("/") if part and part != "."]
    if not parts:
        return "ファイル"
    filename = parts[-1].strip("'\"`{}()")
    if _has_dynamic(filename):
        return _variable_path_name(filename)
    if filename.endswith(".exec-review.tsv"):
        stem, suffix = filename.removesuffix(".exec-review.tsv"), ".exec-review.tsv"
    elif "." in filename and not filename.startswith("."):
        stem, _, ext = filename.rpartition(".")
        suffix = f".{ext}"
    else:
        stem, suffix = filename, ""
    cleaned_stem = _strip_ids(stem)
    if not cleaned_stem:
        for parent in reversed(parts[:-1]):
            raw_parent = parent.strip("'\"`{}()")
            if _has_dynamic(raw_parent):
                continue
            cleaned_parent = _strip_ids(raw_parent)
            if cleaned_parent and not cleaned_parent.isdigit() and not has_control_or_sentinel(cleaned_parent):
                return sanitize_item_name(f"{cleaned_parent}/*{suffix}", fallback="ファイル")
        return sanitize_item_name(f"*{suffix}" if suffix else "ファイル", fallback="ファイル")
    if len(parts) >= 2:
        parent = parts[-2].strip("'\"`{}()")
        cleaned_parent = _strip_ids(parent)
        if (
            cleaned_parent
            and cleaned_parent != parent
            and not _has_dynamic(parent)
            and not has_control_or_sentinel(cleaned_parent)
            and cleaned_stem in {"output", "result", "report", "log", "index"}
        ):
            return sanitize_item_name(f"{cleaned_parent}/{cleaned_stem}{suffix}", fallback="ファイル")
    return sanitize_item_name(f"{cleaned_stem}{suffix}", fallback="ファイル")


def _tool_use(name: str) -> str:
    return f"{TOOL}{_DOCUMENT_SEPARATOR}{sanitize_item_name(name)}"


def _command_item_name(item: BashInvocation) -> str:
    tokens = item.displayed_tokens or item.variable_tokens
    if not tokens:
        return _tool_use(UNKNOWN_TOOL)
    cmd = PurePosixPath(tokens[0]).name.strip("'\"`")
    if (
        not cmd
        or not re.search(r"[A-Za-z0-9]", cmd, re.ASCII)
        or any(ch in cmd for ch in ("$", "{", "}", " ", "\t"))
        or has_control_or_sentinel(cmd)
    ):
        return _tool_use(UNKNOWN_TOOL)
    if cmd not in _SUBCOMMAND_COMMANDS:
        return _tool_use(cmd)
    words = [cmd]
    max_words = 2
    index = 1
    while index < len(tokens) and len(words) < max_words:
        token = tokens[index]
        if token == "--":
            break
        if token.startswith("-"):
            if len(words) > 1:
                break
            index += 2 if token in _OPTION_WITH_ARG and "=" not in token else 1
            continue
        if _SUBCOMMAND_WORD.fullmatch(token) and not _HEX_OID.fullmatch(token):
            words.append(token)
            index += 1
            if cmd == "atk":
                if len(words) == 2 and words[1] in _ATK_TWO_LEVEL:
                    max_words = 3
                elif words == ["atk", "wi", "process-loop"]:
                    max_words = 4
                elif words == ["atk", "wi", "process-loop", "judgment"]:
                    max_words = 5
        else:
            break
    return _tool_use(" ".join(words))


def _document_use(path: str) -> str:
    """手順書の区分。配布物・作業ツリーなど置き場所が違う同じ手順書を、同じ名前にそろえる。
    pyfltr: allow-comment(判断の理由)
    """
    path = path.replace("\\", "/").strip().removesuffix(".tmpl")
    filename = path.rpartition("/")[2]
    if _has_expansion(filename):
        name = _variable_path_name(filename)
    elif found := _SKILL_FILE.search(path):
        name = f"skills/{found[1]}"
    else:
        name = "rules/" + filename if "rules/" in path else filename
    return f"{DOCUMENT}{_DOCUMENT_SEPARATOR}{sanitize_item_name(name)}"


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            _text_of(item.get("text", item.get("content")) if isinstance(item, dict) else item) for item in content
        )
    return ""


def _statements(command: str) -> Iterator[tuple[str, BashInvocation]]:
    """結果の本文を増やす文だけを返す。パイプは先頭のコマンドで代表する。 pyfltr: allow-comment(判断の理由)"""
    groups: list[list[BashInvocation]] = []
    for item in extract_bash_effects(command):
        if item.captured or item.loop_condition or not item.variable_tokens:
            continue
        if item.pipelines and item.pipelines[-1][1] and groups:
            groups[-1].append(item)
        else:
            groups.append([item])
    for group in groups:
        silent = len(group) == 1 and PurePosixPath(group[0].variable_tokens[0]).name in _SILENT
        if silent or any(
            isinstance(item.variable_outputs[0], str) and not item.variable_outputs[0].startswith("/dev/") for item in group
        ):
            continue
        yield " ".join(source for item in group for source in item.sources), group[0]


def _expand_braces(path: str) -> list[str]:
    match = _BRACE_GROUP.search(path)
    if not match:
        return [path]
    prefix, suffix = path[: match.start()], path[match.end() :]
    return [f"{prefix}{part}{suffix}" for part in match.group(1).split(",")]


def _path_uses(paths: list[str], source: str) -> set[str]:
    """読む資料の区分。ファイル名が変数（`$`）のパスは、入力`source`に現れるファイル名で決める。
    pyfltr: allow-comment(判断の理由)
    """
    expanded = [item for path in paths for item in _expand_braces(path)]
    if any("$" in path.rpartition("/")[2] and not _DOCUMENT_PATH.search(path) for path in expanded):
        expanded = [item for path in (_FILE_NAME.findall(source) or expanded) for item in _expand_braces(path)]
    return {_document_use(path) if _DOCUMENT_PATH.search(path) else _tool_use(_normalize_path_name(path)) for path in expanded}


def _cell_path(argument: str) -> str:
    """`file(変数+'/a.md')`の引数を、変数を`${}`に置き換えたパスにする。 pyfltr: allow-comment(判断の理由)"""
    parts = _CELL_STRING.split(argument)
    return "".join(part[1:-1] if n % 2 else "${}" * bool(re.search(r"\w", part)) for n, part in enumerate(parts))


def _split_uses(uses: set[str]) -> tuple[str, ...]:
    """1つの結果に入った区分群を返す。空なら不明な結果とする。 pyfltr: allow-comment(判断の理由)"""
    return tuple(sorted(uses)) if uses else (_tool_use(UNKNOWN_TOOL),)


def _unresolved_read_uses(item: BashInvocation, source: str) -> set[str]:
    """パス候補が空だった読取コマンドで、バインディングまたは未解決置換から名前を決める。
    pyfltr: allow-comment(判断の理由)
    """
    bound = [src for binding in item.bindings if binding.name in item.references for src in binding.sources]
    if bound:
        return _path_uses(bound, source)
    tokens = item.displayed_tokens
    name = PurePosixPath(tokens[0]).name if tokens else ""
    skip_next = False
    for word in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if name in {"head", "tail"} and word in {"-n", "-c", "--lines", "--bytes"}:
            skip_next = True
            continue
        if not word.startswith("-") and (UNKNOWN_BASH_WORD in word or STATIC_UNKNOWN in word):
            return {_tool_use("変数パス")}
    return set()


def _command_uses(commands: list[str], source: str) -> set[str]:
    uses: set[str] = set()
    for command in commands:
        for statement, item in _statements(command):
            if _HELP_OPTION.search(statement):
                uses.add(HELP)
            else:
                operands = read_operands(item)
                if operands is None:
                    uses.add(_command_item_name(item))
                elif operands:
                    uses.update(_path_uses(operands, source))
                else:
                    uses.update(_unresolved_read_uses(item, source))
    return uses


def _commands_wait(commands: list[str]) -> bool:
    """全ての文が待ちか状態の照会か。待った後に背景の処理の出力を見る文も含める。 pyfltr: allow-comment(判断の理由)"""
    statements = [statement for command in commands for statement, _ in _statements(command)]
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


def _cell_call(source: str) -> tuple[tuple[str, ...], bool]:
    """JavaScriptのセル（Codexの`exec`、Claude Codeの`REPL`）の区分群と、待つだけかどうか。
    pyfltr: allow-comment(判断の理由)
    """
    literals = _CELL_STRING.findall(source)
    strings = _EXEC_CELL_COMMAND.findall(source) or [text for text in literals if re.search(r"\s", text[1:-1].strip())]
    commands = [text[1:-1] for text in strings]
    uses = _command_uses(commands, "\n".join(literals))
    names = "\n".join(text for text in literals if not re.search(r"\s", text))
    uses |= _path_uses([_cell_path(argument) for argument in _CELL_FILE.findall(source)], names)
    tools = [first or second for first, second in _CELL_TOOL.findall(source)]
    typed = re.search(r"\bchars\s*:\s*(?!\"\"|''|``)", source, re.ASCII) is not None
    others = [name for name in tools if name != "exec_command"]
    tools_wait = all(_tool_waits(name, {"chars": typed}) for name in others)
    runs = any(True for command in commands for _ in _statements(command)) or "exec_command" in tools
    waits = tools_wait and not _CELL_FILE.search(source) and (_commands_wait(commands) if runs else bool(others))
    return _split_uses(uses), waits


def _call(name: str, tool_input: dict[str, Any]) -> tuple[tuple[str, ...], bool]:
    """ツール呼び出しの結果の区分群と、待ち・状態の照会だけかどうか。 pyfltr: allow-comment(判断の理由)"""
    if _tool_waits(name, tool_input):
        return (_tool_use(name),), True
    if name == "Skill":
        return (_document_use(str(tool_input.get("skill") or "").rpartition(":")[2] + "/SKILL.md"),), False
    name, tool_input = normalize_tool_call(name, tool_input)
    if name in {"exec", "REPL"}:
        return _cell_call(str(tool_input.get("input") or tool_input.get("code") or ""))
    if name == "Read":
        path = str(tool_input.get("file_path") or tool_input.get("AbsolutePath") or "")
        return ((_document_use(path) if _DOCUMENT_PATH.search(path) else _tool_use(_normalize_path_name(path))),), False
    command = tool_input.get("command") or tool_input.get("cmd")
    command = shlex.join(map(str, command)) if isinstance(command, list) else command
    if not isinstance(command, str):
        return (_tool_use(name),), False
    return _split_uses(_command_uses([command], command)), _commands_wait([command])


def _calls(entry: dict[str, Any], runtime: str) -> Iterator[tuple[object, str, dict[str, Any]]]:
    if runtime == "codex":
        payload = entry.get("payload")
        if not isinstance(payload, dict) or not str(payload.get("type")).endswith("_call"):
            return
        call = codex_call(payload)
        tool_input: object = call.decoded_input if call is not None and call.encoded else {"input": payload.get("input")}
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
        result = codex_result(entry.get("payload"))
        return [] if result is None else [(result.call_id, _text_of(result.output))]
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


def _base_segments(text: str) -> list[tuple[str, int, int]]:
    """起動時の委譲本文か最初のユーザー発言を`<atk-auto>`の種別ごとと依頼文に分け、(区分, バイト数, 文字数)の組を返す。
    pyfltr: allow-comment(判断の理由)
    """
    if not text:
        return []
    segments: list[tuple[str, int, int]] = []
    pos = 0
    outside: list[str] = []
    stack: list[tuple[str, list[str]]] = []
    for match in _ATK_AUTO_TAG.finditer(text):
        parts = stack[-1][1] if stack else outside
        parts.append(text[pos : match.start()])
        pos = match.end()
        if match[0] != "</atk-auto>":
            stack.append((match[1] or "", [match[0]]))
            continue
        parts.append(match[0])
        if not stack:
            continue
        attrs, chunks = stack.pop()
        full = "".join(chunks)
        body = full[len(chunks[0]) : -len(chunks[-1])]
        kind_match = _ATK_AUTO_KIND.search(attrs)
        kind = kind_match.group(1) if kind_match else "auto"
        if kind == "startup-document" and (doc_match := _STARTUP_DOC_PATH.search(body)):
            doc_path = doc_match.group(1)
            doc_name = (
                split_use(_document_use(doc_path))[1] if _DOCUMENT_PATH.search(doc_path) else _normalize_path_name(doc_path)
            )
            label = f"起動資料:{doc_name}"
        else:
            label = f"起動:{sanitize_item_name(kind, fallback='auto')}"
        label = sanitize_item_name(label, fallback="起動:auto")
        segments.append((f"{BASE}{_DOCUMENT_SEPARATOR}{label}", len(full.encode("utf-8", errors="replace")), len(full)))
    for _, chunks in stack:
        outside.extend(chunks)
    outside.append(text[pos:])
    rest = "".join(outside).strip()
    if rest:
        segments.append((f"{BASE}{_DOCUMENT_SEPARATOR}{BASE_PROMPT}", len(rest.encode("utf-8", errors="replace")), len(rest)))
    return segments


class _Context:
    """会話に残っている内容の並び。区分とトークン数の組を、古い順に持つ。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self) -> None:
        self._parts: list[tuple[str, float]] = []
        self._base_count = 0
        self._output = 0

    def compact(self) -> None:
        """圧縮で、起動時の土台だけが残る。圧縮の要約は区分を決められない。 pyfltr: allow-comment(判断の理由)"""
        self._parts = self._parts[: self._base_count]
        self._output = 0

    def _add(self, use: str, tokens: float) -> None:
        if tokens <= 0:
            return
        if len(self._parts) > self._base_count and self._parts[-1][0] == use:
            tokens += self._parts.pop()[1]
        self._parts.append((use, tokens))

    def advance(
        self, tokens: dict[str, int], added: list[tuple[str, float]], base_text: str = ""
    ) -> dict[str, tuple[int, int, int]]:
        """応答の入力の大きさに合わせて、前の応答の出力と、その後に加わった本文を並びへ足す。
        pyfltr: allow-comment(判断の理由)
        """
        total = sum(tokens[key] for key in model_pricing.TOKEN_COMPONENTS[:3])
        output, self._output = self._output, tokens["output_tokens"]
        if not self._parts:
            segments = _base_segments(base_text)
            base_reads: dict[str, tuple[int, int, int]] = {}
            if not segments:
                self._parts = [(f"{BASE}{_DOCUMENT_SEPARATOR}{BASE_SYSTEM}", float(total))]
                self._base_count = 1
                return base_reads
            est = [(use, b / 3.0, chars) for use, b, chars in segments]
            est_total = sum(t for _, t, _ in est)
            scale = min(1.0, total / est_total) if est_total > 0 else 0.0
            assigned = 0.0
            parts: list[tuple[str, float]] = []
            for use, t, chars in est:
                tok = t * scale
                assigned += tok
                parts.append((use, tok))
                prev = base_reads.get(use)
                base_reads[use] = (1, chars, chars) if prev is None else (prev[0] + 1, prev[1] + chars, max(prev[2], chars))
            rest_base = max(0.0, total - assigned)
            if rest_base > 0:
                parts.insert(0, (f"{BASE}{_DOCUMENT_SEPARATOR}{BASE_SYSTEM}", rest_base))
            self._parts = parts
            self._base_count = len(parts)
            return base_reads
        size = sum(amount for _, amount in added)
        rest = total - sum(amount for _, amount in self._parts)
        if rest >= 0:
            own = min(output, rest)
            given = min(rest - own, size / 2)
            self._add(OUTPUT, own)
            for use, amount in added:
                self._add(use, given * amount / size if size else 0)
            self._add(UNSPLIT, rest - own - given)
            return {}
        self._add(OUTPUT, output)
        for use, amount in added:
            self._add(use, amount / 4)
        base_sum = sum(amount for _, amount in self._parts[: self._base_count])
        base = min(base_sum, total)
        others = sum(amount for _, amount in self._parts[self._base_count :])
        scale = (total - base) / others if others else 0
        base_scale = base / base_sum if base_sum > 0 else 0.0
        self._parts = [
            *((use, amount * base_scale) for use, amount in self._parts[: self._base_count]),
            *((use, amount * scale) for use, amount in self._parts[self._base_count :]),
        ]
        return {}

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
    """セッション記録を順に読み、会話へ加わった本文を区分ごとに集める。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, runtime: str) -> None:
        self._runtime = runtime
        self._results: dict[object, tuple[str, ...]] = {}
        self.added: list[tuple[str, float]] = []
        self.reads: dict[str, list[int]] = {}
        self.first_user_text: str = ""
        self.waits: list[bool] = []

    def _add(self, uses: tuple[str, ...], text: str) -> None:
        if not text:
            return
        targets = uses or (_tool_use(UNKNOWN_TOOL),)
        byte_share = len(text.encode("utf-8", errors="replace")) / len(targets)
        char_share = max(1, len(text) // len(targets))
        for use in targets:
            self.added.append((use, byte_share))
            stat = self.reads.get(use)
            if stat is None:
                self.reads[use] = [1, char_share, char_share]
            else:
                stat[0] += 1
                stat[1] += char_share
                if char_share > stat[2]:
                    stat[2] = char_share

    def _add_result(self, uses: tuple[str, ...], text: str) -> None:
        """REPLの結果は、実行の番号だけを先に返し、後の`Poll`の結果か添付の`event`で届く。
        pyfltr: allow-comment(判断の理由)
        """
        dispatched = _DISPATCHED.match(text)
        if dispatched:
            self._results[dispatched[1]] = uses
        starts = [0, *(match.start() for match in _EVENT.finditer(text)), len(text)]
        for start, end in itertools.pairwise(starts):
            event = _EVENT.match(text, start)
            evaluated = _EVENT_CELL.search(event[0]) if event else None
            self._add(self._results.get(evaluated[1], (_tool_use(UNKNOWN_TOOL),)) if evaluated else uses, text[start:end])

    def read(self, entry: dict[str, Any]) -> None:
        for call_id, name, tool_input in _calls(entry, self._runtime):
            self._results[call_id], waits = _call(name, tool_input)
            self.waits.append(waits)
        for call_id, text in _tool_output(entry, self._runtime):
            self._add_result(self._results.get(call_id, (_tool_use(UNKNOWN_TOOL),)), text)
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "poll_events":
            self._add_result((_tool_use(UNKNOWN_TOOL),), _text_of(attachment.get("envelopes")))
        source, text = _said(entry, self._runtime)
        # Codexは委譲本文より前にAGENTS.mdもuserとして記録する。 pyfltr: allow-comment(外部制約)
        if (
            source is None
            and text
            and (self._runtime != "codex" or entry["payload"].get("role") == "user")
            and (not self.first_user_text or ('kind="delivery"' in text and 'kind="delivery"' not in self.first_user_text))
        ):
            self.first_user_text = text
        self._add(self._results.get(source, (UNSPLIT,)), text)


def response_uses_and_reads(
    runtime: str, records: list[_Record], prices: list[session_cost.ResponsePrice]
) -> tuple[list[dict[str, float]], list[dict[str, tuple[int, int, int]]]]:
    """1つの記録の応答ごとに、費用の区分別の額と、その応答へ入った読取文字数統計を`prices`と同じ順で返す。
    pyfltr: allow-comment(判断の理由)
    """
    if not prices:
        return [], []
    starts = _starts(runtime, [record.entry for record in records], prices)
    order = sorted(range(len(prices)), key=starts.__getitem__)
    ends = [*(starts[number] for number in order[1:]), len(records)]
    result: list[dict[str, float]] = [{} for _ in prices]
    reads_result: list[dict[str, tuple[int, int, int]]] = [{} for _ in prices]
    context = _Context()
    conversation = _Conversation(runtime)
    for record in records[: starts[order[0]]]:
        conversation.read(record.entry)
    for number, end in zip(order, ends, strict=True):
        price = prices[number]
        if any(price.tokens.values()):
            base_reads = context.advance(price.tokens, conversation.added, conversation.first_user_text)
            step_reads: dict[str, tuple[int, int, int]] = dict(base_reads)
            for use, (cnt, total_c, max_c) in conversation.reads.items():
                if split_use(use)[0] in {TOOL, DOCUMENT}:
                    prev = step_reads.get(use)
                    step_reads[use] = (
                        (cnt, total_c, max_c) if prev is None else (prev[0] + cnt, prev[1] + total_c, max(prev[2], max_c))
                    )
            reads_result[number] = step_reads
            conversation.added = []
            conversation.reads = {}
            if price.usd is not None:
                result[number] = context.charge(price)
        conversation.waits = []
        for record in records[starts[number] : end]:
            if _compaction_event(record, "") is not None:
                context.compact()
                conversation.added = []
                conversation.reads = {}
            conversation.read(record.entry)
        if result[number] and conversation.waits and all(conversation.waits):
            result[number] = {WAIT: sum(result[number].values())}
    return result, reads_result


def response_uses(runtime: str, records: list[_Record], prices: list[session_cost.ResponsePrice]) -> list[dict[str, float]]:
    """1つの記録の応答ごとに、費用の区分別の額を`prices`と同じ順で返す。費用が不明な応答は空にする。

    区分は`split_use`で使い道と細目の名前に分ける。 pyfltr: allow-comment(判断の理由)
    """
    return response_uses_and_reads(runtime, records, prices)[0]
