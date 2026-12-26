from agent_toolkit._atk import outcome
from agent_toolkit._common.claude_turn import human_prompt_text
from agent_toolkit._common.correction_evidence import classified, message_blocks
from agent_toolkit._common.record_rows import is_sidechain
from agent_toolkit._common.session_record_paths import find_claude_records
from agent_toolkit._common.transcript import read_transcript_entries
from agent_toolkit._plan.structure import CAUSE_RECORD_REQUIRED_LABELS, cause_record_lines


def _record_written(entries: list[dict]) -> bool:
    pending: set[str] = set()
    for _, entry, block in message_blocks(entries):
        if entry.get("type") == "assistant" and block.get("type") == "tool_use":
            args = block.get("input")
            if not isinstance(args, dict) or not isinstance(identifier := block.get("id"), str):
                continue
            name = str(block.get("name"))
            key = {"Write": "content", "Edit": "new_string", "MultiEdit": "new_string", "Bash": "command"}.get(name)
            edits = args.get("edits") if name == "MultiEdit" else [args]
            for edit in edits if key and isinstance(edits, list) else []:
                text = edit.get(key) if isinstance(edit, dict) else None
                if not isinstance(text, str) or "再発防止" not in text:
                    continue
                labels = {line.label for line in cause_record_lines(text) if line.text}
                if labels >= CAUSE_RECORD_REQUIRED_LABELS.keys():
                    pending.add(identifier)
        elif (
            entry.get("type") == "user"
            and block.get("type") == "tool_result"
            and block.get("tool_use_id") in pending
            and not block.get("is_error")
        ):
            return True
    return False


def _needs_analysis(entries: list[dict]) -> bool:
    start = None
    correction = None
    for index, entry in enumerate(entries):
        if human_prompt_text(entry) is not None:
            start = index
        elif (
            start is not None
            and entry.get("type") == "user"
            and any(
                block.get("type") == "tool_result"
                and block.get("content") == "Launching skill: agent-basics:bugfix"
                and not block.get("is_error")
                for _, _, block in message_blocks([entry])
            )
            and classified(entries[start:index], explicit=True)
        ):
            correction = start
    return correction is not None and not _record_written(entries[correction:])


def warn_missing_analysis(session_id: str | None, filenames: list[str]) -> None:
    if not session_id or not filenames:
        return
    try:
        records = find_claude_records(session_id)
        if len(records) != 1:
            return
        entries = [row for row in read_transcript_entries(str(records[0])) if not is_sidechain(row)]
        if not _needs_analysis(entries):
            return
    except OSError, ValueError, TypeError, RecursionError:
        return
    outcome.report_warning(
        f"是正の後に原因分析のないAWIを保存した: {'、'.join(filenames)}",
        next_action=(
            "是正に関わるなら、同じ会話で調べられる原因を調べて`atk wi edit`で`## 原因分析`を足す。"
            "調べられなければ、独立別件として理由、確定事実、仮説、残る問いを書く"
        ),
        to_stderr=False,
        source="wi-add-missing-cause-after-correction",
    )
