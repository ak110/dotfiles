"""process-loopの判断（select・accept・comment・escalate）の入力と出力の型。  pyfltr: allow-comment

スケジューラーが`input.json`を書き、判断担当が`atk wi process-loop decision-submit`で出力を返す。
出力の形の誤りはCLIとスケジューラーの両方がこの型で検出する。
入力のうちレーン・報告・キューの行はS2で型を定めるまで、スケジューラーが組んだJSONの値として受け取る。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

import pydantic

JudgmentKind = Literal["select", "accept", "comment", "escalate"]
JUDGMENT_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,79}$"

JudgmentId = Annotated[str, pydantic.Field(pattern=JUDGMENT_ID_PATTERN)]
Text = Annotated[str, pydantic.Field(min_length=1, max_length=2000)]
Summary = Annotated[str, pydantic.Field(min_length=1, max_length=800)]
Json = dict[str, Any]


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
    text: Annotated[str, pydantic.Field(min_length=1, max_length=20000)]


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


class _Input(_Strict):
    version: Literal[1] = 1
    judgment_id: JudgmentId
    created_at: float


class SelectInput(_Input):
    kind: Literal["select"]
    queue: list[Json]
    lanes: list[Json]
    free: Annotated[int, pydantic.Field(ge=0)]
    qcd: Json
    recent_decisions: list[Json] = []


class AcceptInput(_Input):
    kind: Literal["accept"]
    stage: Literal["plan", "integration"]
    lane: Json
    report: Json
    diff_stat: str
    checks: Json
    plan_files: list[str] = []
    review_records: list[str] = []


class CommentInput(_Input):
    kind: Literal["comment"]
    request: Json
    report: Json | None
    state: Json
    allowed_actions: Annotated[list[ActionKind], pydantic.Field(min_length=1)]


class EscalateProblem(_Strict):
    kind: Text
    lane_id: str | None
    detail: Text
    attempts: Annotated[int, pydantic.Field(ge=0)]


class EscalateInput(_Input):
    kind: Literal["escalate"]
    problem: EscalateProblem
    state: Json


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
