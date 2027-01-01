from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server.launch_requests_materials import _check_explore_materials, check_lane_owner_inputs
from agent_toolkit._common import task_documents
from agent_toolkit._common.markdown_headings import parse_headings
from agent_toolkit._common.message_format import AUTO_INSERTED_ELEMENT, auto_message
from agent_toolkit._common.next_action import ActionableError, LaunchInputError, for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._review import table_inputs

_PLUGIN_ROOT_VARIABLE = "${CLAUDE_PLUGIN_ROOT}"
_FRONTMATTER_START = "---\n"
_FRONTMATTER_END = "\n---\n"
_FRONTMATTER_KEY = re.compile(r"([A-Za-z_]+):")
_SERVER_ONLY_KEYS = frozenset(
    {"mode", "model_type", "required_inputs", "optional_inputs", "required_inputs_when", "startup_documents"}
)


def wrap_delivery_body(body: str) -> str:
    """配送境界は最初の開始タグと最後の同名終了タグで確定する。
    委譲先の解釈は委譲先の入口（`agent-toolkit:delegate/references/subagent.md`）が定める。
    pyfltr: allow-comment(連動先)
    """
    return auto_message(body, source="agents-server", kind="delivery")


def with_launcher_record(body: str, context: Mapping[str, Any]) -> str:
    notice = auto_message(json.dumps(dict(context), ensure_ascii=False), source="agents-server", kind="launcher-record")
    return _with_task_reference(body, notice)


def with_startup_documents(body: str, documents: str) -> str:
    if not documents:
        return body
    if task_documents.TASK_PROMPT_REFERENCES not in body:
        return body + "\n\n" + documents
    return _with_task_reference(body, documents)


def _with_task_reference(body: str, reference: str) -> str:
    instructions, boundary, remainder = body.partition(task_documents.TASK_PROMPT_REFERENCES)
    assert boundary
    return instructions + boundary + reference + "\n\n" + remainder


def role_document_start(prompt: str) -> int | None:
    if task_documents.launched_task_document(prompt) is None:
        return None
    _, boundary, document = prompt.partition(task_documents.TASK_PROMPT_REFERENCES)
    start = len(prompt) - len(document)
    if not boundary:
        return None
    if document.startswith(_FRONTMATTER_START):
        return start
    # `with_startup_documents`と`with_launcher_record`は、役割文書の前へ自動挿入の要素を並べる。
    # pyfltr: allow-comment(連動先)
    inserted_end = f"\n</{AUTO_INSERTED_ELEMENT}>\n\n"
    position = document.find(inserted_end + _FRONTMATTER_START)
    return None if position < 0 else start + position + len(inserted_end)


def without_server_settings(prompt: str) -> str:
    """担当へ送る本文から、起動側だけが使う役割宣言の項目を省く。

    会話の再開と交代が宣言を読み直すため、保存する起動の本文には使わない。 pyfltr: allow-comment(判断の理由)
    """
    start = role_document_start(prompt)
    if start is None:
        return prompt
    begin = start + len(_FRONTMATTER_START)
    end = prompt.find(_FRONTMATTER_END, begin)
    if end < 0:
        return prompt
    kept: list[str] = []
    dropping = False
    for line in prompt[begin : end + 1].splitlines(keepends=True):
        if key := _FRONTMATTER_KEY.match(line):
            dropping = key[1] in _SERVER_ONLY_KEYS
        if not dropping:
            kept.append(line)
    return prompt[:begin] + "".join(kept) + prompt[end + 1 :]


def check_declared_inputs(
    task_document: pathlib.Path,
    declaration: task_documents.TaskDocumentDeclaration,
    extra_params: Mapping[str, str],
) -> None:
    missing = [name for name in declaration.required_for(extra_params) if name not in extra_params]
    if missing and task_documents.REQUEST_INPUT in extra_params:
        return
    if missing:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"必須入力が欠けています: {', '.join(missing)}; 役割: {task_document}"),
            next_action=(
                _input_contract_guidance(task_document)
                + "欠けた入力を`--param <名前>=<値>`で加えるか、依頼本文を書いて、`atk agents start`を再発行する"
            ),
        )
    _check_explore_materials(task_document, extra_params)
    check_lane_owner_inputs(extra_params)
    if task_document.name == "exec.subagent.md":
        role = extra_params.get("担当種別")
        table = extra_params.get("レビュー指摘管理表")
        if role == "レビュー修正担当" and table is None:
            raise LaunchInputError(
                Check.MISTAKE.explain("レビュー指摘管理表がありません"),
                next_action="現在のレビュー指摘管理表を指定してstartを再発行する",
            )
        if role in ("レビュー修正担当", "CI修正担当") and table is not None:
            for path in input_file_list("レビュー指摘管理表", table):
                table_inputs.require_repair_decisions(path)


