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
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger(__name__)
_UPDATE_LOCK = threading.Lock()

RECORD_NAME = "work-contract.md"
_STARTUP_REQUEST = "startup-request.md"

_HEADER = (
    "# 担当の作業契約\n"
    "\n"
    "長期作業や圧縮後に目的を見返す。上位の目的と制約は全体作業契約を参照。\n"
    "サーバーは起動依頼と追送で明示した差分を記録する。担当は未反映の訂正だけを補う。\n"
)
_PURPOSE = "## 目的"
_COMPLETION = "## 完遂事項"
_CONSTRAINTS = "## 守る制約"
_UNCONFIRMED_HEADING = (
    "**配送結果が不明な変更（この追送を受け取っていれば3つの見出しの中へ反映してこの欄から消し、"
    "受け取っていなければ現行の依頼ではない）**"
)
_UNCONFIRMED = f"\n{_UNCONFIRMED_HEADING}\n\n"
_SOURCE = f"[`{_STARTUP_REQUEST}`]({_STARTUP_REQUEST})"
_INITIALIZE = f"{_SOURCE}を読む。短い単発は転記不要。長期化・依頼変更時はこの案内を目的に置き換え、残り2欄も記入する。"
_LEGACY_INITIALIZE = f"{_SOURCE}から着手時に一度だけ、この契約の3区分を記入する。"


def task_request(subagent_md_path: str, inputs: Mapping[str, str]) -> str:
    role = pathlib.PurePath(subagent_md_path).name.removesuffix(".subagent.md")
    return "\n".join([f"役割: {role}", "入力:", *named_input_lines(dict(inputs))])


def mark_contract_update(prompt: str) -> str:
    return f"{prompt}\n\n" + auto_message(
        "委譲元が作業契約の変更を添えており、サーバーが反映を試みますが反映できない場合があります。"
        "作業へ進む前に自分の作業契約を読み、目的・完遂事項・守る制約を今の依頼と比べて、"
        "違う箇所は目的も含めて自分で書き換えてください。反映済みの変更は重ねて書かないでください。",
        source="agents-server",
        kind="work-contract-update",
    )


def _path(session_id: str) -> pathlib.Path:
    return managed_temp.resolve_session_temp(session_id) / RECORD_NAME


def _write_request(path: pathlib.Path, request: str) -> None:
    request = request.strip()
    headings = [line for line in request.splitlines() if line.startswith("## ")]
    if headings != [_PURPOSE, _COMPLETION, _CONSTRAINTS] or not request.startswith(_PURPOSE + "\n"):
        atomic_write(path.with_name(_STARTUP_REQUEST), request + "\n")
        request = f"{_PURPOSE}\n\n{_INITIALIZE}\n\n{_COMPLETION}\n\n{_CONSTRAINTS}"
    atomic_write(path, f"{_HEADER}\n{request}\n")


def create(session_id: str, request: str) -> str | None:
    try:
        _write_request(_path(session_id), request)
    except (managed_temp.ManagedTempError, OSError) as error:
        _LOG.warning("委譲先の作業契約を作成できない: session_id=%s", session_id, exc_info=True)
        return f"委譲先の作業契約を作成できない（{type(error).__name__}: {error}）。担当は起動済みである。"
    return None


def inherit(predecessor_id: str, session_id: str) -> str | None:
    source = managed_temp.find_session_temp(predecessor_id)
    if source is None or not (source / RECORD_NAME).is_file():
        return None
    try:
        _copy_request(source / RECORD_NAME, _path(session_id))
    except (managed_temp.ManagedTempError, OSError) as error:
        _LOG.warning("前任の作業契約を引き継げない: %s -> %s", predecessor_id, session_id, exc_info=True)
        return f"前任の作業契約を後任へ引き継げない（{type(error).__name__}: {error}）。"
    return None


def _copy_request(source: pathlib.Path, destination: pathlib.Path) -> None:
    if (startup := source.with_name(_STARTUP_REQUEST)).is_file():
        atomic_write(destination.with_name(_STARTUP_REQUEST), startup.read_bytes())
    atomic_write(destination, source.read_bytes())


def _read_path(session_id: str, launch_prompt: str) -> pathlib.Path | None:
    if launch_prompt and (path := delegated_session.prompt_own_contract_path(launch_prompt, managed_temp.temp_root_path())):
        return path
    directory = managed_temp.find_session_temp(session_id)
    return directory / RECORD_NAME if directory is not None else None


def _prepare_launch(request: str | pathlib.Path) -> pathlib.Path:
    path = managed_temp.create_managed_temp("work-contract") / RECORD_NAME
    if isinstance(request, pathlib.Path):
        _copy_request(request, path)
    else:
        _write_request(path, request)
    return path


