"""常駐スケジューラーの状態・イベント・作用・報告と、判断の入出力の型。  pyfltr: allow-comment

スケジューラーだけが`events.jsonl`へイベントを追記し、`machine.step`で畳み込んだ`LoopState`を写しとして保存する。
判断はスケジューラーが`input.json`を書き、判断担当が`atk wi process-loop decision-submit`で出力を返す。
出力の形の誤りはCLIとスケジューラーの両方がこの型で検出する。
"""

from __future__ import annotations

import enum
from typing import Annotated, Any, ClassVar, Literal

import pydantic

JudgmentKind = Literal["select", "accept", "comment", "escalate"]
PublicationKind = Literal["publish", "release", "urgent_release", "reflect"]
JUDGMENT_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,79}$"
LANE_NUMBERS = 99

JudgmentId = Annotated[str, pydantic.Field(pattern=JUDGMENT_ID_PATTERN)]
Text = Annotated[str, pydantic.Field(min_length=1, max_length=2000)]
Summary = Annotated[str, pydantic.Field(min_length=1, max_length=800)]
Json = dict[str, Any]
GitOid = Annotated[str, pydantic.Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]


class _Strict(pydantic.BaseModel):
    # 型の変換を許すと`true`が`1`、`"1"`が`1`になり、誤った判断を別の意味で保存する。  # pyfltr: allow-comment
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True)


class SetPriority(_Strict):
    kind: Literal["set_priority"]
    file: Text
    level: Literal["urgent", "normal"]
    reason: Text


class PauseLane(_Strict):
    kind: Literal["pause_lane"]
    lane_id: Text


class ResumeLane(_Strict):
    kind: Literal["resume_lane"]
    lane_id: Text


class AbandonLane(_Strict):
    kind: Literal["abandon_lane"]
    lane_id: Text
    reason: Text


class MessageLane(_Strict):
    kind: Literal["message_lane"]
    lane_id: Text
    text: Text


class PauseSelection(_Strict):
    kind: Literal["pause_selection"]


class ResumeSelection(_Strict):
    kind: Literal["resume_selection"]


class SetCapacityCap(_Strict):
    kind: Literal["set_capacity_cap"]
    max: Annotated[int, pydantic.Field(ge=1)] | None


class SubmitWi(_Strict):
    kind: Literal["submit_wi"]
    repo: Text = pydantic.Field(description="対象リポジトリ（キューの行のrepoと同じ形）")
    title: Annotated[str, pydantic.Field(min_length=1, max_length=120)]
    text: Annotated[str, pydantic.Field(min_length=1, max_length=20000)] = pydantic.Field(description="反映内容と反映先")
    done: Text = pydantic.Field(description="完成条件")


class Abort(_Strict):
    kind: Literal["abort"]


Action = Annotated[
    SetPriority
    | PauseLane
    | ResumeLane
    | AbandonLane
    | MessageLane
    | PauseSelection
    | ResumeSelection
    | SetCapacityCap
    | SubmitWi
    | Abort,
    pydantic.Field(discriminator="kind"),
]
ActionKind = Literal[
    "set_priority",
    "pause_lane",
    "resume_lane",
    "abandon_lane",
    "message_lane",
    "pause_selection",
    "resume_selection",
    "set_capacity_cap",
    "submit_wi",
    "abort",
]


class QueueRow(_Strict):
    file: str
    repo: str
    branch: str | None = None
    type: str
    state: str
    ready: bool
    priority: str
    source: str | None = None
    merge_branch: str | None = None
    summary: Annotated[str, pydantic.Field(max_length=300)]
    owner: str | None = None


class QueueSnapshot(_Strict):
    rows: tuple[QueueRow, ...] = ()
    problems: tuple[str, ...] = ()

    def ready(self) -> tuple[QueueRow, ...]:
        return tuple(row for row in self.rows if row.ready)

    def processing(self) -> tuple[QueueRow, ...]:
        return tuple(row for row in self.rows if row.state == "processing")


class PublishGoal(_Strict):
    """公開・便の目標。観測で1回だけ決め、担当の起動前の照合・担当への入力・検収で同じ値を使う。  pyfltr: allow-comment

    便・緊急便では、checkoutとbranchは対象系統、oidは観測時の系統の先端（候補）、remoteとrefはリリース先である。
    """

    checkout: str = pydantic.Field(description="統合先checkout（公開元ブランチをcheckoutした作業ツリー）の絶対パス")
    branch: str = pydantic.Field(description="公開元のローカルブランチ")
    oid: GitOid = pydantic.Field(description="公開元OID。push先がこのcommitを含めば公開済み")
    remote: str = pydantic.Field(default="origin", description="push先のremote")
    ref: str = pydantic.Field(description="push先のref（refs/heads/<name>）")


