"""冷却期限の解除の契機と、保留の記録を扱う。

冷却期限は時間の経過か外部の出来事で解ける待ちにだけ使い、付ける時に解ける契機を記録させる。
保留は、保留した主体と時刻（と任意の理由）を残し、主体が終わった保留を定期の見直しで見分けられるようにする。
どちらも`frontmatter.serialize_frontmatter`が、期限の無い保存とhold以外の保存で除く。
pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import os
from collections.abc import Mapping

from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import delegated_session
lazy from agent_toolkit._atk.wi import lease as _lease

COOLDOWN_REASON_NEXT_ACTION = (
    "--cooldown-reasonに、待ちが解ける出来事と日付の根拠を1行で渡す"
    "（例: 上流の修正版の公開を待つ。公開予定が12-10と告知されている）。"
    "冷却期限は時間の経過か外部の出来事で解ける待ちにだけ使う。"
    "競合・追随・修正のように作業で解ける条件は、担当を割り当てるか`atk wi set-dependencies`で依存を付ける"
)


def normalize_reason(value: str | None, *, option: str) -> str | None:
    """1行の自由文を前後の空白を除いて返す。`None`はそのまま返し、空・改行入りは拒否する。  pyfltr: allow-comment"""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise WebInputError(f"{option}が空です", next_action=f"{option}へ空でない1行の文を渡す")
    if "\n" in stripped or "\r" in stripped:
        raise WebInputError(f"{option}に改行が含まれています", next_action=f"{option}へ改行を含まない1行の文を渡す")
    return stripped


def require_cooldown_reason(reason: str | None, *, deadline_option: str) -> str:
    """期限を付ける操作で契機を必須にし、正規化した契機を返す。  pyfltr: allow-comment"""
    if reason is None or not reason.strip():
        raise WebInputError(
            f"{deadline_option}には解除の契機（--cooldown-reason）が必要です",
            next_action=COOLDOWN_REASON_NEXT_ACTION,
        )
    normalized = normalize_reason(reason, option="--cooldown-reason")
    assert normalized is not None
    return normalized


def reject_reason_without_deadline(reason: str | None, *, deadline_option: str) -> None:
    if reason is not None:
        raise WebInputError(
            f"--cooldown-reasonは{deadline_option}で期限を付ける時だけ指定できます",
            next_action=f"期限を付けるなら{deadline_option}を一緒に指定し、付けないなら--cooldown-reasonを外して再実行する",
        )


def hold_record(now: datetime.datetime, reason: str | None = None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """保留した時点の主体・時刻・理由をfrontmatterへ書く形で返す。  pyfltr: allow-comment"""
    environment = os.environ if environ is None else environ
    session = delegated_session.current_conversation_session_id(environment)
    owner = delegated_session.owner_session_id(environment)
    return {
        "host": _lease.host_name(),
        **({"session": session} if session else {}),
        **({"owner": owner} if owner else {}),
        "at": now.astimezone(datetime.UTC).replace(microsecond=0).isoformat(),
        **({"reason": reason} if reason else {}),
    }


def describe_hold(value: object) -> dict[str, str] | None:
    """保存済みの保留の記録から、文字列の値だけを取り出す。記録が無い・形が違う時は`None`。  pyfltr: allow-comment"""
    if not isinstance(value, Mapping):
        return None
    described = {str(key): item for key, item in value.items() if isinstance(item, str) and item}
    return described or None
