from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, NamedTuple

from selection_readings import Reading, Unresolved


class Check(NamedTuple):
    key: str
    label: str
    reads: tuple[str, ...]


# 書式不良は読める項目の値を無効にしない。各欄を親の型と分けて指定する。  # pyfltr: allow-comment
CHECK_INPUTS = (
    Check("unknown-section", "判断入力の許可欄", ("判断入力の写像",)),
    Check("selection-shape", "選定の型", ("判断入力の写像",)),
    Check("order-shape", "レーン順序の型", ("判断入力の写像",)),
    Check("waiting-shape", "公開待ちの型", ("判断入力の写像",)),
    Check("candidate-uniqueness", "候補名の重複", ("候補原本のWI名",)),
    Check("waiting-first", "公開待ちの各行", ("公開待ちの写像",)),
    Check("waiting-second", "公開待ちの依存先", ("公開待ちの写像", "公開待ちの依存列", "候補原本の依存")),
    Check("wi-row", "選定行の型", ("選定の列",)),
    Check("wi-name", "WI名の型と重複", ("選定の列", "選定の行")),
    Check("wi-assignment", "レーン割当の型", ("選定の列", "選定の行")),
    Check("wi-freshness", "手書きの鮮度", ("選定の列", "選定の行")),
    Check("wi-unknown", "選定行の許可欄", ("選定の列", "選定の行")),
    Check("wi-metadata", "選定行の任意欄", ("選定の列", "選定の行")),
    Check("wi-scope", "候補範囲と既存割当", ("選定の列", "選定の行", "WI名", "候補原本と公開待ち")),
    Check("urgent-facts", "優先着手の根拠", ("候補原本と公開待ち", "候補の優先根拠")),
    Check("order-row", "順序行の型", ("レーン順序の列",)),
    Check("order-unknown", "順序行の許可欄", ("レーン順序の列", "レーン順序の行")),
    Check("order-lane", "順序行のレーンの型と重複", ("レーン順序の列", "レーン順序の行")),
    Check("order-deps", "開始依存の型と重複", ("レーン順序の列", "レーン順序の行")),
    Check("order-self", "自己依存", ("レーン順序の列", "レーン順序の行", "順序行のレーン", "開始依存の文字列列")),
    Check("order-assignment", "順序行と割当の対応", ("レーン順序の列", "レーン順序の行", "順序行のレーン", "割当レーン")),
    Check(
        "order-missing",
        "開始依存の存在",
        ("レーン順序の列", "レーン順序の行", "開始依存の文字列列", "既存・追加・移管元のレーン"),
    ),
    Check("wi-prerequisites", "先行WIとの割当・順序", ("候補原本と公開待ち", "WI名と割当", "候補の先行依存")),
    Check("wi-urgent", "優先着手の順序", ("候補原本と公開待ち", "WI名と割当", "候補の優先順", "優先着手できない理由")),
    Check("wi-bound", "レーン上限", ("候補原本と公開待ち", "WI名と割当")),
    Check("wi-coverage", "割当の不足", ("候補原本と公開待ち", "WI名と割当", "候補の先行依存")),
    Check("order-graph", "開始依存の循環・移管順", ("レーンの割当と状態・移管元", "開始依存の列と順序行のレーン")),
)


class Call(NamedTuple):
    validate: Callable[[], str | Sequence[str] | None]
    unavailable: Collection[str] = ()
    subject: str = ""
    readings: Mapping[str, Reading[Any]] | None = None


class Result(NamedTuple):
    key: str
    executed: bool
    diagnostics: tuple[str, ...]
    missing: tuple[str, ...] = ()


class CheckRun:
    def __init__(self) -> None:
        self.results: list[Result] = []
        self.completed: set[str] = set()

    def evaluate(self, calls: Mapping[str, Sequence[Call]]) -> list[str]:
        registered = {check.key for check in CHECK_INPUTS}
        if calls.keys() - registered or calls.keys() & self.completed:
            raise RuntimeError("選定検査の登録が不正または重複している")
        diagnostics: list[str] = []
        for check in CHECK_INPUTS:
            if check.key not in calls:
                continue
            jobs = calls[check.key] or [Call(lambda: None)]
            for job in jobs:
                readings = job.readings or {}
                if unknown := (set(job.unavailable) | readings.keys()) - set(check.reads):
                    raise RuntimeError(f"{check.key}: 検査表に未登録の入力: {', '.join(sorted(unknown))}")
                unavailable = {field: None for field in job.unavailable}
                unavailable.update(
                    {field: reading.reason for field, reading in readings.items() if isinstance(reading, Unresolved)}
                )
                missing = [field for field in check.reads if field in unavailable]
                if missing:
                    prefix = f"{job.subject}: " if job.subject else ""
                    reason = "、".join(dict.fromkeys(reason for field in missing if (reason := unavailable[field])))
                    message = f"{prefix}検査を省略（{check.label}）: {'・'.join(missing)}を読めない"
                    if reason:
                        message += f"（{reason}）"
                    result = Result(check.key, False, (message,), tuple(missing))
                else:
                    try:
                        messages = job.validate()
                    except ValueError as error:
                        messages = str(error).splitlines()
                    if isinstance(messages, str):
                        messages = [messages]
                    result = Result(check.key, True, tuple(messages or ()))
                self.results.append(result)
                diagnostics.extend(result.diagnostics)
            self.completed.add(check.key)
        return diagnostics

    def assert_complete(self) -> None:
        if missing := {check.key for check in CHECK_INPUTS} - self.completed:
            raise RuntimeError(f"選定検査が未登録: {', '.join(sorted(missing))}")