class Item(_Strict):
    """観測した通知。内容の意味が変わるとidも変わり、経過時間など表示だけの違いではidを変えない。  pyfltr: allow-comment"""

    id: str
    kind: str
    target: str
    text: str
    action: PublicationKind | None = pydantic.Field(
        default=None, description="この通知で始める公開の種類。期限に達したpublishと、release_checkの便・緊急便だけに付く"
    )
    goal: PublishGoal | None = pydantic.Field(default=None, description="publishと便・緊急便の通知の目標")
    early: bool = pydantic.Field(
        default=False, description="期限前の公開を判断へ渡すpublishの通知（優先区分がurgentのWIが未公開に残る）"
    )


class ReviewEvidence(_Strict):
    verdict: Literal["pass", "fail"]
    record: str
    head: GitOid


class VerificationEvidence(_Strict):
    commands: list[list[str]]
    passed: bool
    record: str


class Blocker(_Strict):
    kind: Literal["conflict", "environment", "question", "other"]
    detail: Text


class LaneReport(_Strict):
    lane_id: str
    phase: Literal["plan_ready", "integration_ready", "integrated", "blocked"]
    head: GitOid
    summary: Summary
    plan_files: tuple[str, ...] = ()
    review: ReviewEvidence | None = None
    verification: VerificationEvidence | None = None
    integrated_head: GitOid | None = None
    blocker: Blocker | None = None


class ReportFacts(_Strict):
    head_is_tip: bool
    integrated_contained: bool = False


class LanePhase(enum.StrEnum):
    LAUNCHING = "launching"
    PLANNING = "planning"
    PLAN_REVIEW = "plan_review"
    IMPLEMENTING = "implementing"
    INTEGRATION_REVIEW = "integration_review"
    INTEGRATING = "integrating"
    CLOSING = "closing"
    ESCALATED = "escalated"


WORKING_PHASES = frozenset({LanePhase.PLANNING, LanePhase.IMPLEMENTING, LanePhase.INTEGRATING})
REVIEW_PHASES = frozenset({LanePhase.PLAN_REVIEW, LanePhase.INTEGRATION_REVIEW})


class LaneRef(_Strict):
    """判断・作用が対象としたレーンの実体と相。番号は再利用されるので、照合はこの組で行う。  pyfltr: allow-comment"""

    uid: str
    generation: int


class LaneResources(_Strict):
    """`atk lane create`が作った回収対象。登録を消した後もworktreeとbranchの消失を確かめるために保つ。  pyfltr: allow-comment"""

    record_path: str
    repo_path: str
    worktree: str
    branch: str
    ready: bool = pydantic.Field(
        description="作業ツリーの準備まで終えた。登録だけあれば回収の対象で、担当の起動はこれが真になってから"
    )


CloseOutcome = Literal["adopted", "returned", "held"]


class Order(_Strict):
    """担当へ1回だけ届ける指示。配送IDは状態から決まり、後任へ送る時も同じIDを使う。  pyfltr: allow-comment"""

    delivery_id: str
    verb: Literal["実装開始", "統合許可", "レビュー指摘の対応をせよ", "続行", "報告の不足", "ユーザーからの伝言"]
    text: str
    approved_head: GitOid | None = pydantic.Field(default=None, description="統合許可の対象HEAD")
    delivered_to: str | None = pydantic.Field(default=None, description="受理を確かめた担当の会話ID")
    unconfirmed_to: str | None = pydantic.Field(
        default=None, description="配送の結果が不明だった担当の会話ID。上申と再開をまたいで持ち、同じIDの照会で解く"
    )


