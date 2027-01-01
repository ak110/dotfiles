"""WIの共通処理のモジュール（`sync.py`・`entries.py`など）と`uwi_scan.py`の双方が本モジュールをインポートする。
両者は依存関係を持つため、状態集合をどちらかへ置くと循環インポートになる。 pyfltr: allow-comment(判断の理由)
"""

import pathlib
import typing

from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.wi_layout import (
    WI_TYPE_AWI as WI_TYPE_AWI,
)
from agent_toolkit._common.wi_layout import (
    WI_TYPE_UWI as WI_TYPE_UWI,
)
from agent_toolkit._common.wi_layout import (
    WI_TYPES as WI_TYPES,
)
from agent_toolkit._common.wi_layout import (
    normalized_wi_type as normalized_wi_type,
)

WI_PRIORITY_KEY = "priority"
UNDECIDED_REPO = "undecided.invalid/atk/undecided"
"""行き先を決めていないAWIの`target_repo`。

値を省くか新しいキーで表すと、更新前の`atk`が壊れたWIとして扱い、ほかのWIの処理を止める。
登録されることのない名前（`.invalid`はRFC 2606の予約）にすると、更新前のバージョンでも登録のないリポジトリ宛てとして一覧に残る。
pyfltr: allow-comment(判断の理由)
"""
WI_LEGACY_LOW_KEY = "when_idle"
type Priority = typing.Literal["high", "normal", "low"]
WI_PRIORITIES: tuple[Priority, ...] = ("high", "normal", "low")

WI_KINDS = ("feature", "bug")

PERIODIC_FOLLOWUP_SOURCE = "periodic-followup"
DEPENDENCY_UPDATE_SOURCE = "dependency-update"
SURPLUS_SOURCE = "surplus-improvement"

HISTORY_NAME = "history.md"


def priority_of(data: typing.Mapping[str, object], kind: str | None = WI_TYPE_AWI) -> Priority:
    value = data.get(WI_PRIORITY_KEY)
    return next((item for item in WI_PRIORITIES if kind == WI_TYPE_AWI and item == value), "normal")


def priority_field(data: typing.Mapping[str, object], kind: str | None) -> dict[str, Priority]:
    value = priority_of(data, kind)
    return {} if value == "normal" else {WI_PRIORITY_KEY: value}


PROCESS_WI_GOAL_BODY = "`agent-toolkit:process-wi`を完遂してください。"

PROCESS_LOOP_GOAL_BODY = (
    "このセッションが統括として担当するagent-toolkit:process-wi all-reposの工程を完遂する"
    "（正当な先送りを結果へ記録した終了を含み、終了後に常駐が行う検収は含まない）"
)
"""`session_evidence_candidates_users.py`と`weekly_metrics.py`が過去のセッション記録から従来の起動方式のオーケストレータ
ーを判別するために残すので、本文は変えない。 pyfltr: allow-comment(連動先)
"""

PARTIAL_INTEGRATION_HEADING = "途中成果の統合記録"

WI_STATE_INBOX = "inbox"

WI_STATE_PROCESSING = "processing"

WI_MERGE_KEYS = frozenset({"merge_branch", "merge_local_verification", "merge_ci_workflow"})

WI_REWORK_KEY = "rework"

WI_OBSERVES_KEY = "observes"

WI_OBSERVES_BRANCH_KEY = "observes_branch"

WI_OBSERVED_BY_KEY = "observed_by"

WI_OWNER_KEY = "owner"

WI_LEASE_KEY = "lease"

WI_COOLDOWN_REASON_KEY = "cooldown_reason"

WI_COOLDOWN_RECHECK_KEY = "cooldown_recheck"

WI_UPSTREAM_RELEASES_KEY = "upstream_releases"

WI_COOLDOWN_COUNT_KEY = "cooldown_count"

WI_NEXT_STEP_KEY = "next_step"
WI_NEXT_STEP_MISSING_KEY = "next_step_missing"

DEFERRAL_LIMIT = 2

RECHECK_INTERVAL_HOURS = 24

RELEASE_WAIT_DAYS = 30

RECHECK_PROCEDURE_HEADING = "再確認の手順"

WI_STATE_HOLD = "hold"

WI_STATE_ADOPTED = "adopted"

WI_STATE_REJECTED = "rejected"

WI_STATES = (
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_HOLD,
    WI_STATE_ADOPTED,
    WI_STATE_REJECTED,
)

WI_ACTIVE_STATES = (WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD)

WI_CLOSED_STATES = (WI_STATE_ADOPTED, WI_STATE_REJECTED)

WI_EDITABLE_STATES = (WI_STATE_HOLD, WI_STATE_PROCESSING, WI_STATE_INBOX)

WI_PROCESSABLE_STATES = (WI_STATE_INBOX, WI_STATE_PROCESSING)

WI_AGENT_REMOVABLE_STATES = (WI_STATE_INBOX, WI_STATE_HOLD)

