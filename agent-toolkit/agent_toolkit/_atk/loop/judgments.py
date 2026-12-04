"""判断の入出力ファイル（`judgments/<judgment_id>/input.json`・`result.json`）の読み書きと検証。  pyfltr: allow-comment

`result.json`は判断担当が`decision-submit`で書き、書いた`atk run-skill`の実行識別子を持つ。
`atk run-skill --result-file`は自分の実行識別子で書かれた正しい形の結果だけを成功と認め、その結果を
スケジューラーが起動時に渡した起動の識別（環境変数`AGENT_TOOLKIT_LOOP_LAUNCH`）と組にして完了記録`confirmed.json`へ写す。
スケジューラーは起動の識別が一致する完了記録だけを回収するので、別の実行や失敗した実行の`result.json`は適用されない。
"""

from __future__ import annotations

import json
import pathlib
import re
import time
from typing import Any

import pydantic

from agent_toolkit._atk.loop import model
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write


class DecisionError(ValueError):
    def __init__(self, summary: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__("\n".join((summary, *(f"- {problem}" for problem in problems))))
        self.summary = summary
        self.problems = problems


def root() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop" / "judgments"


def directory(judgment_id: str) -> pathlib.Path:
    if re.fullmatch(model.JUDGMENT_ID_PATTERN, judgment_id) is None:
        raise DecisionError(f"判断の識別子の形が誤り: {judgment_id!r}（英小文字・数字・ハイフンで80文字まで）")
    return root() / judgment_id


def input_path(judgment_id: str) -> pathlib.Path:
    return directory(judgment_id) / "input.json"


def result_path(judgment_id: str) -> pathlib.Path:
    return directory(judgment_id) / "result.json"


def confirmed_path(judgment_id: str) -> pathlib.Path:
    return directory(judgment_id) / "confirmed.json"


def write_input(value: model.SelectInput | model.AcceptInput | model.CommentInput | model.EscalateInput) -> pathlib.Path:
    path = input_path(value.judgment_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(value.model_dump_json(indent=2))
    return path


def read_input(judgment_id: str) -> model.SelectInput | model.AcceptInput | model.CommentInput | model.EscalateInput:
    path = input_path(judgment_id)
    try:
        value = model.JUDGMENT_INPUT.validate_json(path.read_bytes())
    except FileNotFoundError:
        raise DecisionError(f"判断{judgment_id}の入力が無い: {path}") from None
    except pydantic.ValidationError as error:
        raise DecisionError(f"判断{judgment_id}の入力の形が誤り: {path}", problems(error)) from None
    if value.judgment_id != judgment_id:
        raise DecisionError(f"入力の判断の識別子が置き場所と異なる: {value.judgment_id}（置き場所: {judgment_id}）")
    return value


def result_schema(kind: model.JudgmentKind) -> dict[str, Any]:
    return model.RESULT_TYPES[kind].model_json_schema()


def validate_result(
    source: model.SelectInput | model.AcceptInput | model.CommentInput | model.EscalateInput, data: object
) -> model.SelectResult | model.AcceptResult | model.CommentResult | model.EscalateResult:
    try:
        return model.RESULT_TYPES[source.kind].model_validate(data, context={"input": source})
    except pydantic.ValidationError as error:
        raise DecisionError(f"{source.kind}の結果の形が誤り", problems(error)) from None


def submit(judgment_id: str, text: str, *, run_id: str | None, now: float | None = None) -> pathlib.Path:
    source = read_input(judgment_id)
    try:
        data = json.loads(text)
    except ValueError as error:
        raise DecisionError("結果がJSONとして読めない", (str(error),)) from None
    result = validate_result(source, data)
    envelope = model.JudgmentResult(
        judgment_id=judgment_id,
        kind=source.kind,
        run_id=run_id,
        submitted_at=time.time() if now is None else now,
        result=result.model_dump(mode="json"),
    )
    path = result_path(judgment_id)
    atomic_write(path, envelope.model_dump_json(indent=2))
    return path


def read_result(
    judgment_id: str, *, run_id: str
) -> model.SelectResult | model.AcceptResult | model.CommentResult | model.EscalateResult:
    return _verified(judgment_id, _envelope(result_path(judgment_id)), run_id)[1]


def confirm(judgment_id: str, *, run_id: str, launch: str | None) -> pathlib.Path:
    envelope, _ = _verified(judgment_id, _envelope(result_path(judgment_id)), run_id)
    path = confirmed_path(judgment_id)
    atomic_write(path, model.JudgmentConfirmed(launch=launch, envelope=envelope).model_dump_json(indent=2))
    return path


def read_confirmed(
    judgment_id: str, *, launch: str
) -> model.SelectResult | model.AcceptResult | model.CommentResult | model.EscalateResult:
    path = confirmed_path(judgment_id)
    try:
        record = model.JudgmentConfirmed.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        raise DecisionError(f"判断{judgment_id}の完了記録が無い（run-skillが結果を検証していない）: {path}") from None
    except pydantic.ValidationError as error:
        raise DecisionError(f"判断{judgment_id}の完了記録の形が誤り: {path}", problems(error)) from None
    if record.launch != launch or record.envelope.run_id is None:
        raise DecisionError(f"判断{judgment_id}の完了記録はこの起動のものではない: {path}")
    return _verified(judgment_id, record.envelope, record.envelope.run_id)[1]


def _envelope(path: pathlib.Path) -> model.JudgmentResult:
    try:
        return model.JudgmentResult.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        raise DecisionError(f"判断の結果が無い: {path}") from None
    except pydantic.ValidationError as error:
        raise DecisionError(f"判断の結果ファイルの形が誤り: {path}", problems(error)) from None


def _verified(
    judgment_id: str, envelope: model.JudgmentResult, run_id: str
) -> tuple[model.JudgmentResult, model.SelectResult | model.AcceptResult | model.CommentResult | model.EscalateResult]:
    source = read_input(judgment_id)
    if envelope.judgment_id != judgment_id or envelope.kind != source.kind:
        raise DecisionError(f"結果の判断（{envelope.judgment_id}、{envelope.kind}）が入力（{judgment_id}）と異なる")
    if envelope.run_id != run_id:
        raise DecisionError(f"判断{judgment_id}の結果は別の実行（{envelope.run_id}）が書いた")
    return envelope, validate_result(source, envelope.result)


def problems(error: pydantic.ValidationError) -> tuple[str, ...]:
    lines = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item["loc"]) or "(全体)"
        message = item["msg"].removeprefix("Value error, ")
        received = json.dumps(item.get("input"), ensure_ascii=False, default=str)
        if len(received) > 120:
            received = received[:120] + "…"
        lines.append(f"{location}: {message}（受け取った値: {received}）")
    return tuple(lines)
