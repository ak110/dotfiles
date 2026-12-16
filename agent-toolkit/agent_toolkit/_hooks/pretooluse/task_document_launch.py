"""`<役割名>.subagent.md`の実行命令を持つ委譲プロンプトの起動形式を案内する。  pyfltr: allow-comment

`<役割名>.subagent.md`を持つ委譲では、委譲先の手順、権限、検証方法、返却形式は
`<役割名>.subagent.md`と委譲先が読む規範が定める。委譲プロンプトへそれらを書き足すと、委譲の費用が増え、指示の重複や
委譲元の先入観が委譲先へ混入する。本モジュールは次の2つを警告する。

- `agents_server`の`start`のうち、自由本文を渡すmode（`delegate`・`explore`・`write`）の本文が
  `<役割名>.subagent.md`の実行を命じる起動。
  `<役割名>.subagent.md`を指定する起動は`start`のtaskへ`subagent_md_path`（役割名）と`extra_params`で渡す
- `Agent`ツールの本文が`<役割名>.subagent.md`の実行を命じ、1行目の`<.subagent.mdの絶対パス>の手順を実行せよ。`と
  宣言済みの入力名の行（字下げした続きの行を含む）以外を含む起動

実行の命令は、引用とコードの外で文書の絶対パスの直後に実行を求める述語が続く文として判定する。
定型の`<.subagent.mdの絶対パス>の手順を実行せよ。`に限らず、パスの後の空白、`に従って作業せよ`・`に従い作業せよ`などの言い回し、
`を読み、その手順を実行せよ`のように文書を読む指示へ実行を続ける文、同じ行に続く指示を持つ命令も対象とする。

起動形式と余分な説明は警告で案内する。コンテキストへの取込みだけを実害として遮断しない。
定型起動で宣言済みの必須入力が欠けていれば警告する。
宣言を読めない`<役割名>.subagent.md`は入力との一致を確かめられないため遮断しない（`agents_server`の`start`も警告だけで起動を続ける）。
宣言の解析は`agents_server`の`start`と`agent_toolkit._common.task_documents`を共有する。
必須入力の欠落と宣言外の入力名は、`start`と同じ関数で本文が指した文書の宣言と比べて検出する。
バージョン別の配布物を保持rootへ複製する解決は委譲先を起動する側の責務であり、検査だけのhookでは行わない。
読解・比較の参照と、コードや引用に載せた命令の例は通す。命令を確定できない参照も通し、会話の意味を推定しない。
"""

from __future__ import annotations

import functools
import pathlib
import re
import string

lazy import markdown_it
lazy from markdown_it.token import Token

from agent_toolkit._agents_server import tool_names as _tool_names
from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._agents_server import launch_requests_inputs
lazy from agent_toolkit._common import task_documents
lazy from agent_toolkit._hooks import notice_render
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

START_TOOLS: frozenset[str] = frozenset(
    f"{namespace}{operation}" for namespace in _tool_names.MCP_NAMESPACES for operation in _tool_names.START_OPERATIONS
)
"""`agents_server`の起動ツールの完全修飾名。"""

FREE_TEXT_START_MODES: frozenset[str] = frozenset({"delegate", "explore", "write"})
"""`start`のうち、本文を自由に書くmode。"""

AGENT_TOOL_NAMES: frozenset[str] = frozenset({"Agent", "Task"})
"""Claude Codeのサブエージェント起動ツール名（旧名`Task`を含む）。"""

_INPUT_LINE_PATTERN = re.compile(r"^(?P<name>[^\s:：][^:：]*?):(?: (?P<value>.*))?$")
_DOCUMENT_STEPS = r"(?:の(?:手順|工程|指示)|を(?:読み|読んで)\s*[、,]?\s*(?:(?:その|同書の)?(?:手順|工程|指示)|それ))"
"""パスの直後で文書の手順を指す句。文書を読む指示に続けて「その手順」「それ」で手順を指す形を含める。"""
_EXECUTION_AFTER_PATH = re.compile(
    rf"""`?\s*(?:
        (?:{_DOCUMENT_STEPS}\s*)?に従(?:え|うこと)
      | (?:
            {_DOCUMENT_STEPS}\s*(?:を|に(?:従って|従い|沿って|沿い)|どおりに?|で)?
          | に(?:従って|従い|沿って|沿い)
          | を
          | どおりに?
        )?\s*
        (?:
            (?:実行|実施|遂行|作業|処理)(?:せよ|しろ|しなさい|して|すること|し[、,]|する(?:[。.]|$))
          | 進め(?:よ|て|ること|[、,]|る(?:[。.]|$))
        )
    )""",
    re.VERBOSE,
)
"""文書の絶対パスの直後に続き、その文書の手順の実行を求める述語。読解・引用・比較の述語は含めない。"""
_QUOTE_OPENERS = ("「", "『", "“", '"', "'")
"""直前にあると、続く命令を引用した文として扱う開き括弧と引用符。"""
_MASKED_CODE = "\x00"
"""文書の絶対パス以外を内容とするインラインコードの置き換え。コード中の命令例を実行の命令と区別する。"""
_CONTINUATION_PREFIX = "  "
_CORRECTED_RESOURCE_INPUT = "是正済み資源"
_BUILTIN_COMMON_INPUTS = frozenset({"委譲先の入口", "応答言語", _CORRECTED_RESOURCE_INPUT})