WI_USER_REMOVABLE_STATES = (
    WI_STATE_PROCESSING,
    WI_STATE_INBOX,
    WI_STATE_HOLD,
    WI_STATE_ADOPTED,
    WI_STATE_REJECTED,
)

TRANSITION_EXPLICIT_STATES = {
    "start-processing": (WI_STATE_HOLD,),
    "return-to-inbox": (WI_STATE_REJECTED, WI_STATE_ADOPTED),
    "hold": (WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_STATE_ADOPTED),
    "adopt": (WI_STATE_HOLD,),
    "reject": (WI_STATE_INBOX, WI_STATE_HOLD),
    "remove": (
        WI_STATE_INBOX,
        WI_STATE_PROCESSING,
        WI_STATE_HOLD,
        WI_STATE_ADOPTED,
        WI_STATE_REJECTED,
    ),
}

BULK_SOURCE_STATES = {
    "start-processing": (WI_STATE_INBOX, WI_STATE_HOLD),
    "hold": (WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_STATE_ADOPTED),
    "unhold": (WI_STATE_HOLD,),
    "return-to-inbox": (WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_STATE_ADOPTED),
    "adopt": (WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD),
    "reject": (WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD),
    "remove": WI_USER_REMOVABLE_STATES,
}
"""操作ごとの遷移元状態集合。`--all`の候補はこの集合に属する項目だけとする。

`adopt`・`reject`が探索する状態もこの集合から導く。別々に列挙すると、状態の追加が片方にだけ反映されるためである。

各値は、個別指定時の暗黙解決が探索する状態と`TRANSITION_EXPLICIT_STATES`が受理する状態の和集合のうち、一括で扱う状態である。
`start-processing`の個別指定は`inbox`・`processing`を暗黙に探し、`hold`は明示の`state`でだけ受理する。
`remove`と`start-processing`は呼出主体で値が変わるため、本表は非エージェント環境の値を持ち、
エージェント環境の値（ユーザーの指示の指定がある`start-processing`は本表と同じ）は`bulk_source_states`が返す。
pyfltr: allow-comment(判断の理由)
"""

BULK_ACTION_LABELS = {
    "start-processing": "処理開始",
    "hold": "保留",
    "unhold": "保留解除",
    "return-to-inbox": "差し戻し",
    "adopt": "採用",
    "reject": "不採用",
    "remove": "削除",
}


def bulk_source_states(action: str, *, actor_is_agent: bool, user_instruction: bool = False) -> tuple[str, ...]:
    if action == "remove":
        return WI_AGENT_REMOVABLE_STATES if actor_is_agent else WI_USER_REMOVABLE_STATES
    if action == "start-processing" and actor_is_agent and not user_instruction:
        return tuple(state for state in BULK_SOURCE_STATES[action] if state != WI_STATE_HOLD)
    return BULK_SOURCE_STATES[action]


DETAILED_KEY = "detailed"


def is_detailed(data: typing.Mapping[str, object]) -> bool:
    return data.get(DETAILED_KEY) in (True, "true")


CONFIRM_PLAN_KEY = "confirm_plan"


def is_confirm_plan(data: typing.Mapping[str, object]) -> bool:
    return data.get(CONFIRM_PLAN_KEY) in (True, "true")


def unrepairable_entry_next_action(name: str) -> str:
    return recover_from_failure(
        component="WIの保存内容",
        evidence="保存されたWIのファイル",
        first_step=f"`atk wi show {name}`で保存内容を確かめる。この状態では `atk wi edit --body-file` も拒否される",
        retry="そのファイルを残し、保存内容を回復してから未反映の操作だけを再実行する",
    )


QUESTION_TYPE_CHOICE = "choice"

QUESTION_TYPE_YES_NO = "yes-no"

QUESTION_TYPE_FREE_FORM = "free-form"

QUESTION_TYPE_POST_APPROVAL = "post-approval"

POST_APPROVAL_CHOICES = ("その対応で問題無い", "問題がある")

QUESTION_TYPE_REPORT = "report"

REPORT_TITLE_PREFIX = "# 報告: "
NOTICE_CHANGE = "change"
NOTICE_FINDINGS = "findings"
NOTICE_NOW = "now"
NOTICE_DIRECTORY = pathlib.PurePosixPath("process-loop/notices")
NOTICE_SOURCE = "daily-notice"
NOTICE_KINDS = (NOTICE_CHANGE, NOTICE_FINDINGS, NOTICE_NOW)
RETIRED_NOTICE_ACTION = "action"
"""2026年12月まで登録できた種別。更新していない端末がためたお知らせを、失わずに届けるために読む。
pyfltr: allow-comment(外部制約)
"""

NEW_QUESTION_TYPES = (QUESTION_TYPE_CHOICE, QUESTION_TYPE_YES_NO, QUESTION_TYPE_POST_APPROVAL, QUESTION_TYPE_REPORT)

STORED_QUESTION_TYPES = (*NEW_QUESTION_TYPES, QUESTION_TYPE_FREE_FORM)


def batch_ids(fields: dict[str, object]) -> list[str]:
    values = fields.get("batch_run_ids")
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []
