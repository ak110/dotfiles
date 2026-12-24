"""委譲先が圧縮・交代の後に読み直す起動依頼を保存し、追送で変わった要求を反映する。

作業契約（`work-contract.md`）は、残す値がある担当だけが同じディレクトリへ自分で作る。  pyfltr: allow-comment
"""

from __future__ import annotations

import logging
import pathlib
import threading
from collections.abc import Mapping

from agent_toolkit._agents_server import manager_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.launch_requests_inputs import named_input_lines
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import delegated_session
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.delegated_session import RECORD_NAME, STARTUP_REQUEST_NAME
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger(__name__)
_UPDATE_LOCK = threading.Lock()

_UNCONFIRMED_HEADING = (
    "**配送結果が不明な変更（この追送を受け取っていれば上の依頼へ反映してこの欄から消し、"
    "受け取っていなければ現行の依頼ではない）**"
)
_UNCONFIRMED = f"\n\n{_UNCONFIRMED_HEADING}\n\n"


def task_request(subagent_md_path: str, inputs: Mapping[str, str]) -> str:
    role = pathlib.PurePath(subagent_md_path).name.removesuffix(".subagent.md")
    return "\n".join([f"役割: {role}", "入力:", *named_input_lines(dict(inputs))])


def mark_contract_update(prompt: str) -> str:
    return f"{prompt}\n\n" + auto_message(
        "委譲元が依頼の変更を添えており、サーバーが起動依頼（`startup-request.md`）への反映を試みますが、反映できない場合があります。"
        "作業へ進む前に自分の起動依頼と、作っていれば作業契約（`work-contract.md`）を読み、今の依頼と違う箇所は"
        "目的も含めて自分で書き換えてください。反映済みの変更は重ねて書かないでください。",
        source="agents-server",
        kind="work-contract-update",
    )


def _existing_request(launch_prompt: str) -> pathlib.Path | None:
    path = delegated_session.prompt_own_request_path(launch_prompt, managed_temp.temp_root_path())
    return path if path is not None and path.is_file() else None


def _prepare_launch(request: str | pathlib.Path) -> pathlib.Path:
    path = managed_temp.create_managed_temp("work-contract") / STARTUP_REQUEST_NAME
    if isinstance(request, str):
        atomic_write(path, request.strip() + "\n")
        return path
    for name in (STARTUP_REQUEST_NAME, RECORD_NAME):
        if (source := request.with_name(name)).is_file():
            atomic_write(path.with_name(name), source.read_bytes())
    return path


async def prepare_launch(prompt: str, request: str | pathlib.Path, warnings: list[dict[str, str]]) -> str:
    try:
        path = await run_file_operation(_prepare_launch, request)
    except (managed_temp.ManagedTempError, OSError) as error:
        _LOG.warning("委譲先の起動前に起動依頼を保存できない", exc_info=True)
        warnings.append({"scope": "work-contract", "message": f"委譲先の起動依頼を保存できない（{error}）。"})
        return delegated_session.split_own_contract_notice(prompt)[0]
    reading = (
        f"依頼文が読取範囲を限っていても、着手前にこの起動依頼と、同じディレクトリにあれば`{RECORD_NAME}`を読んでください。\n"
        if isinstance(request, pathlib.Path)
        else "起動の本文と同じ内容です。"
        "着手前には読まず、会話の圧縮後と再開時に、依頼文が読取範囲を限っていても読んでください。\n"
    )
    notice = auto_message(
        f"{delegated_session.OWN_REQUEST_LINE_PREFIX}{path}\n{reading}"
        f"起動依頼・会話の記録・WI・計画・Git履歴から戻せない目的・制約を残す時だけ、同じディレクトリに`{RECORD_NAME}`を自分で作ります。"
        "成果物の編集先が限定されていても、この2ファイルに限り書き込めます。実行環境が書き込みを拒否した場合は書き込まないでください。",
        source="agents-server",
        kind=delegated_session.OWN_CONTRACT_KIND,
    )
    return prompt + "\n\n" + notice


async def prepare_handoff(prompt: str, predecessor_prompt: str, warnings: list[dict[str, str]]) -> str:
    source = await run_file_operation(_existing_request, predecessor_prompt)
    return prompt if source is None else await prepare_launch(prompt, source, warnings)


def _edit_request(active: str, changes: Mapping[str, str]) -> str:
    edits: list[tuple[int, int, str]] = []
    for old, new in changes.items():
        if old:
            start = active.find(old)
            if start < 0 or active.find(old, start + 1) >= 0:
                raise ValueError(Check.MISTAKE.explain("置換・取消の元の文が現在の依頼に一意に存在しない"))
            edits.append((start, start + len(old), new))
    right = len(active)
    for start, end, new in sorted(edits, reverse=True):
        if end > right:
            raise ValueError(Check.MISTAKE.explain("置換・取消の対象が同じ箇所に重なっている"))
        active = f"{active[:start]}{new}{active[end:]}"
        right = start
    addition = changes.get("")
    return f"{active.rstrip()}\n\n{addition}" if addition else active


def apply_followup(changes: Mapping[str, str], delivery: str, launch_prompt: str) -> str | None:
    if not changes or delivery not in {"steered", "queued", "reply_started", "reply_ambiguous"}:
        return None
    try:
        path = _existing_request(launch_prompt)
        if path is None:
            raise ValueError("担当の起動依頼が無い")
        with _UPDATE_LOCK:
            body = path.read_text(encoding="utf-8")
            active, _heading, listed = body.rstrip("\n").partition(_UNCONFIRMED)
            entry = "- " + "、".join(f"{old!r} → {new!r}" for old, new in sorted(changes.items()))
            pending = [line for line in listed.splitlines() if line and line != entry]
            if delivery == "reply_ambiguous":
                pending.append(entry)
            else:
                active = _edit_request(active, changes)
            updated = active.rstrip() + (_UNCONFIRMED + "\n".join(pending) if pending else "") + "\n"
            if updated != body:
                atomic_write(path, updated)
    except (managed_temp.ManagedTempError, OSError, ValueError) as error:
        _LOG.warning("委譲先の起動依頼を更新できない", exc_info=True)
        return f"委譲先の起動依頼を更新できない（{error}）。追送の配送結果はdeliveryを確認し、起動依頼だけを更新する。"
    return None


async def record_followup(response: manager_types.Delivered, changes: Mapping[str, str], launch_prompt: str) -> None:
    warning = await run_file_operation(apply_followup, changes, response["delivery"], launch_prompt)
    if warning is not None:
        response.setdefault("warnings", []).append({"scope": "work-contract", "message": warning})