class Lane(_Strict):
    lane_id: str
    uid: str = pydantic.Field(description="作成ごとに一意な不変ID。lane_idは表示と所有登録の番号で、回収後に再利用される")
    repo: str
    wis: tuple[str, ...]
    phase: LanePhase
    phase_since: float
    created_at: float
    resume_phase: LanePhase | None = None
    session_id: str | None = None
    session_ended: bool = pydantic.Field(
        default=False, description="担当の会話が終了した（事実。後任は相が担当を要する時に起動する）"
    )
    leased: bool = pydantic.Field(default=False, description="WIのリースを取得した")
    resources: LaneResources | None = None
    order: Order | None = pydantic.Field(default=None, description="今の相の担当への指示。後任にも同じ配送IDで届ける")
    nudge: Order | None = pydantic.Field(default=None, description="今の担当だけへの追い指示。後任の起動で捨てる")
    nudges: int = pydantic.Field(default=0, description="追い指示の通し番号（配送IDに使う）")
    stopped: bool = pydantic.Field(default=False, description="回収か一時停止の相で担当の停止を確かめた")
    paused: bool = pydantic.Field(default=False, description="ユーザーの一時停止。担当を止めて再開を待つ")
    launches: int = pydantic.Field(default=0, description="結果を記録した新規起動の数。次の起動の要求IDの鍵になる")
    launch_unconfirmed: bool = pydantic.Field(default=False, description="起動の成否か止める担当が確定せず上申した")
    launch_pending_since: float | None = pydantic.Field(
        default=None, description="起動中（pending）の記録を最初に見た時刻。周期ごとに照会し、期限を超えたら上申する"
    )
    integration: bool = pydantic.Field(
        default=False, description="統合許可を出した。統合の完了か担当の停止の確認まで、同じリポジトリの統合の枠を占める"
    )
    attempts: int = 0
    answered_turn: bool = pydantic.Field(
        default=False, description="今の担当のturnが受け付けなかった報告を出した。そのturnの終了を報告なしと数えない"
    )
    last_report: LaneReport | None = None
    accepted: bool = False
    accepted_at: float | None = None
    integration_wait: float | None = None
    approved_head: GitOid | None = pydantic.Field(default=None, description="統合の検収で承認した担当のHEAD")
    closing: CloseOutcome | None = pydantic.Field(default=None, description="回収を始めた時の結果種別。回収の再開でも変えない")
    overdue_judged: bool = False
    overdue_from: float = pydantic.Field(default=0, description="期限超過の判断で続行した時刻。相の期限をここから数え直す")
    generation: int = 0

    @property
    def record_path(self) -> str | None:
        return self.resources.record_path if self.resources else None

    def ref(self) -> LaneRef:
        return LaneRef(uid=self.uid, generation=self.generation)


class LaneLine(_Strict):
    lane_id: str
    repo: str
    phase: LanePhase
    since: float
    wis: tuple[str, ...]
    attempts: int = 0


class QcdWindow(_Strict):
    """容量を決める直近の窓の観測。値の出所は`capacity.window`にある。  pyfltr: allow-comment"""

    integration_wait_p50: float = 0
    lead_time_p50: float = 0
    rework_rate: float = 0
    conflicts: int = 0
    cpu_pressure: float | None = pydantic.Field(default=None, description="1分の負荷/コア数。Noneは観測できなかった")
    usage_headroom: float | None = pydantic.Field(default=None, description="利用枠の残りの比率。Noneは観測できなかった")
    ready_in_queue: int = pydantic.Field(default=0, description="どのレーンにも割り当てていない処理可能なWIの件数")
    active_lanes: int = 0
    selecting: bool = True


class Capacity(_Strict):
    lanes: Annotated[int, pydantic.Field(ge=1)] = 1
    cap: Annotated[int, pydantic.Field(ge=1)] | None = None
    changed_at: float = 0
    reason: str = "初期値（観測の窓がまだ無い）"
    calm: int = pydantic.Field(default=0, description="減らす条件に当たらなかった窓が続いた回数")
    window: QcdWindow | None = None
    evaluated_at: float = 0

    def limit(self) -> int:
        return self.lanes if self.cap is None else min(self.lanes, self.cap)


class InboxRequest(_Strict):
    request_id: Annotated[str, pydantic.Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z_-]{0,79}$")]
    at: float
    kind: Literal["comment", "abort", "abort_cancel"]
    report_id: str | None = None
    body: Annotated[str, pydantic.Field(max_length=2000)] = ""
    urgent: bool = False


class Request(InboxRequest):
    origin: Literal["user", "agent"]
    channel: Literal["serve", "cli"]
    sender: str | None = None


class AppliedAction(_Strict):
    kind: str
    ok: bool
    detail: str


class WaitingResponse(_Strict):
    """レーンの作用かキューの操作の終了を待つ処置。待つものが無くなった時に処置を書く。  pyfltr: allow-comment"""

    request_id: str
    judgment_id: str
    text: str
    actions: tuple[AppliedAction, ...] = ()
    lanes: dict[str, str] = pydantic.Field(default={}, description="レーンID→終了を待つ操作の種類")
    queue: bool = False


