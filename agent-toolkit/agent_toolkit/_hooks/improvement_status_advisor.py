"""報告の送達の前後に、改善点の報告の書式を案内し、未調査を理由にした`不要`へ再確認を促す。  pyfltr: allow-comment

改善点の報告（`agent-toolkit:report-to-user/SKILL.md`「作業中の改善点の報告」）は、処置とAWI化を決める前に担当・処置を決める最小調査を求める。
原因を調べていないことを見送りの理由にした報告は、その調査を省いたまま処置不要と判断している。
判定は報告行の語句の一致だけで行い、意味は推定しない。誤検出があり得るため遮断せず通知する。
報告行の抽出は`runtime_inserted`（`improvement_report_items`）を使い、コード例と引用を報告から除く。
未調査の理由の判定は`send_to_user`の送達後にも行う（`hooks/send_to_user.tsx`の`UNINVESTIGATED_REASON`）。
判定語を変える場合は両方を合わせる。
書式の案内は送達前の`send_to_user_preflight`の原稿照会と、送達後の`send_to_user`の結果やStopで出す。
Stopの通知は、同じターンで一度継続した後（`stop_hook_active`が真）には繰り返さない。

委譲先での実行可否: 委譲先は改善点と逸脱を委譲元へ返却し、委譲元が処置とAWI化を判断するため判定しない。
"""

import json
import re

from agent_toolkit._common import runtime_inserted
from agent_toolkit._hooks.agent_id import is_main_agent_context
from agent_toolkit._hooks.notice import _WARN_TAG, set_warning_session_id
from agent_toolkit._hooks.notice import formatter as _notice_formatter
from agent_toolkit._hooks.notice_render import (
    improvement_category,
    improvement_deferral,
    improvement_missing_status,
    improvement_uninvestigated,
)

_HOOK_ID = "improvement_status_advisor"
_notice = _notice_formatter(_HOOK_ID, default_tag=_WARN_TAG)

# `不要`の理由の先頭に置く区分名。
# 区分は`agent-toolkit:report-to-user/SKILL.md`「進捗報告」とそろえる。
_UNNEEDED_CATEGORIES = ("非欠陥", "処置済み", "被覆", "所有範囲外", "見送り")
_UNNEEDED_STATUS = re.compile(r"AWI化ステータス:\s*不要[ \t]*")
_CATEGORY_STATUS = re.compile(r"AWI化ステータス:\s*(不要|予定)[ \t]*")
_DEFERRAL_FIELDS = ("作り込み側の候補", "見逃し側の候補", "比較結論")
_DEFERRAL_FIELD = re.compile(r"(作り込み側の候補|見逃し側の候補|比較結論)\s*[:：]\s*([^;；\n]*)")


UNINVESTIGATED_REASON = re.compile(
    r"^(?:原因(?:が|は)?(?:まだ)?(?:未調査|未確定|未特定|不明)|原因を(?:まだ)?(?:調べて|調査して|特定して)いない|未調査(?![をにと]))"
    r"(?!(?:だ|です)?(?:が|けれど|けど)|ながら|ものの|でも)"
)


def uninvestigated_unneeded_reasons(text: str) -> list[str]:
    found: list[str] = []
    for line in runtime_inserted.improvement_report_items(text):
        for matched in _UNNEEDED_STATUS.finditer(line):
            reason = line[matched.end() :]
            category = next((name for name in _UNNEEDED_CATEGORIES if reason.startswith(name)), "")
            reason = reason[len(category) :].lstrip(" \t、,")
            if UNINVESTIGATED_REASON.match(reason):
                found.append(line)
                break
    return found


def _format_notice(lines: list[str]) -> str:
    missing = [line for line in lines if "AWI化ステータス:" not in line]
    status_notice = (
        _notice(improvement_missing_status(lines=missing), removable_cause=True, subject="\n".join(missing)) if missing else ""
    )
    return "\n\n".join(filter(None, (status_notice, _category_notice(lines))))


def _category_notice(lines: list[str]) -> str:
    categories = {"不要": _UNNEEDED_CATEGORIES, "予定": ("判断待ち", "認可待ち", "入力待ち", "書込競合")}
    for line in lines:
        for matched in _CATEGORY_STATUS.finditer(line):
            if not line[matched.end() :].startswith(categories[matched.group(1)]):
                return _notice(
                    improvement_category(status=matched.group(1), categories=categories[matched.group(1)]),
                    removable_cause=True,
                    subject=line,
                )
            if line[matched.end() :].startswith("見送り") and matched.group(1) == "不要":
                report = line[matched.end() :].split("AWI化ステータス:", 1)[0]
                values = {name: value.strip(" \t。）」)") for name, value in _DEFERRAL_FIELD.findall(report)}
                missing_fields = [name for name in _DEFERRAL_FIELDS if not values.get(name)]
                if missing_fields:
                    return _notice(
                        improvement_deferral(missing_fields=missing_fields),
                        removable_cause=True,
                        subject=line,
                    )
    return ""


def format_guidance_notice(payload: object) -> str:
    if not isinstance(payload, dict) or not is_main_agent_context(payload):
        return ""
    text = payload.get("last_assistant_message")
    session_id = payload.get("session_id")
    if not isinstance(text, str) or not isinstance(session_id, str) or not session_id:
        return ""
    improvements = runtime_inserted.improvement_report_items(text)
    if not improvements:
        return ""
    set_warning_session_id(session_id)
    return _format_notice(improvements)


def evaluate(payload_text: str) -> tuple[str, str]:
    """Claude Codeメインの直接応答に該当する報告行があれば、非遮断の通知を返す。"""
    try:
        payload = json.loads(payload_text)
    except ValueError, TypeError:
        return "", ""
    if not isinstance(payload, dict) or payload.get("stop_hook_active") is True or not is_main_agent_context(payload):
        return "", ""
    text = payload.get("last_assistant_message")
    if not isinstance(text, str):
        return "", ""
    lines = uninvestigated_unneeded_reasons(text)
    guidance = format_guidance_notice(payload)
    if not lines:
        return ("notify", guidance) if guidance else ("", "")
    session_id = payload.get("session_id")
    set_warning_session_id(session_id if isinstance(session_id, str) else "")
    reason_notice = _notice(
        improvement_uninvestigated(lines=lines),
        removable_cause=True,
        subject="\n".join(lines),
    )
    return "notify", "\n\n".join(filter(None, (guidance, reason_notice)))


def main(payload_text: str) -> int:
    payload = json.loads(payload_text)
    notice = format_guidance_notice(payload)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": notice}}, ensure_ascii=False))
    return 0