def path_lines_to_json(value: str) -> str:
    lines = [stripped for line in value.splitlines() if (stripped := line.strip())]
    if len(lines) < 2 or not all(pathlib.Path(line).is_absolute() and pathlib.Path(line).is_file() for line in lines):
        return value
    return json.dumps(lines, ensure_ascii=False)


def input_file_list(name: str, value: str) -> list[pathlib.Path]:
    guidance = f"{name}に実在するファイルの絶対パス1件か、重複の無いその非空JSON配列を指定する"
    try:
        items = json.loads(value) if value.lstrip().startswith("[") else [value]
    except json.JSONDecodeError as error:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"パス配列入力{name}のJSONを読めません: {value}"), next_action=guidance
        ) from error
    if not isinstance(items, list) or not items:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"パス配列入力{name}には空でない配列が必要です: {value}"), next_action=guidance
        )
    paths: list[pathlib.Path] = []
    for item in items:
        if not isinstance(item, str) or not pathlib.Path(item).is_absolute() or not pathlib.Path(item).is_file():
            raise LaunchInputError(
                Check.MISTAKE.explain(f"パス配列入力{name}の要素を受理できません: {item!r}"), next_action=guidance
            )
        paths.append(pathlib.Path(item))
    if len(set(paths)) != len(paths):
        raise LaunchInputError(Check.MISTAKE.explain(f"パス配列入力{name}に重複があります: {value}"), next_action=guidance)
    return paths


def _input_contract_guidance(task_document: pathlib.Path) -> str:
    try:
        targets = resolve_input_contracts(task_document)
    except ActionableError as error:
        return f"{error}。{error.next_action}。"
    return "入力の意味・制約は" + "、".join(f"`{path}`「{heading}」" for path, heading in targets) + "で確認する。"


def resolve_input_contracts(task_document: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    role = task_document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    try:
        root = task_documents.document_plugin_root(task_document)
        contracts = list(dict.fromkeys(path for path, name in task_documents.launch_contract_documents(root) if name == role))
        if not contracts and role in task_documents.SERVER_LAUNCHED_ROLES:
            headings = [name for _token, name in parse_headings(task_document.read_text(encoding="utf-8"), 2)]
            return [(task_document, "入力" if "入力" in headings else headings[0])]
        if not contracts:
            raise ValueError(f"{root}に{role}.subagent.mdを`起動対象:`に挙げる契約が無い")
        return [
            (path, _input_section(path) if path.name == f"{role}.parent.md" else _launch_section(path, role))
            for path in contracts
        ]
    except (OSError, UnicodeError, ValueError) as error:
        raise ActionableError(
            f"入力説明の起動・受領契約を解決できません: {error}",
            next_action=(
                for_error(
                    error,
                    hint="指定した役割文書と同じプラグインルートで、"
                    "役割を`起動対象:`に挙げる契約と入力の節を修復し、入力説明を確認する",
                )
            ),
        ) from error


_INPUT_SECTIONS = ("入力", "渡す入力")


def _input_section(contract: pathlib.Path) -> str:
    found = [name for _token, name in parse_headings(contract.read_text(encoding="utf-8"), 2) if name in _INPUT_SECTIONS]
    if len(found) != 1:
        raise ValueError(f"{contract}: 入力を説明するH2節（{'・'.join(_INPUT_SECTIONS)}）が{len(found)}件ある")
    return found[0]


def _launch_section(contract: pathlib.Path, role: str) -> str:
    text = contract.read_text(encoding="utf-8")
    line = next(
        index
        for index, value in enumerate(text.splitlines())
        if value.startswith("起動対象: ") and f"{role}.subagent.md" in value.removeprefix("起動対象: ").split(",")
    )
    headings = sorted(
        (token.map[0], name)
        for level in (2, 3)
        for token, name in parse_headings(text, level)
        if token.map is not None and token.map[0] < line
    )
    if not headings:
        raise ValueError(f"{contract}: {role}.subagent.mdの`起動対象:`より前に見出しが無い")
    return headings[-1][1]


def named_input_lines(params: Mapping[str, str]) -> list[str]:
    lines: list[str] = []
    for name, value in params.items():
        if "\n" in value:
            lines.append(f"{name}:")
            lines.extend(f"  {line}" for line in value.split("\n"))
        else:
            lines.append(f"{name}: {value}")
    return lines