class Response(_Strict):
    request_id: str
    at: float
    status: Literal["handled", "rejected", "failed"]
    text: str
    actions: tuple[AppliedAction, ...] = ()
    judgment_id: str | None = None


class EscalationLine(_Strict):
    escalation_id: str
    lane_id: str | None
    question: str
    at: float


class DecisionLine(_Strict):
    judgment_id: str
    kind: JudgmentKind
    outcome: str
    summary: str
    at: float


class ClosedLane(_Strict):
    lane_id: str
    repo: str
    wis: tuple[str, ...]
    outcome: CloseOutcome
    at: float
    created_at: float = 0
    integration_wait: float | None = pydantic.Field(default=None, description="検収の合格から統合許可までの秒数")


class RetainedLane(_Strict):
    """成果を残すため資源を回収しなかったレーン。所有登録が消えるまで番号を予約する。  pyfltr: allow-comment"""

    lane_id: str
    uid: str
    record_path: str
    at: float


PublicationStage = Literal["start", "push", "push_unconfirmed", "ci", "ci_timeout", "release", "reflect", "early"]


class Publication(_Strict):
    """公開・リリース・反映の1件。作業は担当が行い、スケジューラーは起動と機械検収だけを行う。  pyfltr: allow-comment"""

    key: str = pydantic.Field(
        description="`<kind>:<target>`（便・緊急便は`release:<repo>@<リリース先のブランチ>`）。同じ鍵の公開は同時に1件だけ"
    )
    uid: str = pydantic.Field(description="起動ごとの不変ID。担当のラベルと操作の照合に使い、同じ鍵の後任と取り違えない")
    kind: PublicationKind
    target: str = pydantic.Field(description="登録リポジトリの鍵（観測の通知のtarget）")
    trigger: str = pydantic.Field(description="起こした通知のid（反映では`reflect:<目標OID>`）")
    phase: Literal["working", "verifying", "escalated"]
    since: float
    session_id: str | None = None
    goal: PublishGoal | None = pydantic.Field(
        default=None, description="publish・便・緊急便と反映の目標（反映は検収した公開の目標）"
    )
    cutoff: float | None = pydantic.Field(default=None, description="releaseの便の締切")
    waiting: Literal["push", "ci"] | None = pydantic.Field(
        default=None, description="検収がpendingの理由（push: 公開先への到達が未確認、ci: 到達済みでCI待ち）"
    )
    launches: int = pydantic.Field(default=0, description="結果が確定した起動の数。次の起動の要求IDの鍵に使う")
    launch_unconfirmed: bool = pydantic.Field(default=False, description="起動の成否が確定せず、同じ要求の記録の照会を待つ")
    stage: PublicationStage | None = pydantic.Field(default=None, description="escalatedの時、失敗した工程")
    checked_at: float = 0
    detail: str = ""
    note: str = pydantic.Field(default="", description="起こした通知の本文。担当への指示に添える")

    def fact(self, stage: PublicationStage) -> str:
        """再試行の累計の鍵。同じ公開先・同じ目標・同じ工程の失敗を、起動ごとのuidをまたいで数える。  pyfltr: allow-comment"""
        target = self.goal.oid if self.goal else self.trigger
        return f"{self.key}|{target}|{stage}"


class ClosedPublication(_Strict):
    key: str
    kind: PublicationKind
    target: str
    trigger: str
    outcome: Literal["accepted", "abandoned", "superseded"]
    detail: str
    at: float


class Counts(_Strict):
    published: int = 0
    integrated: int
    closed_wis: int
    in_lanes: int
    ready_in_queue: int
    processing_in_queue: int
    overdue: int


class Report(_Strict):
    report_id: str
    at: float
    kind: Literal["periodic", "escalation", "stopped"]
    since: float
    headline: str
    counts: Counts
    lanes: tuple[LaneLine, ...]
    decisions: tuple[DecisionLine, ...]
    escalations: tuple[EscalationLine, ...]
    notices: tuple[Item, ...]
    qcd: Capacity
    pending_requests: tuple[str, ...]
    queue_problems: tuple[str, ...] = ()
    publications: tuple[Publication, ...] = ()


class StateSummary(_Strict):
    mode: str
    selection_paused: bool
    lanes: list[LaneLine]
    capacity: Capacity
    ready_in_queue: int
    pending_requests: int


