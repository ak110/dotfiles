"""是正を受けたturnの報告に、種類の語と要旨で始まる`再発防止:`の行がなければ、止めずに警告する。  pyfltr: allow-comment

是正の判定は`correction_evidence`の直近のturnと分類の行の読み方を共有し、記録を読めないときは警告しない。
言い回しによる見送りの検知（`norm_excuse_gate`）とは別に、行の有無と、`被覆`・`引き継ぎ`の要旨に所在の形があるかを見る。
所在の判定はAWIの保存時の検査と同じ`prevention_kinds.states_summary`を使い、所在の実在と要旨の妥当性は判定しない。

委譲先での実行可否: ユーザーが直接読むメインの最終応答と`send_to_user`の送達本文だけを判定し、
サブエージェント、委譲先、同じ記録を持たないCodexは対象外とする。
"""

import re
from collections.abc import Iterable

from agent_toolkit._common.completion_exit import delivered_messages
from agent_toolkit._common.correction_evidence import classified, unquoted_lines
from agent_toolkit._common.prevention_kinds import KINDS_GUIDANCE, states_summary
from agent_toolkit._hooks.agent_id import is_main_agent_context
from agent_toolkit._hooks.stop_session import parse_stop_session
from agent_toolkit._hooks.transcript_scan import read_correction_turn
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import resolve_notice, warning_formatter
lazy from agent_toolkit._hooks.notice_render import correction_prevention

_SOURCE = "correction_prevention_advisor"
_CAUSE = "correction_prevention"
_LABEL = re.compile(r"^\s*(?:[-*+][ \t]+|[0-9]+[.)][ \t]+)?[*_]*再発防止[*_]*[ \t]*[:：]")


def has_prevention_line(text: str) -> bool:
    """種類の語ごとに要旨が続く`再発防止:`の行が引用の外にあるかを返す。 pyfltr: allow-comment"""
    return any(
        (label := _LABEL.match(line)) is not None and states_summary(line[label.end() :]) for line in unquoted_lines(text)
    )


def _report_texts(final: str, entries: list[dict]) -> Iterable[str]:
    yield final
    for _, _, text in delivered_messages(entries):
        yield text


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    final = payload.get("last_assistant_message")
    path = payload.get("transcript_path")
    if (
        not session_id
        or payload.get("stop_hook_active") is True
        or not is_main_agent_context(payload)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not isinstance(final, str)
        or not isinstance(path, str)
        or not path
    ):
        return "approve", ""
    current = read_correction_turn(path)
    if current is None or not current[2]:
        return "approve", ""
    _, entries, human_id = current
    if not classified(entries) or any(has_prevention_line(text) for text in _report_texts(final, entries)):
        resolve_notice(session_id, _SOURCE, _CAUSE)
        return "approve", ""
    warning = warning_formatter(_SOURCE)(
        correction_prevention(kinds_guidance=KINDS_GUIDANCE),
        cause=_CAUSE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )
    return ("notify", warning) if warning else ("approve", "")
