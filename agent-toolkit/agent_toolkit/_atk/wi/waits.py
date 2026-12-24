"""冷却期限の2つの形（既知の時刻と再確認）を扱う。

冷却期限は「決まった時刻まで待つ」手段で、期限の時刻をエージェントが選ばない。
既知の時刻は根拠（`cooldown_reason`）と一緒に、時刻の分からない外部の出来事は再確認（`cooldown_recheck`）として
ツールが`RECHECK_INTERVAL_HOURS`後の期限と待ち直した回数を書く。どちらも期限が来れば通常の候補に戻る。
`frontmatter.serialize_frontmatter`が、期限のない保存で根拠と回数を除く。
pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import pathlib
import re
from collections.abc import Mapping, MutableMapping

from agent_toolkit._atk.wi.constants import (
    DEFERRAL_LIMIT,
    OBSERVATION_KEY,
    RECHECK_INTERVAL_HOURS,
    RECHECK_PROCEDURE_HEADING,
    WI_ACTIVE_STATES,
    WI_COOLDOWN_COUNT_KEY,
    WI_COOLDOWN_REASON_KEY,
    WI_COOLDOWN_RECHECK_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_TYPE_AWI,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check

COOLDOWN_REASON_NEXT_ACTION = (
    "--cooldown-reasonに、期限の時刻の根拠を1行で渡す"
    "（例: 利用枠の回復時刻が12-10 09:00と画面に出ている）。"
    "時刻の分からない外部の出来事（上流の版の公開など）を待つ時は、期限の代わりに--recheckを指定する。"
    "作業で解ける条件は担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
    "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある"
)

_RECHECK_HEADING = re.compile(rf"^## {re.escape(RECHECK_PROCEDURE_HEADING)}\s*$", re.MULTILINE)


def normalize_reason(value: str | None, *, option: str) -> str | None:
    """1行の自由文を前後の空白を除いて返す。`None`はそのまま返し、空・改行入りは拒否する。  pyfltr: allow-comment"""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise WebInputError(Check.MISTAKE.explain(f"{option}が空です"), next_action=f"{option}へ空でない1行の文を渡す")
    if "\n" in stripped or "\r" in stripped:
        raise WebInputError(
            Check.MISTAKE.explain(f"{option}に改行が含まれています"), next_action=f"{option}へ改行を含まない1行の文を渡す"
        )
    return stripped


def require_cooldown_reason(reason: str | None, *, deadline_option: str) -> str:
    """既知の時刻の期限で根拠を必須にし、正規化した根拠を返す。  pyfltr: allow-comment"""
    if reason is None or not reason.strip():
        raise WebInputError(
            Check.MISTAKE.explain(f"{deadline_option}には期限の時刻の根拠（--cooldown-reason）が必要です"),
            next_action=COOLDOWN_REASON_NEXT_ACTION,
        )
    normalized = normalize_reason(reason, option="--cooldown-reason")
    assert normalized is not None
    return normalized


def reject_reason_without_deadline(reason: str | None, *, deadline_option: str) -> None:
    if reason is not None:
        raise WebInputError(
            Check.MISTAKE.explain(f"--cooldown-reasonは{deadline_option}で期限を付ける時だけ指定できます"),
            next_action=f"期限を付けるなら{deadline_option}を一緒に指定し、付けないなら--cooldown-reasonを外して再実行する",
        )


def validate_cooldown_options(until: str | None, reason: str | None, recheck: bool, *, deadline_option: str) -> str | None:
    """期限の指定の組み合わせを検査し、既知の時刻の根拠を正規化して返す。  pyfltr: allow-comment"""
    if recheck and until:
        raise WebInputError(
            Check.MISTAKE.explain(f"--recheckと{deadline_option}は同時に指定できません"),
            next_action=f"時刻が分かっていれば{deadline_option}と--cooldown-reasonを、分からなければ--recheckだけを指定する",
        )
    if recheck:
        reject_reason_without_deadline(reason, deadline_option=deadline_option)
        return None
    if until:
        return require_cooldown_reason(reason, deadline_option=deadline_option)
    reject_reason_without_deadline(reason, deadline_option=deadline_option)
    return None


def require_recheck_procedure(body: str, name: str) -> None:
    if _RECHECK_HEADING.search(body) is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"--recheckを付ける項目は本文に`## {RECHECK_PROCEDURE_HEADING}`の見出しが必要です: {name}"),
            next_action=(
                f"待つ条件を確かめるコマンドか手順を書いた`## {RECHECK_PROCEDURE_HEADING}`の節を"
                "`atk wi edit <ファイル名> --append --body-file <原稿>`で追記してから再実行する"
            ),
        )


def recheck_count(data: MutableMapping[str, object]) -> int:
    value = data.get(WI_COOLDOWN_RECHECK_KEY)
    try:
        return max(int(str(value)), 0) if value is not None else 0
    except ValueError:
        return 0


def set_known_deadline(data: MutableMapping[str, object], until: str, reason: str) -> None:
    """既知の時刻の期限と根拠を書く。期限と根拠が隣り合うよう、既存の位置から外して末尾へ並べる。  pyfltr: allow-comment"""
    for key in ("cooldown_until", WI_COOLDOWN_REASON_KEY, WI_COOLDOWN_RECHECK_KEY):
        data.pop(key, None)
    data["cooldown_until"] = until
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    data[WI_COOLDOWN_REASON_KEY] = reason


def set_recheck(data: MutableMapping[str, object], body: str, name: str, now: datetime.datetime) -> None:
    """再確認の期限（ツールが決めた間隔の後）と、待ち直した回数を書く。  pyfltr: allow-comment"""
    require_recheck_procedure(body, name)
    count = recheck_count(data) + 1
    for key in ("cooldown_until", WI_COOLDOWN_REASON_KEY, WI_COOLDOWN_RECHECK_KEY):
        data.pop(key, None)
    deadline = now.astimezone(datetime.UTC).replace(microsecond=0) + datetime.timedelta(hours=RECHECK_INTERVAL_HOURS)
    data["cooldown_until"] = deadline.isoformat()
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    data[WI_COOLDOWN_RECHECK_KEY] = str(count)


def clear_deadline(data: MutableMapping[str, object]) -> None:
    for key in ("cooldown_until", WI_COOLDOWN_REASON_KEY, WI_COOLDOWN_RECHECK_KEY):
        data.pop(key, None)


def deferral_count(data: Mapping[str, object]) -> int:
    value = data.get(WI_COOLDOWN_COUNT_KEY)
    try:
        return max(int(str(value)), 0) if value is not None else 0
    except ValueError:
        return 0


def count_deferral(data: MutableMapping[str, object], name: str) -> None:
    """着手した項目を既知の時刻の期限付きで戻す見送りを1回数え、上限を超える見送りは保存前に拒否する。

    観測と追記を足して期限を付け直すだけの見送りが、修正の入らないまま繰り返されるのを止める。
    `--recheck`、着手前の項目への期限、依存は数えない。  pyfltr: allow-comment
    """
    count = deferral_count(data)
    if count >= DEFERRAL_LIMIT:
        raise WebInputError(
            Check.MISTAKE.explain(f"{name}は既に{count}回見送られており、{count + 1}回目の見送りは受け付けない"),
            next_action=(
                "次のどれかで決着させる。"
                "(1) できた分を`atk wi adopt`で採用し、残りは具体的な修正案を持つ小さなAWIへ切り出す。"
                "(2) `atk wi reject`で不採用にする。"
                "(3) ユーザーの判断が要るなら事前承認型のUWIを起こし、`atk wi set-dependencies`でその依存にする。"
                "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある"
            ),
        )
    data[WI_COOLDOWN_COUNT_KEY] = str(count + 1)


def reset_deferrals(data: MutableMapping[str, object]) -> None:
    data.pop(WI_COOLDOWN_COUNT_KEY, None)


def basis_line(data: Mapping[str, object]) -> str | None:
    """保存結果の表示で、期限の根拠か再確認の回数を1行で返す。期限がなければNone。  pyfltr: allow-comment"""
    if data.get("cooldown_until") is None:
        return None
    recheck = data.get(WI_COOLDOWN_RECHECK_KEY)
    if recheck is not None:
        return f"cooldown_recheck: {recheck}（時刻の分からない出来事の再確認待ち。数値は待ち直した回数）"
    return f"cooldown_reason: {data.get(WI_COOLDOWN_REASON_KEY) or '未記録'}"


def flag_missing_next_step(data: MutableMapping[str, object], private_notes: pathlib.Path, now: datetime.datetime) -> None:
    """次の一手を渡さずに処理中から戻すAWIへ印を付ける。  pyfltr: allow-comment

    前の回の次の一手、済んだ依存、過ぎた期限はfrontmatterに残るが、今回の続きを示さないため数えない。
    """
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    if normalized_wi_type(data.get("type")) != WI_TYPE_AWI or has_merge_branch(data) or data.get(OBSERVATION_KEY):
        return
    deadline = display_time.parse_aware(data.get("cooldown_until"))
    if deadline is not None and deadline > now.astimezone():
        return
    dependencies = data.get("depends_on")
    if isinstance(dependencies, list) and any(_is_open(private_notes, str(name)) for name in dependencies):
        return
    data[WI_NEXT_STEP_MISSING_KEY] = True


def _is_open(private_notes: pathlib.Path, name: str) -> bool:
    path = entry_path(private_notes, name)
    return path.is_file() and entry_state_of(path) in WI_ACTIVE_STATES