class MachineChecks(_Strict):
    head_is_tip: bool
    review_passed: bool
    review_matches_head: bool
    verification_passed: bool

    def passed(self) -> bool:
        return self.head_is_tip and self.review_passed and self.review_matches_head and self.verification_passed


class _Input(_Strict):
    version: Literal[1] = 1
    judgment_id: JudgmentId
    created_at: float
    sources: list[str] = pydantic.Field(
        default=[],
        description="読むだけのリポジトリ（private-notes、レーンの作業ツリー）。判断は書かず、作業ディレクトリは判断専用",
    )


class SelectInput(_Input):
    kind: Literal["select"]
    queue: list[QueueRow]
    lanes: list[LaneLine]
    free: Annotated[int, pydantic.Field(ge=0)]
    qcd: Capacity
    recent_decisions: list[DecisionLine] = []


class AcceptInput(_Input):
    kind: Literal["accept"]
    stage: Literal["plan", "integration"]
    lane: LaneLine
    report: LaneReport
    diff_stat: str
    checks: MachineChecks | None
    plan_files: list[str] = []
    review_records: list[str] = []


class CommentInput(_Input):
    kind: Literal["comment"]
    request: Request
    report: Report | None
    state: StateSummary
    repos: list[str] = pydantic.Field(default=[], description="submit_wiのrepoに書ける登録リポジトリ")
    allowed_actions: Annotated[list[ActionKind], pydantic.Field(min_length=1)]


class EscalateProblem(_Strict):
    kind: Text
    lane_id: str | None
    publication: str | None = pydantic.Field(default=None, description="公開の問題の時、公開の鍵（`<種類>:<対象>`）")
    detail: Text
    attempts: Annotated[int, pydantic.Field(ge=0)]


class EscalateInput(_Input):
    kind: Literal["escalate"]
    problem: EscalateProblem
    state: StateSummary


JudgmentInput = Annotated[SelectInput | AcceptInput | CommentInput | EscalateInput, pydantic.Field(discriminator="kind")]
JUDGMENT_INPUT: pydantic.TypeAdapter[SelectInput | AcceptInput | CommentInput | EscalateInput] = pydantic.TypeAdapter(
    JudgmentInput
)


def _context_input(info: pydantic.ValidationInfo) -> Any:
    return info.context.get("input") if isinstance(info.context, dict) else None


class Allocation(_Strict):
    repo: Text
    wis: Annotated[list[Text], pydantic.Field(min_length=1)]
    reason: Text


class Deferral(_Strict):
    file: Text
    reason: Text


class SelectResult(_Strict):
    allocations: list[Allocation] = pydantic.Field(description="新しく作るレーン。入力のfree件以下")
    defer: list[Deferral] = []
    summary: Summary

    @pydantic.model_validator(mode="after")
    def _within_free(self, info: pydantic.ValidationInfo) -> SelectResult:
        source = _context_input(info)
        if isinstance(source, SelectInput) and len(self.allocations) > source.free:
            raise ValueError(f"allocationsは入力のfree（{source.free}件）以下にする（{len(self.allocations)}件）")
        return self


class AcceptResult(_Strict):
    verdict: Literal["accept", "revise", "abandon", "escalate"]
    message: Text | None = pydantic.Field(default=None, description="reviseの時は必須。担当へそのまま送る指摘")
    reasons: Annotated[list[Text], pydantic.Field(min_length=1)]
    question: Text | None = pydantic.Field(default=None, description="escalateの時だけ必須。ユーザーへの問い")

    @pydantic.model_validator(mode="after")
    def _verdict_fields(self) -> AcceptResult:
        if self.verdict == "revise" and self.message is None:
            raise ValueError("verdictがreviseの時はmessageが必須")
        if (self.verdict == "escalate") != (self.question is not None):
            raise ValueError("questionはverdictがescalateの時だけ書く（escalateでは必須）")
        return self


class CommentResult(_Strict):
    response: Annotated[str, pydantic.Field(min_length=1, max_length=600, description="処置を1〜3文で")]
    actions: list[Action]

    @pydantic.model_validator(mode="after")
    def _allowed(self, info: pydantic.ValidationInfo) -> CommentResult:
        source = _context_input(info)
        if isinstance(source, CommentInput):
            denied = sorted({action.kind for action in self.actions} - set(source.allowed_actions))
            if denied:
                raise ValueError(f"入力のallowed_actionsに無い操作: {', '.join(denied)}")
        return self


