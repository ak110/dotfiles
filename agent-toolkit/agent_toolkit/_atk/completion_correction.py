import json
import pathlib
import re

from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.managed_temp.paths import contained_target
from agent_toolkit._common.correction_evidence import CLAUDE_ORIGIN, classified, latest_turn, source_lines_match
from agent_toolkit._common.delegated_session import RECORD_NAME
from agent_toolkit._common.markdown_headings import h2_section_bodies, without_literal_blocks
from agent_toolkit._common.session_state import state_path, update_state
from agent_toolkit._common.storage_locations import UserStorageRefused

HOLD_REASON = "今回のユーザー発話に結び付く未処理の是正が作業契約に残っているため、この完了操作を一度止めた。"
HOLD_NEXT_ACTION = (
    "同じ発話ではこの遮断を繰り返しません。操作が通っても是正済みにはなりません。"
    "是正なら`agent-basics:bugfix`で原因と再発防止を確かめ、是正でなければ直近の発話の正しい`分類:`を明示してください。"
    "処置または誤分類を確認したら、作業契約の「完遂事項」から該当する「未処理の是正」の行を消してください。"
)
# `agent-toolkit:work-contract/SKILL.md`「記録する内容」が定める完遂事項の行。  pyfltr: allow-comment
_UNRESOLVED_CORRECTION = re.compile(r"^\s*[-*+]\s+未処理の是正[:：]\s*(.*\S)\s*$")
_RECORD_REFERENCE = re.compile(r"（([^（）]+)）$")
_ORIGIN_LINE = re.compile(r"^ {0,3}(?:[-*+] )?出所[:：][ \t]*(.*?)\s*$")
_RECORD_BYTES = 256 * 1024
_CORRECTION_HOLD_KEY = "completion_correction_holds"


def unresolved_corrections(path: pathlib.Path | None) -> list[str]:
    return outstanding_items(path, _UNRESOLVED_CORRECTION)


def outstanding_items(path: pathlib.Path | None, marker: re.Pattern[str]) -> list[str]:
    """作業契約の「完遂事項」に残る指定の行の内容を返す。読めない契約は空とする。  pyfltr: allow-comment"""
    try:
        body = path.read_text(encoding="utf-8") if path is not None and path.is_file() else ""
    except OSError, UnicodeError:
        return []
    return [
        match[1]
        for heading, lines in h2_section_bodies(body)
        if heading == "完遂事項"
        for line in without_literal_blocks("\n".join(lines)).splitlines()
        if (match := marker.fullmatch(line))
    ]


def _record_origin(directory: pathlib.Path, row: str) -> re.Match[str] | None:
    if not (reference := _RECORD_REFERENCE.search(row)):
        return None
    path = pathlib.Path(reference[1].strip().removeprefix("`").removesuffix("`"))
    if not path.is_absolute() or path.suffix.lower() != ".md":
        return None
    try:
        path = contained_target(path)
        if not path.is_relative_to(directory) or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(_RECORD_BYTES + 1)
        if len(raw) > _RECORD_BYTES:
            return None
        visible = without_literal_blocks(raw.decode("utf-8"), exclude_html=False, exclude_html_quotes=True)
    except OSError, ValueError, ManagedTempError:
        return None
    origins = [match[1] for line in visible.splitlines() if (match := _ORIGIN_LINE.fullmatch(line))]
    return CLAUDE_ORIGIN.fullmatch(origins[0].removeprefix("`").removesuffix("`")) if len(origins) == 1 else None


def claim_unresolved_correction_hold(session_id: str, transcript_path: object) -> bool:
    """今回の発話への未処理行を確認できる間だけ、完了操作の初回を確保する。  pyfltr: allow-comment"""
    if not session_id or not isinstance(transcript_path, str) or not transcript_path:
        return False
    try:
        directory = find_session_temp(session_id)
    except ManagedTempError, UserStorageRefused, OSError:
        return False
    if directory is None:
        return False
    rows = unresolved_corrections(directory / RECORD_NAME)
    if not rows or (turn := latest_turn(transcript_path)) is None:
        return False
    _, entries, human_id = turn
    if not human_id or not classified(entries, explicit=True):
        return False
    if not any(
        (match := _record_origin(directory, row))
        and match[1] == session_id
        and source_lines_match(transcript_path, human_id, {int(match[2])}) is True
        for row in rows
    ):
        return False

    def remember(state: dict) -> dict | None:
        try:
            stored = json.loads(state_path(session_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            stored = {}
        except OSError, ValueError, RecursionError:
            return None
        if not isinstance(stored, dict):
            return None
        seen = state.get(_CORRECTION_HOLD_KEY, [])
        if not isinstance(seen, list) or any(not isinstance(item, str) for item in seen) or human_id in seen:
            return None
        return {**state, _CORRECTION_HOLD_KEY: [*seen, human_id]}

    return update_state(session_id, remember)
