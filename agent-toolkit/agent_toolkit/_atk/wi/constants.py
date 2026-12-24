"""ワークアイテムの保存状態と項目種別の値を定義する共有モジュール。

WIの共通処理のモジュール（`sync.py`・`entries.py`など）と`uwi_scan.py`の双方が本モジュールをimportする。
両者は依存関係を持つため、状態集合をどちらかへ置くと循環importになる。
本モジュールはWIの処理モジュールへ依存せず、状態集合の唯一の定義箇所とする。
pyfltr: allow-comment
"""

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
WI_LEGACY_LOW_KEY = "when_idle"
"""`priority: low`の旧い書き方。読み取り（`frontmatter.parse_frontmatter`）だけが`low`へ直す。  pyfltr: allow-comment"""
type Priority = typing.Literal["high", "normal", "low"]
WI_PRIORITIES: tuple[Priority, ...] = ("high", "normal", "low")
"""着手の順。条件は`agent-toolkit:manage-wi/references/wi-fields.md`「優先度」にある。  pyfltr: allow-comment"""

PERIODIC_FOLLOWUP_SOURCE = "periodic-followup"

HISTORY_NAME = "history.md"


def priority_of(data: typing.Mapping[str, object], kind: str | None = WI_TYPE_AWI) -> Priority:
    """終了済みの項目に残る廃止前の値（`urgent`など）は`normal`と読む。  pyfltr: allow-comment"""
    value = data.get(WI_PRIORITY_KEY)
    return next((item for item in WI_PRIORITIES if kind == WI_TYPE_AWI and item == value), "normal")


def priority_field(data: typing.Mapping[str, object], kind: str | None) -> dict[str, Priority]:
    """出力へ加える優先度。既定の`normal`は省く。  pyfltr: allow-comment"""
    value = priority_of(data, kind)
    return {} if value == "normal" else {WI_PRIORITY_KEY: value}


PROCESS_WI_GOAL_BODY = "`agent-toolkit:process-wi`を完遂してください。"
"""単一対象を処理していた頃の`atk wi process-loop`が子セッションへ渡した目的文の本体。

過去のセッション記録をprocess-wiの起動として判別するために残す。
"""

PROCESS_LOOP_GOAL_BODY = (
    "このセッションが統括として担当するagent-toolkit:process-wi all-reposの工程を完遂する"
    "（正当な先送りを結果へ記録した終了を含み、終了後に常駐が行う検収は含まない）"
)
"""従来の`atk wi process-loop`がオーケストレーターのセッションへ渡した目的文の本体。  pyfltr: allow-comment

`session_evidence_candidates_users.py`と`weekly_metrics.py`が過去のセッション記録から従来の起動方式のオーケストレーターを判別するために残すので、本文は変えない。
従来の起動処理は最初のプロンプトを`atk-auto`要素で囲んだため、記録側は本文の包含で判定する。
"""

OBSERVATION_RESUME_HEADING = "反映後の観測の再開記録"

OBSERVATION_KEY = "observation"
"""再開記録の値を置くfrontmatterのキー。  pyfltr: allow-comment"""

PARTIAL_INTEGRATION_HEADING = "途中成果の統合記録"

WI_STATE_INBOX = "inbox"
"""次の処理主体による取得待ち。"""

WI_STATE_PROCESSING = "processing"
"""`start-processing`で処理中に移動された途中状態。"""

WI_MERGE_KEYS = frozenset({"merge_branch", "merge_local_verification", "merge_ci_workflow"})

WI_OBSERVES_KEY = "observes"
"""公開後にしか確かめられない完成条件だけを確かめるAWIが、元のAWIを指す。  pyfltr: allow-comment"""

WI_OBSERVES_BRANCH_KEY = "observes_branch"
"""元のAWIの系統と違う系統への公開を待つ時だけ、その系統を書く。  pyfltr: allow-comment"""

WI_OBSERVED_BY_KEY = "observed_by"
"""公開後の確認を分けた元のAWIが、分けた先のAWIを指す。採用の処理結果に未確認の条件が残ると書く。  pyfltr: allow-comment"""

WI_OWNER_KEY = "owner"
"""processingの項目の所有者（期限なし）。processingの保存でだけ残す。  pyfltr: allow-comment"""

WI_LEASE_KEY = "lease"
"""旧版が書く期限付きの所有。新版は書かず、読んで旧版と同じ期限で判定する。  pyfltr: allow-comment"""

WI_COOLDOWN_REASON_KEY = "cooldown_reason"
"""既知の時刻を期限とする冷却の根拠。期限と一緒に保存し、期限の無い保存では残さない。  pyfltr: allow-comment"""

WI_COOLDOWN_RECHECK_KEY = "cooldown_recheck"
"""再確認の冷却を待ち直した回数。ツールが期限と一緒に書き、期限の無い保存では残さない。  pyfltr: allow-comment"""

WI_COOLDOWN_COUNT_KEY = "cooldown_count"
"""着手した項目を既知の時刻の期限付きで戻した見送りの回数。採否とユーザーの解除で外す。  pyfltr: allow-comment"""

WI_NEXT_STEP_KEY = "next_step"
WI_NEXT_STEP_MISSING_KEY = "next_step_missing"

DEFERRAL_LIMIT = 2
"""見送りを受け付ける回数。超える見送りは保存せず、採否かユーザーへの確認で決着させる。  pyfltr: allow-comment"""

RECHECK_INTERVAL_HOURS = 24
"""再確認の冷却の間隔（時間）。エージェントは値を選ばない。  pyfltr: allow-comment"""

RECHECK_PROCEDURE_HEADING = "再確認の手順"
"""再確認の冷却を付ける項目が本文に持つ見出し。  pyfltr: allow-comment"""