class EscalateResult(_Strict):
    action: Literal["retry", "abandon_lane", "ask_user"]
    question: Text | None = pydantic.Field(default=None, description="ask_userの時だけ必須")
    reason: Text

    @pydantic.model_validator(mode="after")
    def _question(self) -> EscalateResult:
        if (self.action == "ask_user") != (self.question is not None):
            raise ValueError("questionはactionがask_userの時だけ書く（ask_userでは必須）")
        return self


RESULT_TYPES: dict[JudgmentKind, type[SelectResult | AcceptResult | CommentResult | EscalateResult]] = {
    "select": SelectResult,
    "accept": AcceptResult,
    "comment": CommentResult,
    "escalate": EscalateResult,
}


class JudgmentResult(_Strict):
    version: Literal[1] = 1
    judgment_id: JudgmentId
    kind: JudgmentKind
    run_id: str | None
    submitted_at: float
    result: Json


class JudgmentConfirmed(_Strict):
    launch: str | None
    envelope: JudgmentResult


class PendingJudgment(_Strict):
    judgment_id: str
    kind: JudgmentKind
    subject: str
    attempt: int
    started_at: float
    input: JudgmentInput
    lane: LaneRef | None = pydantic.Field(default=None, description="subjectのレーンの判断の時点の実体と相")
    lanes: dict[str, LaneRef] = pydantic.Field(default={}, description="COMMENTの判断の時点の全レーン（lane_id→実体と相）")
    publication_uid: str | None = pydantic.Field(
        default=None, description="公開の判断の時、対象の公開の起動ごとの不変ID。今の公開と一致する時だけ結果を当てる"
    )


class _LaneOp(_Strict):
    """レーンの操作。outboxに積まず、周期ごとに`lane_rules.lane_op`がレーンの状態から1つ決める。  pyfltr: allow-comment"""

    lane_id: str
    lane_uid: str
    generation: int


class AcquireLease(_LaneOp):
    kind: Literal["acquire_lease"] = "acquire_lease"
    wis: tuple[str, ...]


class CreateLane(_LaneOp):
    kind: Literal["create_lane"] = "create_lane"
    repo: str
    wis: tuple[str, ...]


class StartWorker(_LaneOp):
    kind: Literal["start_worker"] = "start_worker"
    handoff_from: str | None = None


class SendToLane(_LaneOp):
    kind: Literal["send_to_lane"] = "send_to_lane"
    order: Order


class StopWorker(_LaneOp):
    kind: Literal["stop_worker"] = "stop_worker"


class FinishLane(_LaneOp):
    kind: Literal["finish_lane"] = "finish_lane"
    outcome: CloseOutcome


LaneOp = AcquireLease | CreateLane | StartWorker | SendToLane | StopWorker | FinishLane


class _Effect(_Strict):
    effect_id: str


class StartJudgment(_Effect):
    kind: Literal["start_judgment"] = "start_judgment"
    attempt: int
    input: JudgmentInput


class StopJudgment(_Effect):
    kind: Literal["stop_judgment"] = "stop_judgment"
    judgment_id: str


class WriteResponse(_Effect):
    kind: Literal["write_response"] = "write_response"
    response: Response


class PublishReport(_Effect):
    kind: Literal["publish_report"] = "publish_report"
    report_id: str
    report_kind: Literal["periodic", "escalation", "stopped"]
    since: float
    at: float


class Notify(_Effect):
    kind: Literal["notify"] = "notify"
    report_id: str
    title: str


class ApplyActions(_Effect):
    kind: Literal["apply_actions"] = "apply_actions"
    request_id: str
    judgment_id: str
    text: str
    quote: str
    applied: tuple[AppliedAction, ...]
    actions: tuple[Action, ...]
    expected_priorities: dict[str, Literal["urgent", "normal"]] = pydantic.Field(
        default={}, description="判断の時点のキューにあった、set_priorityの対象の優先区分"
    )


Effect = Annotated[
    StartJudgment | StopJudgment | WriteResponse | PublishReport | Notify | ApplyActions,
    pydantic.Field(discriminator="kind"),
]
QUEUE_ACTIONS = frozenset({"set_priority", "submit_wi"})


class StartPublication(_Strict):
    """公開の担当の起動。outboxに積まず、周期ごとに`publication_rules.ops`が状態から決める。  pyfltr: allow-comment"""

    kind: Literal["start_publication"] = "start_publication"
    key: str
    pub_uid: str


