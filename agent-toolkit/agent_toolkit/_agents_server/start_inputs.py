from __future__ import annotations

import pathlib
import re
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import launch_requests, session_errors
from agent_toolkit._atk import lane_records
from agent_toolkit._common import runtime_environment, task_documents
from agent_toolkit._common.markdown_headings import without_literal_blocks
from agent_toolkit._common.next_action import LaunchInputError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote

REQUEST_INPUT = task_documents.REQUEST_INPUT
_REQUEST_IS = {"add-wi": "投入する要求", "defect-investigation": "対象の不良"}

DEFAULT_SUMMARY_POLICY = "終了コードと、失敗した時は原因が分かる出力の行を報告する。"


def working_directory(cwd: str | None, lane: str | None) -> str | None:
    caller = runtime_environment.current()
    if cwd is None and lane is not None:
        return _lane_worktree(lane, None if caller is None else caller.cwd)
    if caller is None:
        return cwd
    return str(caller.cwd if cwd is None else (caller.cwd / pathlib.Path(cwd).expanduser()))


def _lane_worktree(lane: str, near: pathlib.Path | None) -> str:
    records = [
        record
        for entry in lane_records.list_resources()["records"]
        if isinstance((record := entry["record"]).get("worktree"), str)
        and isinstance(record.get("lane"), str)
        and not lane_records.recovered(record)
    ]
    found = [record for record in records if lane_records.is_named(record, lane)]
    if len(found) > 1 and near is not None:
        places = {str(near), *map(str, near.parents)}
        found = [record for record in found if {str(record.get("repo")), record["worktree"]} & places] or found
    if len(found) == 1:
        return found[0]["worktree"]
    known = "、".join(sorted(f"{lane_records.display_lane(record)}={record['worktree']}" for record in found or records))
    raise session_errors.StartInputError(
        Check.MISTAKE.explain(
            f"レーン{lane}の作業ツリーが{'複数ある' if found else '見つからない'}。委譲先は起動していない。"
            f"レーン: {known or 'なし'}"
        ),
        next_action="作業ツリーの絶対パスを`cwd`（`atk agents start`では`-C`）へ渡す",
    )


def freeform_body(prompt: str, params: Mapping[str, str] | None) -> str:
    return "\n".join([prompt, "", *launch_requests.named_input_lines(params)]) if params else prompt


def shell_inputs(
    prompt: str | None, command: str | None, policy: str | None, params: Mapping[str, str] | None
) -> tuple[str | None, str]:
    named = dict(params or {})
    command = command or named.pop("command", None)
    policies = [policy or named.pop("summary_policy", None), prompt if command is not None else None]
    policies.append("\n".join(launch_requests.named_input_lines(named)))
    return command or prompt, "\n".join(text for text in policies if text) or DEFAULT_SUMMARY_POLICY


def role_inputs(role: str, params: Mapping[str, str], prompt: str | None, cwd: str) -> tuple[dict[str, str], list[str]]:
    document = launch_requests.resolve_task_document_path(role)
    declaration = task_documents.read_declaration(document)
    placed, notes = dict(params), []
    if isinstance(declaration, str):
        return (placed if prompt is None else {**placed, REQUEST_INPUT: prompt}), notes
    name = document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    if prompt is not None and prompt.strip():
        target = _REQUEST_IS.get(name, REQUEST_INPUT)
        placed[target if target not in placed else REQUEST_INPUT] = prompt
        missing = [
            item
            for item in declaration.required_for(placed)
            if item not in placed and item != task_documents.AUTO_PROVIDED_INPUT
        ]
        if missing:
            notes.append(
                f"役割の必須の入力がない: {'、'.join(missing)}。依頼本文だけを渡して起動した。"
                "本文にも書いていなければ`atk agents send-message`で伝える"
            )
    if undeclared := [item for item in placed if item not in declaration.accepted and item != REQUEST_INPUT]:
        notes.append(
            f"役割が決めていない名前の入力も、そのまま渡した: {'、'.join(undeclared)}。"
            f"役割の入力: {'、'.join(sorted(declaration.accepted))}"
        )
    if name == "add-wi":
        notes += _add_destination(placed, cwd)
    return placed, notes