@functools.cache
def _markdown() -> markdown_it.MarkdownIt:
    return markdown_it.MarkdownIt("commonmark")


def check_task_document_launch(tool_name: str, tool_input: dict) -> Decision:
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str):
        return Decision()
    if tool_name in START_TOOLS:
        operation = tool_name.rsplit("__", 1)[-1]
        mode = _tool_names.start_mode(operation, tool_input)
        return _check_free_text_start(mode, prompt) if mode in FREE_TEXT_START_MODES else Decision()
    if tool_name in AGENT_TOOL_NAMES:
        return _check_agent_prompt(prompt)
    return Decision()


def _check_free_text_start(mode: str, prompt: str) -> Decision:
    document = _execution_document(prompt)
    if document is None:
        return Decision()
    role_name = document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    return Decision(
        notices=(
            _llm_notice(
                notice_render.free_text_task_launch(mode=mode, document=str(document), role_name=role_name),
                tag=_WARN_TAG,
                subject=prompt,
                removable_cause=True,
            ),
        )
    )


def _check_agent_prompt(prompt: str) -> Decision:
    document = _execution_document(prompt)
    if document is None:
        return Decision()
    lines = prompt.rstrip().splitlines()
    expected_first = f"{document}の手順を実行せよ。"
    declaration = task_documents.read_declaration(document)
    if isinstance(declaration, str):
        return Decision()
    accepted = declaration.accepted
    documented_inputs = sorted(accepted | _BUILTIN_COMMON_INPUTS)
    role_lines: list[str] = []
    seen_common: set[str] = set()
    violations: list[str] = []
    if not lines or not task_documents.is_builtin_task_prompt_header(lines[0], document):
        violations.append(lines[0] if lines else "")
    in_value = False
    for line in lines[1:]:
        if in_value and (line.startswith(_CONTINUATION_PREFIX) or not line):
            role_lines.append(line)
            continue
        match = _INPUT_LINE_PATTERN.match(line)
        name = match["name"] if match is not None else ""
        in_value = False
        if name in _BUILTIN_COMMON_INPUTS:
            identity = line.rstrip() if name == _CORRECTED_RESOURCE_INPUT else name
            if identity not in seen_common:
                seen_common.add(identity)
                role_lines.append("")
                continue
        elif name in accepted:
            in_value = True
            role_lines.append(line)
            continue
        violations.append(line)
    if not violations:
        try:
            params = task_documents.parse_named_inputs(role_lines)
            launch_requests_inputs.check_declared_inputs(document, declaration, params)
        except ValueError as error:
            return Decision(
                notices=(
                    _llm_notice(
                        notice_render.task_launch_missing_inputs(
                            error=str(error), expected_first=expected_first, accepted=documented_inputs
                        ),
                        tag="warn",
                        removable_cause=True,
                    ),
                ),
            )
        return Decision()
    return Decision(
        notices=(
            _llm_notice(
                notice_render.task_launch_extra_lines(
                    document=str(document), expected_first=expected_first, accepted=documented_inputs, violations=violations
                ),
                tag=_WARN_TAG,
                subject=prompt,
                removable_cause=True,
            ),
        )
    )


def _execution_document(prompt: str) -> pathlib.Path | None:
    documents = task_documents.find_task_documents(prompt)
    if not documents:
        return None
    paths = {str(document): document for document in documents}

    for path, document in tuple(paths.items()):
        escaped = "".join("\\" + char if char in string.punctuation else char for char in path)
        prompt = prompt.replace(path, escaped)
        paths[escaped] = document
    quote_depth = 0
    for token in _markdown().parse(prompt):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        elif token.type == "inline" and not quote_depth:
            for line in _plain_text(token, paths).splitlines():
                document = _commanded_document(line, paths)
                if document is not None:
                    return document
    return None


def _plain_text(token: Token, paths: dict[str, pathlib.Path]) -> str:
    parts: list[str] = []
    for child in token.children or []:
        if child.type == "text":
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif child.type == "code_inline":
            parts.append(f"`{child.content}`" if child.content.strip() in paths else _MASKED_CODE)
    return "".join(parts)


def _commanded_document(line: str, paths: dict[str, pathlib.Path]) -> pathlib.Path | None:
    for text, document in paths.items():
        start = line.find(text)
        while start >= 0:
            before = line[:start].rstrip("`").rstrip()
            quoted = before.endswith(_QUOTE_OPENERS)
            if not quoted and _EXECUTION_AFTER_PATH.match(line, start + len(text)) is not None:
                return document
            start = line.find(text, start + 1)
    return None