class StopSession(_Strict):
    """検収を終えた公開の担当の停止。止める会話は`LoopState.stopping`が持つ。  pyfltr: allow-comment"""

    kind: Literal["stop_session"] = "stop_session"
    session_id: str


PublicationOp = StartPublication | StopSession


class RunStarted(_Strict):
    # S2〜S3の記録が持つ、撤去した欄（観測だけの起動の印）。読み捨てて同じ記録を読み続ける。  # pyfltr: allow-comment
    _REMOVED: ClassVar[frozenset[str]] = frozenset({"selection"})
    kind: Literal["run_started"] = "run_started"
    scheduler_id: str
    pid: int
    version: str
    restarted_from: str | None = pydantic.Field(default=None, description="配布物の世代の変化で起動し直した時の前の世代")
    generation: str = pydantic.Field(default="", description="このプロセスが読み込んだ配布物の世代（コードと依存）")

    @pydantic.model_validator(mode="before")
    @classmethod
    def _drop_removed(cls, data: Any) -> Any:
        if isinstance(data, dict) and cls._REMOVED & data.keys():
            return {key: value for key, value in data.items() if key not in cls._REMOVED}
        return data


class Observed(_Strict):
    kind: Literal["observed"] = "observed"
    queue: QueueSnapshot
    notices: tuple[Item, ...]


class RequestReceived(_Strict):
    kind: Literal["request"] = "request"
    request: Request


class LaneReported(_Strict):
    kind: Literal["lane_report"] = "lane_report"
    lane_id: str
    file: str
    report: LaneReport
    facts: ReportFacts


class LaneReleased(_Strict):
    """保持したレーンの所有登録が消えた（ユーザーが回収した）。番号の予約を解く。  pyfltr: allow-comment"""

    kind: Literal["lane_released"] = "lane_released"
    lane_id: str
    uid: str


class LaneSessionEnded(_Strict):
    kind: Literal["lane_session"] = "lane_session"
    lane_id: str | None = pydantic.Field(
        description="読んだ時点で担当として記録したレーン。Noneは起動の結果の記録前に終わった担当（記録まで持つ）"
    )
    session_id: str
    terminal: bool
    ended_at: float = 0


class LaneOpFinished(_Strict):
    """レーンの操作の結果。  pyfltr: allow-comment

    goneは担当が消えていた、unconfirmedは配送か起動の成否が確定しない、refusedは起動を受け付けなかったと記録で
    確かめた（同じ要求は二度と通らないので、次は新しい要求にする）、pendingは起動中の記録があり次の周期で照会し直す
    ことを表す。
    """

    kind: Literal["lane_op"] = "lane_op"
    lane_id: str
    lane_uid: str
    generation: int
    op: str
    subject: str = pydantic.Field(
        default="", description="操作の対象（配送ID、引き継ぎの前任）。結果を出した操作が今の操作と同じかの照合に使う"
    )
    outcome: Literal["ok", "failed", "gone", "unconfirmed", "refused", "pending"]
    detail: str = ""
    resources: LaneResources | None = pydantic.Field(
        default=None,
        description="操作の後にあったこのレーンの所有登録。相と世代の判定と別に、資源の無いレーンへ記録する",
    )


class JudgmentFinished(_Strict):
    kind: Literal["judgment"] = "judgment"
    judgment_id: str
    outcome: Literal["ok", "invalid", "failed", "timeout"]
    result: Json | None = None
    detail: str = ""


class PublicationCheck(_Strict):
    verdict: Literal["ok", "pending", "failed"]
    detail: str
    tip: str | None = pydantic.Field(default=None, description="CIを確かめた公開先の先端")
    stage: PublicationStage | None = pydantic.Field(
        default=None, description="failedは落ちた工程（push・ci・release）、pendingは待つ工程（push: 到達未確認、ci: CI待ち）"
    )
    reflect: PublishGoal | None = pydantic.Field(
        default=None,
        description="公開・便はokの時、このホストの登録checkoutが追跡するrefならCIを通った先端（反映の目標）。"
        "反映は、反映先が届いた後続の検収済みの目標（繰り上げ先）",
    )


class PublicationObserved(_Strict):
    """公開の担当と公開先の実物の観測。遷移は望む状態と照合して差分を1つだけ積む。  pyfltr: allow-comment"""

    kind: Literal["publication_observed"] = "publication_observed"
    key: str
    pub_uid: str
    session: Literal["running", "ended", "absent", "refused", "unknown"]
    session_id: str | None = None
    detail: str = pydantic.Field(default="", description="起動の記録の診断（refused・unknownの時）")
    check: PublicationCheck | None = pydantic.Field(default=None, description="検収中の公開先の先端とCIの照合")