_DESTINATION = re.compile(r"^(?:[ \t]*[-*][ \t]+)?(?:共通:[ \t]*)?投入先(?:の対象リポジトリ)?[：: \t]", re.MULTILINE)
_HEADING_DESTINATION = re.compile(
    r"^#{1,6}[ \t].*?投入先(?:の対象リポジトリ)?[：:][ \t]*(?:(?:AWI|UWI)[ \t]+)?`?[\w.~:-]*[/\\]", re.MULTILINE | re.ASCII
)
_DEFAULT_DESTINATION = "投入先が書かれていない要求の既定の投入先"
_COMMON_INPUT = re.compile(
    r"^(?:[ \t]*[-*][ \t]+)?共通(?:の入力|入力)?[：:][ \t]*(?P<path>[^`\r\n]+|`[^`\r\n]+`)[ \t]*$",
    re.MULTILINE,
)
_REQUIREMENT = re.compile(r"(?=^##[ \t]+要求(?:[ \t：:（(#A-Za-z0-9０-９-]|$))", re.MULTILINE)
_OTHER_REQUIREMENT = re.compile(r"(?=^#{2,6}[ \t])|(?!\A)(?=^#[ \t])|(?=^#[ \t](?s:.*)^#[ \t])", re.MULTILINE)


def _add_destination(params: dict[str, str], cwd: str) -> list[str]:
    text = params.get("投入する要求", "").strip()
    if not text or not params.keys().isdisjoint(("投入先", _DEFAULT_DESTINATION)):
        return []
    if "\n" not in text and pathlib.Path(text).is_absolute():
        text = _read_requirement(pathlib.Path(text))
    text = without_literal_blocks(text).strip()
    preamble, *requirements = (_REQUIREMENT if _REQUIREMENT.search(text) else _OTHER_REQUIREMENT).split(text)
    shared = [preamble]
    for reference in _COMMON_INPUT.finditer(preamble):
        path = pathlib.Path(reference["path"].strip().strip("`"))
        if path.is_absolute():
            shared.append(without_literal_blocks(_read_requirement(path)))
    entry = text.partition("\n")[0].split("=", maxsplit=3)
    if (
        any(map(_DESTINATION.search, shared))
        or (requirements and all(_DESTINATION.search(item) or _HEADING_DESTINATION.search(item) for item in requirements))
        or (len(entry) == 4 and entry[2].casefold() in {"awi", "uwi"})
    ):
        return []
    target = _repository(cwd)
    params[_DEFAULT_DESTINATION] = target
    return [f"投入先の書かれていない要求の投入先を、作業ディレクトリのリポジトリにした: {target}"]


def _repository(cwd: str) -> str:
    try:
        return remote.normalize_remote_url(remote.origin_url(cwd) or "")
    except ValueError:
        return cwd


def _read_requirement(path: pathlib.Path) -> str:
    try:
        if not path.is_file():
            raise OSError("通常のファイルではない")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise LaunchInputError(
            f"投入する要求か共通入力のファイルを読み取れません: {path}: {error}。委譲先は起動していない。",
            next_action="UTF-8の要求ファイルと共通入力の絶対パスを確認して同じstartを再発行する",
        ) from error


def send_arguments(given: Mapping[str, Any]) -> dict[str, Any]:
    arguments = dict(given)
    body = "\n\n".join(
        text for name in ("prompt", "message", "supplement") if isinstance(text := arguments.pop(name, None), str) and text
    )
    if arguments.get("instruction"):
        if body:
            arguments["supplement"] = body
        return arguments
    arguments.pop("instruction", None)
    named = arguments.pop("extra_params", None)
    if body or named:
        arguments["prompt"] = freeform_body(body, named).strip() if named else body
    return arguments
