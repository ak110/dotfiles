from __future__ import annotations

import enum
import pathlib
from typing import Any, Literal, Self, cast

import pydantic

from agent_toolkit._common import session_registry, session_review_storage
from agent_toolkit._common.session_review_storage import BatchStatus, key, write


class LaunchStatus(enum.StrEnum):
    STARTING = "starting"
    ACCEPTED = "accepted"
    SETTLED = "settled"
    NOTIFIED = "notified"


class LaunchAttempt(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", frozen=True)
    status: LaunchStatus
    manifest_path: str | None = None
    exited: pydantic.StrictBool = False
    exit_code: pydantic.StrictInt | None = None
    owner: session_registry.ProcessIdentity | None = None
    process: session_registry.ProcessIdentity | None = None

    @pydantic.model_validator(mode="after")
    def check_receipt(self) -> Self:
        if (self.status == LaunchStatus.ACCEPTED) != bool(self.manifest_path):
            raise ValueError("起動試行の受付状態とマニフェストが一致しない")
        return self

    def save(self, path: pathlib.Path) -> None:
        write(path, self.model_dump(mode="json", exclude_unset=True))

    def receipt(self, manifest: pathlib.Path | None) -> LaunchAttempt:
        if self.status != LaunchStatus.STARTING:
            return self
        return LaunchAttempt.model_validate(
            {
                **self.model_dump(exclude_unset=True),
                "status": LaunchStatus.ACCEPTED if manifest is not None else LaunchStatus.SETTLED,
                "manifest_path": str(manifest) if manifest else None,
            }
        )

    def notify(self) -> LaunchAttempt:
        if self.status != LaunchStatus.STARTING:
            raise ValueError("受付終了した試行は失敗通知できない")
        return LaunchAttempt.model_validate({**self.model_dump(exclude_unset=True), "status": LaunchStatus.NOTIFIED})


class ReviewBatch(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", frozen=True, strict=True)
    status: BatchStatus
    run_id: str
    targets: list[PendingGeneration]
    prepared: list[dict[str, Any]] = pydantic.Field(default_factory=list)
    analysis_succeeded: bool = False
    report_notes: str | None = None
    report_synced: bool = False
    failure_key: str | None = None
    error: str | None = None
    usage_resume_at: float | None = None

    @pydantic.model_validator(mode="after")
    def check_failure(self) -> Self:
        if self.status == BatchStatus.FAILED and (not self.failure_key or not self.error):
            raise ValueError("失敗バッチにfailure_keyまたはerrorが無い")
        if self.status == BatchStatus.USAGE_LIMIT_PAUSED and self.usage_resume_at is None:
            raise ValueError("利用上限で中断したバッチに再開予定時刻が無い")
        return self


class ScopeEntry(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", frozen=True, strict=True)
    path: str
    through_line: int = pydantic.Field(ge=0)
    digest: str


class ReviewedScope(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", frozen=True, strict=True)
    version: Literal[1]
    records: dict[str, ScopeEntry]


class PendingGeneration(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow", frozen=True, strict=True)
    generation: str
    key: str
    host: session_review_storage.PendingHost
    session_id: str
    failure_key: str | None = None
    failure_unreported: bool = False

    @pydantic.model_validator(mode="after")
    def check_failure(self) -> Self:
        if self.failure_unreported and not self.failure_key:
            raise ValueError("未報告の失敗にfailure_keyが無い")
        if self.key != key(self.host, self.session_id):
            raise ValueError("待ち世代の会話識別子が一致しない")
        return self

    def payload(self) -> session_review_storage.PendingTarget:
        return cast(session_review_storage.PendingTarget, self.model_dump(mode="json", exclude_unset=True))