WI_STATE_HOLD = "hold"
"""ユーザーまたはエージェントが編集中であり、自動処理の対象外。"""

WI_STATE_ADOPTED = "adopted"
"""採用として最終処理された状態。"""

WI_STATE_REJECTED = "rejected"
"""不採用として最終処理された状態。"""

WI_STATES = (
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_HOLD,
    WI_STATE_ADOPTED,
    WI_STATE_REJECTED,
)
"""frontmatterの`state`で受理する保存状態の全体。"""

WI_ACTIVE_STATES = (WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD)
"""未終了の項目を表示する一覧集合。項目の種別によらず同じ集合とする。"""

WI_EDITABLE_STATES = (WI_STATE_HOLD, WI_STATE_PROCESSING, WI_STATE_INBOX)
"""本文の編集と追記が受理する保存状態の唯一の定義。

並び順は対象解決の探索順を表す。
"""

WI_PROCESSABLE_STATES = (WI_STATE_INBOX, WI_STATE_PROCESSING)
"""自動処理へ渡せる一覧集合。着手可否は別途判定する。"""

WI_AGENT_REMOVABLE_STATES = (WI_STATE_INBOX, WI_STATE_HOLD)
"""エージェント環境から削除できる状態。"""

WI_USER_REMOVABLE_STATES = (
    WI_STATE_PROCESSING,
    WI_STATE_INBOX,
    WI_STATE_HOLD,
    WI_STATE_ADOPTED,
    WI_STATE_REJECTED,
)
"""ユーザー環境から暗黙解決する削除状態。先頭ほど同名項目の解決を優先する。"""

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
"""操作ごとに明示`state`として受理する遷移元の状態。

ファイル名指定の暗黙解決は各操作で指定を省いた場合の動作として別に扱い、本表は明示指定で受理する状態だけを定める。
暗黙解決は多くの操作で`inbox`・`processing`を探索し、`adopt`・`reject`は`BULK_SOURCE_STATES`から導いた`inbox`・`processing`・`hold`を探索する。
`hold`は自動処理からの除外だけを意味し、保留操作以外の操作を妨げないため各操作の遷移元へ含める。
`remove`は終了状態（`adopted`・`rejected`）も受理し、状態を戻さずに削除できる。
エージェント環境の`hold`・`unhold`と`hold`からの`start-processing`は、ユーザーの指示の指定（`--user-instruction`）が無ければ拒否する。
エージェント環境のファイル名指定は`processing`を暗黙に解決しない。
pyfltr: allow-comment
"""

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
pyfltr: allow-comment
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
"""一括操作の候補0件、確認および確認後の一致判定を伝える各メッセージが使う操作名。"""


def bulk_source_states(action: str, *, actor_is_agent: bool, user_instruction: bool = False) -> tuple[str, ...]:
    if action == "remove":
        return WI_AGENT_REMOVABLE_STATES if actor_is_agent else WI_USER_REMOVABLE_STATES
    if action == "start-processing" and actor_is_agent and not user_instruction:
        return tuple(state for state in BULK_SOURCE_STATES[action] if state != WI_STATE_HOLD)
    return BULK_SOURCE_STATES[action]


DETAILED_KEY = "detailed"
"""計画を作る時点の詳細化を終えたAWIを示すfrontmatterのキー。  pyfltr: allow-comment

`atk wi add --detailed`と`atk wi edit --detail`だけが付ける。
"""


def is_detailed(data: typing.Mapping[str, object]) -> bool:
    return data.get(DETAILED_KEY) in (True, "true")


CONFIRM_PLAN_KEY = "confirm_plan"
"""詳細化と実装の前に方針案をUWIスレッドで合意するAWIを示すfrontmatterのキー。  pyfltr: allow-comment

`atk wi add --confirm-plan`と`atk serve`の新規追加だけが付ける。
"""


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
"""UWIの回答形式のうち、`choices`の選択肢から選ぶ形式。"""

QUESTION_TYPE_YES_NO = "yes-no"
"""UWIの回答形式のうち、はい・いいえの2択の形式。"""

QUESTION_TYPE_FREE_FORM = "free-form"
"""保存済みのUWIだけが持つ自由記述の回答形式。

新規作成では、AskUserQuestionが選択肢を必須とし自由記述を「Other」で受ける形にそろえるため、この形式を受理しない。
選択肢に無い回答は、選択肢形式のUWIの回答欄へ書き足して受ける。
保存済みの項目の表示、回答と本文編集のためだけに読む。
"""

QUESTION_TYPE_POST_APPROVAL = "post-approval"
"""実施済みの対応を固定二択で確認し、肯定回答で自動採択する形式。"""

POST_APPROVAL_CHOICES = ("その対応で問題無い", "問題がある")
"""事後承認の表示と肯定完全一致の判定が共有する選択肢。"""

QUESTION_TYPE_REPORT = "report"
"""回答を求めない通知。ユーザーが確認するまで`inbox`に置き、未回答の一覧と選定の対象に入れない。  pyfltr: allow-comment"""

REPORT_TITLE_PREFIX = "# 報告: "
"""報告の1行目の接頭辞。質問のUWIと一覧で見分けるために必須とする。  pyfltr: allow-comment"""

NEW_QUESTION_TYPES = (QUESTION_TYPE_CHOICE, QUESTION_TYPE_YES_NO, QUESTION_TYPE_POST_APPROVAL, QUESTION_TYPE_REPORT)
"""UWIを新規作成するときと、回答形式を変える本文編集で受理する回答形式。"""

STORED_QUESTION_TYPES = (*NEW_QUESTION_TYPES, QUESTION_TYPE_FREE_FORM)
"""保存済みのUWIが持ち得る回答形式の全体。"""