class PublicationOpFinished(_Strict):
    """公開の操作の結果。今の`publication_rules.ops`に同じ操作がある時だけ畳み込む。  pyfltr: allow-comment"""

    kind: Literal["publication_op"] = "publication_op"
    op: Literal["start_publication", "stop_session"]
    key: str = ""
    pub_uid: str = ""
    session_id: str = ""
    outcome: Literal["ok", "refused", "unconfirmed", "failed"] = pydantic.Field(
        description="ok: 成功。refused: 起動の失敗が記録で確定した。unconfirmed: 起動の成否が確定しない。failed: 停止の失敗"
    )
    detail: str = ""


class CapacityObserved(_Strict):
    """容量の窓を評価する時点の、スケジューラーの外の観測。  pyfltr: allow-comment"""

    kind: Literal["capacity"] = "capacity"
    cpu_pressure: float | None
    usage_headroom: float | None


class ClockTick(_Strict):
    kind: Literal["clock"] = "clock"
    purpose: Literal["report", "select", "overdue"]
    subject: str = ""


class EffectStarted(_Strict):
    kind: Literal["effect_started"] = "effect_started"
    effect_id: str


class EffectFinished(_Strict):
    kind: Literal["effect_finished"] = "effect_finished"
    effect_id: str
    ok: bool
    detail: str = ""


EventBody = Annotated[
    RunStarted
    | Observed
    | RequestReceived
    | LaneReported
    | LaneReleased
    | LaneSessionEnded
    | PublicationObserved
    | PublicationOpFinished
    | CapacityObserved
    | LaneOpFinished
    | JudgmentFinished
    | ClockTick
    | EffectStarted
    | EffectFinished,
    pydantic.Field(discriminator="kind"),
]


class Event(_Strict):
    seq: Annotated[int, pydantic.Field(ge=1)]
    at: float
    key: str
    body: EventBody


class LoopState(_Strict):
    version: Literal[1] = 1
    scheduler_id: str = ""
    mode: Literal["running", "draining", "stopped"] = "running"
    selection_paused: bool = True
    last_seq: int = 0
    lanes: dict[str, Lane] = {}
    judgments: dict[str, PendingJudgment] = {}
    requests: dict[str, Request] = {}
    capacity: Capacity = Capacity()
    queue: QueueSnapshot | None = None
    notices: dict[str, Item] = {}
    launched_merges: tuple[str, ...] = ()
    escalations: dict[str, EscalationLine] = {}
    waiting_responses: dict[str, WaitingResponse] = {}
    recent_decisions: tuple[DecisionLine, ...] = ()
    closed_lanes: tuple[ClosedLane, ...] = pydantic.Field(default=(), description="報告に出す直近の履歴")
    retained: dict[str, RetainedLane] = pydantic.Field(default={}, description="資源を残したレーン（lane_id→予約）")
    selection_hold: str | None = pydantic.Field(default=None, description="選定を保留している理由")
    publications: dict[str, Publication] = {}
    closed_publications: tuple[ClosedPublication, ...] = ()
    publication_failures: dict[str, int] = pydantic.Field(
        default={}, description="公開の失敗の累計（`<鍵>|<目標>|<工程>`→回数）。uidをまたいで再試行の上限に使う"
    )
    reflect_goals: dict[str, PublishGoal] = pydantic.Field(
        default={}, description="検収した公開のうち、反映の証拠がまだ届いていない最新の目標（対象→目標）"
    )
    stopping: tuple[str, ...] = pydantic.Field(default=(), description="止めて終了を確かめる公開の担当の会話")
    held_ends: dict[str, LaneSessionEnded] = pydantic.Field(
        default={}, description="起動の結果を記録する前に読んだ担当の終了（会話ID→終了）。起動の記録で照合する"
    )
    conflicts_at: tuple[float, ...] = pydantic.Field(default=(), description="blocker.kindがconflictの報告の時刻（容量の窓）")
    outbox: dict[str, Effect] = {}
    inflight: dict[str, Effect] = {}
    started_at: float = 0
    last_report_at: float = 0
    last_select_at: float = 0

    def free(self) -> int:
        numbers = LANE_NUMBERS - len(self.lanes.keys() | self.retained.keys())
        return max(0, min(self.capacity.limit() - len(self.lanes), numbers))