async def prepare_launch(prompt: str, request: str | pathlib.Path, warnings: list[dict[str, str]]) -> str:
    try:
        path = await run_file_operation(_prepare_launch, request)
    except (managed_temp.ManagedTempError, OSError) as error:
        _LOG.warning("委譲先の起動前に作業契約を用意できない", exc_info=True)
        warnings.append({"scope": "work-contract", "message": f"委譲先の作業契約を用意できない（{error}）。"})
        return delegated_session.split_own_contract_notice(prompt)[0]
    reading = (
        "依頼文が読取範囲を限っていても、着手前にこの記録と、記録が参照する起動依頼（`startup-request.md`）を読んでください。\n"
        if isinstance(request, pathlib.Path)
        else "この記録と、記録が参照する起動依頼（`startup-request.md`）は、起動の本文と同じ内容です。"
        "着手前には読まず、会話の圧縮後と再開時に、依頼文が読取範囲を限っていても読んでください。\n"
    )
    notice = auto_message(
        f"{delegated_session.OWN_CONTRACT_LINE_PREFIX}{path}\n{reading}"
        "短い単発なら転記不要です。長期化・依頼変更時は案内文を目的に置き換え、3区分を整えます。反映済みの差分は転記しません。"
        "成果物の編集先が限定されていても、この通知が示す1ファイルに限り更新できます。実行環境が書き込みを拒否した場合は書き込まないでください。",
        source="agents-server",
        kind=delegated_session.OWN_CONTRACT_KIND,
    )
    return prompt + "\n\n" + notice


async def prepare_handoff(prompt: str, predecessor_id: str, predecessor_prompt: str, warnings: list[dict[str, str]]) -> str:
    source = await run_file_operation(_read_path, predecessor_id, predecessor_prompt)
    if source is None or not source.is_file():
        return prompt
    return await prepare_launch(prompt, source, warnings)


def _edit_request(active: str, changes: Mapping[str, str], *, structured: bool = False) -> str:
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
    if not addition:
        return active
    if structured:
        tasks, heading, constraints = active.partition("\n" + _CONSTRAINTS)
        if not heading:
            raise ValueError(Check.MISTAKE.explain("守る制約の見出しが無い"))
        return f"{tasks.rstrip()}\n\n{addition}\n\n{heading.lstrip()}{constraints}"
    return f"{active.rstrip()}\n\n{addition}"


def _split_preamble_and_active(body: str) -> tuple[str, list[str], str]:
    lines = body.splitlines()
    required = (_PURPOSE, _COMPLETION, _CONSTRAINTS)
    positions: dict[str, list[int]] = {heading: [] for heading in required}
    for index, line in enumerate(lines):
        if line in positions:
            positions[line].append(index)
    if any(len(indices) != 1 for indices in positions.values()):
        raise ValueError(Check.MISTAKE.explain("現行の依頼を持つ作業契約ではない（3つの見出しが1つずつそろっていない）"))
    purpose_idx, completion_idx, constraints_idx = (positions[h][0] for h in required)
    if not (purpose_idx < completion_idx < constraints_idx):
        raise ValueError(Check.MISTAKE.explain("現行の依頼を持つ作業契約ではない（3つの見出しの順が不正）"))
    before_lines = lines[:purpose_idx]
    active = "\n".join(lines[purpose_idx + 1 :])
    pending: list[str] = []
    kept_before: list[str] = []
    i = 0
    while i < len(before_lines):
        if before_lines[i] == _UNCONFIRMED_HEADING:
            i += 1
            while i < len(before_lines) and before_lines[i] == "":
                i += 1
            while i < len(before_lines) and before_lines[i].startswith("- "):
                pending.append(before_lines[i])
                i += 1
            continue
        kept_before.append(before_lines[i])
        i += 1
    preamble = "\n".join(kept_before).rstrip("\n")
    return preamble, pending, active


def apply_followup(session_id: str, changes: Mapping[str, str], delivery: str, launch_prompt: str = "") -> str | None:
    if not changes or delivery not in {"steered", "queued", "reply_started", "reply_ambiguous"}:
        return None
    try:
        path = _read_path(session_id, launch_prompt)
        if path is None:
            raise ValueError("担当の一時領域が無い")
        with _UPDATE_LOCK:
            body = path.read_text(encoding="utf-8")
            preamble, pending, active = _split_preamble_and_active(body)
            entry = "- " + "、".join(f"{old!r} → {new!r}" for old, new in sorted(changes.items()))
            if delivery == "reply_ambiguous":
                if entry not in pending:
                    pending.append(entry)
            else:
                if active.startswith(("\n" + _INITIALIZE, "\n" + _LEGACY_INITIALIZE)):
                    startup = path.with_name(_STARTUP_REQUEST)
                    atomic_write(startup, _edit_request(startup.read_text(encoding="utf-8"), changes).strip() + "\n")
                else:
                    active = _edit_request(active, changes, structured=True)
                pending = [line for line in pending if line != entry]
            unresolved = f"{_UNCONFIRMED}" + "\n".join(pending) + "\n" if pending else ""
            prefix = f"{preamble}\n" if preamble else ""
            updated = f"{prefix}{unresolved}\n{_PURPOSE}\n{active.rstrip()}\n"
            if updated != body:
                atomic_write(path, updated)
    except (managed_temp.ManagedTempError, OSError, ValueError) as error:
        _LOG.warning("委譲先の作業契約を更新できない: session_id=%s", session_id, exc_info=True)
        return f"委譲先の作業契約を更新できない（{error}）。追送の配送結果はdeliveryを確認し、契約だけを更新する。"
    return None


async def record_followup(
    response: manager_types.Delivered, session_id: str, changes: Mapping[str, str], launch_prompt: str
) -> None:
    warning = await run_file_operation(apply_followup, session_id, changes, response["delivery"], launch_prompt)
    if warning is not None:
        response.setdefault("warnings", []).append({"scope": "work-contract", "message": warning})
