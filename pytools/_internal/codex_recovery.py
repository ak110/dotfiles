from __future__ import annotations

import copy
import dataclasses
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_CONTINUATION = (
    '<atk-auto source="dotfiles" kind="daemon-recovery">'
    "ローカルデーモンの再起動後に同じ会話を自動再開した。"
    "保存された元の要求・作業記録と未回収の子孫の結果を確認し、未完了の仕事を続行してください。"
    "実行済み操作は結果を確認してから扱い、応答喪失だけを理由に再実行しないでください。"
    "</atk-auto>"
)
_RESUME_FIELDS = frozenset(
    {
        "model",
        "modelProvider",
        "cwd",
        "config",
        "baseInstructions",
        "developerInstructions",
        "personality",
        "serviceTier",
    }
)


class _Thread(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str
    cwd: str
    model: str | None = None
    model_provider: str | None = Field(default=None, alias="modelProvider")


class _ThreadResult(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    thread: _Thread


class _ThreadStatus(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    type: str | None = None


class _ResumeThread(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str
    cwd: str
    status: _ThreadStatus | None = None


class _TurnSummary(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str
    status: str | None = None


THREAD_METHODS = frozenset({"thread/start", "thread/resume", "thread/fork"})


def recovery_fields(params: Mapping[str, object]) -> dict[str, object]:
    # 権限は会話中に変わるため、Codexが復元した設定を起動時の値で上書きしない。 pyfltr: allow-comment(判断の理由)
    result = copy.deepcopy(dict(params))
    for key in ("approvalPolicy", "approvalsReviewer", "sandbox", "sandboxPolicy", "permissions"):
        result.pop(key, None)
    config = result.get("config")
    if isinstance(config, dict):
        for key in ("approval_policy", "approvals_reviewer", "sandbox_mode", "default_permissions"):
            config.pop(key, None)
    return result


@dataclasses.dataclass(frozen=True)
class ResumeStartup:
    thread_id: str
    cwd: str
    fields: dict[str, object] = dataclasses.field(default_factory=dict)

    def to_params(self) -> dict[str, object]:
        result = recovery_fields(self.fields)
        result["threadId"] = self.thread_id
        result["cwd"] = self.cwd
        return result


@dataclasses.dataclass(frozen=True)
class UnselectedConversation:
    pass


@dataclasses.dataclass(frozen=True)
class SelectedConversation:
    thread_id: str
    cwd: str


@dataclasses.dataclass(frozen=True)
class RunningTurn:
    thread_id: str
    cwd: str
    turn_id: str


@dataclasses.dataclass(frozen=True)
class CompletedTurn:
    thread_id: str
    cwd: str
    turn_id: str


@dataclasses.dataclass(frozen=True)
class InterruptedConversation:
    thread_id: str
    cwd: str
    turn_id: str | None


type ConversationState = UnselectedConversation | SelectedConversation | RunningTurn | CompletedTurn | InterruptedConversation


@dataclasses.dataclass
class ConversationRecovery:
    _conversation: ConversationState = dataclasses.field(default_factory=UnselectedConversation, init=False)
    initialize: dict[str, object] | None = None
    _pending: dict[str | int, dict[str, object]] = dataclasses.field(default_factory=dict)
    _startup: ResumeStartup | None = None
    _turn: dict[str, object] = dataclasses.field(default_factory=dict)

    @property
    def conversation(self) -> ConversationState:
        return self._conversation

    @property
    def thread_id(self) -> str | None:
        return None if isinstance(self._conversation, UnselectedConversation) else self._conversation.thread_id

    @property
    def cwd(self) -> str | None:
        return None if isinstance(self._conversation, UnselectedConversation) else self._conversation.cwd

    def restore_running_turn(self, original: RunningTurn) -> bool:
        selected = self._conversation
        if isinstance(selected, (UnselectedConversation, InterruptedConversation)):
            return False
        self._conversation = RunningTurn(selected.thread_id, selected.cwd, original.turn_id)
        return True

    def observe_client(self, message: Mapping[str, Any]) -> None:
        method, params = message.get("method"), message.get("params")
        if not isinstance(params, dict):
            return
        if method == "initialize":
            self.initialize = copy.deepcopy(params)
        identifier = message.get("id")
        # Codexは会話とは別にタイトル生成などの一時的なスレッドを作るため、それらと同じcwdの別会話を
        # 再開の対象と取り違えないよう、実際の開始・再開の応答のIDで会話を選ぶ。 pyfltr: allow-comment(判断の理由)
        if (
            method in THREAD_METHODS
            and not params.get("ephemeral")
            and (method == "thread/resume" or params.get("threadSource") in {None, "user"})
            and isinstance(identifier, (str, int))
            and not isinstance(identifier, bool)
        ):
            self._pending[identifier] = copy.deepcopy(params)
        if params.get("threadId") != self.thread_id or self.thread_id is None:
            return
        if method == "turn/start":
            self._turn = copy.deepcopy(params)
            if isinstance(self._conversation, InterruptedConversation):
                selected = self._conversation
                self._conversation = (
                    SelectedConversation(selected.thread_id, selected.cwd)
                    if selected.turn_id is None
                    else CompletedTurn(selected.thread_id, selected.cwd, selected.turn_id)
                )
        if method in {"turn/interrupt", "thread/unsubscribe"}:
            selected = self._conversation
            assert not isinstance(selected, UnselectedConversation)
            self._conversation = InterruptedConversation(
                selected.thread_id, selected.cwd, None if isinstance(selected, SelectedConversation) else selected.turn_id
            )

    def observe_server(self, message: Mapping[str, Any]) -> None:
        identifier = message.get("id")
        request = self._pending.pop(identifier, None) if isinstance(identifier, (str, int)) else None
        if request is not None and "result" in message:
            result = _ThreadResult.model_validate(message["result"])
            self._conversation = SelectedConversation(result.thread.id, result.thread.cwd)
            fields: dict[str, object] = {key: value for key, value in request.items() if key in _RESUME_FIELDS}
            for key, value in result.thread.model_dump(by_alias=True).items():
                if key in {"model", "modelProvider"} and value is not None:
                    fields[key] = value
            self._startup = ResumeStartup(result.thread.id, result.thread.cwd, fields)
            self._turn.clear()
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != self.thread_id or self.thread_id is None:
            return
        turn = params.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
            return
        selected = self._conversation
        assert not isinstance(selected, UnselectedConversation)
        if message.get("method") == "turn/started" and not isinstance(selected, InterruptedConversation):
            self._conversation = RunningTurn(selected.thread_id, selected.cwd, turn["id"])
        if message.get("method") == "turn/completed" and isinstance(selected, RunningTurn) and turn["id"] == selected.turn_id:
            self._conversation = CompletedTurn(selected.thread_id, selected.cwd, selected.turn_id)

    def resume_parameters(self) -> dict[str, object]:
        if self.thread_id is None or self._startup is None:
            raise RuntimeError("Codexの会話IDを取得していないため、自動再開できない")
        return self._startup.to_params()

    def continuation_parameters(
        self, thread: Mapping[str, object], turns: Sequence[Mapping[str, object]]
    ) -> dict[str, object] | None:
        validated_thread = _ResumeThread.model_validate(thread)
        if validated_thread.id != self.thread_id or validated_thread.cwd != self.cwd:
            raise RuntimeError("再開したCodexの会話IDまたは作業ディレクトリが元の実行と一致しない")
        selected = self._conversation
        if not isinstance(selected, RunningTurn) or not turns:
            return None
        latest_turn = _TurnSummary.model_validate(turns[0])
        if latest_turn.id != selected.turn_id:
            return None
        if validated_thread.status is not None and validated_thread.status.type == "active":
            return None
        if latest_turn.status in {"completed", "failed"}:
            self._conversation = CompletedTurn(selected.thread_id, selected.cwd, selected.turn_id)
            return None
        result = recovery_fields(self._turn)
        result.update(
            threadId=self.thread_id,
            cwd=self.cwd,
            clientUserMessageId=str(uuid.uuid4()),
            input=[{"type": "text", "text": _CONTINUATION}],
        )
        return result
