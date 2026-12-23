"""`send_message`の配送IDの記録。受理の前に予約として永続化し、配送の結果で確定・取消・結果不明にする。  pyfltr: allow-comment

同じ配送IDは一度しか配送しない。確定済みは`reply_duplicate`、予約のまま（受理と確定の間でサーバーが落ちた）か
結果不明（`reply_ambiguous`）のIDは配送せず`reply_ambiguous`を返す。呼出元は照合できるまで保留する。
送出前と確定した未配送（`not_delivered`）のIDは、同じIDで再送できる。
呼び出し元が去った後に確定した値は、確定した段階と根拠を添えて`{"mark", "stage", "reason"}`で持つ。
起こしは再試行ごとに別の配送IDを使い、予約時の試行識別子を結果にも残す。
記録は委譲のルートの状態ディレクトリに会話ごとに置き、更新できなかった起こしの確証もルートの削除と共に消える。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import pathlib
from collections.abc import Generator
from typing import TYPE_CHECKING, Any, Literal, NewType, NotRequired, ReadOnly, TypedDict, cast

from filelock import FileLock

from agent_toolkit._agents_server import service_forward_delivery, shared_layout
from agent_toolkit._agents_server.session_errors import ActionableTimeoutError
from agent_toolkit._common import delivery_class
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state_resume import ResumeDelivery

Mark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]


class _Settlement(TypedDict):
    mark: Mark
    attempt: NotRequired[str]
    stage: NotRequired[str]
    reason: NotRequired[str]


_Reservation = NewType("_Reservation", str)

type _Marks = dict[str, Mark | _Reservation | _Settlement]


class DeliveryResponse(TypedDict):
    delivery: ReadOnly[ResumeDelivery | Literal["steered", "queued", "reply_duplicate", "reply_handoff_required"]]
    label: NotRequired[ReadOnly[str | None]]
    error: NotRequired[object]
    delivery_evidence: NotRequired[dict[str, str]]


_MARKS = frozenset({"reserved", "accepted", "unconfirmed", "not_delivered"})
_ACCEPTED = frozenset({"reply_started", "steered", "queued"})
RESEND_ACTION = "同じ本文と配送IDで`send_message`を再実行する"
_CHECK_ACTION = "同じ指示を再送せず、`show`と`atk agents wait`で受理の根拠を確認する"
RECEIPT_ACTION: dict[Mark, str] = {
    "accepted": "同じ指示を再送せず、`atk agents wait`で結果を受け取る",
    "not_delivered": RESEND_ACTION,
    "unconfirmed": _CHECK_ACTION,
    "reserved": _CHECK_ACTION,
}


def absent(delivery_id: str) -> dict[str, str]:
    return {
        "delivery_id": delivery_id,
        "mark": "not_delivered",
        "stage": "not_received",
        "reason": "この配送IDの記録がありません",
        "next_action": RESEND_ACTION,
    }


ISSUED: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar("delivery_issued", default=None)
"""追送を会話か再開へ渡す処理へ進んだかの印。取り消しと失敗を未配送と確定できるかの判定に使う。  pyfltr: allow-comment"""


def before_send_error(stage: str, error: BaseException | str) -> dict[str, Any]:
    reason = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    detail = redact_secrets(f"{stage}: {reason}")
    return {"requestNotSent": True, "beforeSendReason": " ".join(detail.splitlines())[:500]}


def mark_issued() -> None:
    if (issued := ISSUED.get()) is not None:
        issued[0] = True


def undetermined_timeout(session_id: str, delivery_id: str | None) -> ActionableTimeoutError:
    suffix = f" (delivery_id={delivery_id})" if delivery_id else ""
    return ActionableTimeoutError(
        f"send_message timed out: {session_id}; delivery is undetermined{suffix}",
        next_action=service_forward_delivery.send_message_uncertain_action(delivery_id, session_id),
    )


class DeliveryRecords:
    """会話ごとの配送IDの記録。予約と結果の更新は同じ試行にだけ適用する。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path | None) -> None:
        self.directory = directory
        self.memory: dict[str, _Marks] = {}

    @classmethod
    def under(cls, root_session_id: str | None, state_root: pathlib.Path | None) -> DeliveryRecords:
        if root_session_id is None:
            return cls(None)
        return cls(shared_layout.status_directory(root_session_id, state_root) / "deliveries")

    @staticmethod
    def _mark(value: object) -> Mark:
        if isinstance(value, dict):
            value = value.get("mark")
        if isinstance(value, str) and value.startswith("reserved:"):
            return "reserved"
        return cast("Mark", value) if isinstance(value, str) and value in _MARKS else "unconfirmed"

    @staticmethod
    def _reservation(attempt: str | None) -> Literal["reserved"] | _Reservation:
        return "reserved" if attempt is None else _Reservation(f"reserved:{attempt}")

    def _lock(self, session_id: str) -> contextlib.AbstractContextManager[object]:
        path = self._path(session_id)
        if path is None:
            return contextlib.nullcontext()
        path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(path.with_suffix(".lock"), timeout=10)

    def known(self, session_id: str, delivery_id: str) -> Mark | None:
        """書き込まず、同じ宛先と配送IDの状態を返す。  pyfltr: allow-comment"""
        marks = self._read(session_id)
        return self._mark(marks[delivery_id]) if delivery_id in marks else None

    def evidence(self, session_id: str, delivery_id: str) -> dict[str, str] | None:
        """書き込まず、確定した段階と根拠（`stage`・`reason`）を返す。記録していなければNoneを返す。  pyfltr: allow-comment"""
        value = self._read(session_id).get(delivery_id)
        if not isinstance(value, dict):
            return None
        return {key: value[key] for key in ("stage", "reason") if isinstance(value.get(key), str)}

    def receipt(self, session_id: str, delivery_id: str) -> dict[str, str] | None:
        """状態を変えずに確定区分・根拠・次の操作を返す。  pyfltr: allow-comment"""
        marks = self._read(session_id)
        value = marks.get(delivery_id)
        attempt = delivery_class.wake_attempt(delivery_id)
        if attempt and value == self._reservation(attempt) and self.directory:
            try:
                saved = json.loads(self._recovery_path(session_id, attempt).read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
            else:
                if (
                    isinstance(saved, dict)
                    and saved.get("delivery_id") == delivery_id
                    and saved.get("session") == session_id
                    and saved.get("attempt") == attempt
                ):
                    value = saved
        return self._receipt(value) if value is not None else None

    def lookup(self, session_id: str, delivery_id: str) -> dict[str, str]:
        """`show`向けに配送IDの照会結果を返す。未記録は未到達（`not_delivered`）として返す。  pyfltr: allow-comment"""
        receipt = self.receipt(session_id, delivery_id)
        if receipt is not None:
            return {"delivery_id": delivery_id, **receipt}
        return absent(delivery_id)

    def _recovery_path(self, session_id: str, attempt: str) -> pathlib.Path:
        assert self.directory is not None
        return self.directory / f"{session_id}.{attempt}.receipt"

    @classmethod
    def _receipt(cls, value: object) -> dict[str, str]:
        mark = cls._mark(value)
        receipt = {"mark": mark, "next_action": RECEIPT_ACTION[mark]}
        if isinstance(value, dict):
            receipt.update({key: value[key] for key in ("stage", "reason", "attempt") if isinstance(value.get(key), str)})
            if mark == "not_delivered" and "attempt" in receipt:
                receipt["next_action"] = "手動で再送せず、スーパーバイザーの次の点検で新しい配送IDによる再試行を待つ"
        return receipt

    def reserve(self, session_id: str, delivery_id: str, *, attempt: str | None = None) -> Mark | None:
        with self._lock(session_id):
            marks = self._read(session_id)
            if delivery_id in marks and (
                delivery_class.wake_attempt(delivery_id) or self._mark(marks[delivery_id]) != "not_delivered"
            ):
                return self._mark(marks[delivery_id])
            self._write(session_id, {**marks, delivery_id: self._reservation(attempt)})
            return None

    @contextlib.contextmanager
    def before_wake(self, session_id: str, delivery_id: str, attempt: str) -> Generator[None]:
        """起こしの送出処理に入る前の中断だけを未配送とする。  pyfltr: allow-comment"""
        try:
            yield
        except BaseException:
            self.not_delivered(session_id, delivery_id, attempt)
            raise

    def record_before_admission(self, session_id: str, delivery_id: str, attempt: str) -> None:
        self.settle(
            session_id,
            delivery_id,
            "not_delivered",
            attempt=attempt,
            stage="before_admission",
            reason="起動枠が許可される前に呼び出し元が去った",
        )

    def record_delivery_response(
        self, session_id: str, delivery_id: str, attempt: str | None, response: DeliveryResponse, *, codex: bool
    ) -> None:
        delivery = response["delivery"]
        error = response.get("error")
        stage = reason = None
        if delivery == "reply_failed" and isinstance(error, dict) and error.get("requestNotSent") is True:
            delivery, stage = "not_delivered", "before_send"
            reason = error.get("beforeSendReason") or "今回の要求を書き込む前に接続の検査で失敗した"
            if codex:
                logging.getLogger("agent-toolkit.agents-server.codex").warning(
                    "before_send session_id=%s delivery_id=%s reason=%s", session_id, delivery_id, reason
                )
        elif codex and delivery in {"reply_started", "steered"}:
            stage, reason = "accepted", "応答で追送の受理を確認した"
        elif codex and delivery == "reply_ambiguous":
            stage, reason = "after_send", "追送の送出を否定できず、受理も確認できなかった"
        receipt = self.settle(session_id, delivery_id, delivery, attempt=attempt, stage=stage, reason=reason)
        if stage is not None and receipt is not None:
            response["delivery_evidence"] = receipt

    def settle_interrupted(self, session_id: str, delivery_id: str, attempt: str, *, issued: bool) -> None:
        """会話へ渡す前の取り消し・失敗は未配送、渡す途中の取り消しは結果不明として確定する。  pyfltr: allow-comment"""
        if issued:
            reason = "会話へ渡す途中で処理が取り消され、受理を照合できなかった"
            self.settle(session_id, delivery_id, "reply_ambiguous", attempt=attempt, stage="after_send", reason=reason)
        else:
            reason = "会話へ渡す前に処理が取り消されたか失敗した"
            self.settle(session_id, delivery_id, "not_delivered", attempt=attempt, stage="before_send", reason=reason)

    def not_delivered(self, session_id: str, delivery_id: str, attempt: str) -> None:
        self.settle(session_id, delivery_id, "not_delivered", attempt=attempt)

    def record_held_not_delivered(self, session_id: str, delivery_id: str, *, stage: str, reason: str) -> dict[str, str]:
        with self._lock(session_id):
            marks = dict(self._read(session_id))
            wake = delivery_class.wake_attempt(delivery_id)
            record: _Settlement = {"mark": "not_delivered", "stage": stage, "reason": reason}
            if wake is not None:
                record["attempt"] = wake
            marks[delivery_id] = record
            self._write(session_id, marks)
            return self._receipt(record)

    def settle(
        self,
        session_id: str,
        delivery_id: str,
        delivery: str | None,
        *,
        attempt: str | None = None,
        stage: str | None = None,
        reason: str | None = None,
    ) -> dict[str, str] | None:
        with self._lock(session_id):
            marks = dict(self._read(session_id))
            wake = delivery_class.wake_attempt(delivery_id)
            if wake is not None and wake != attempt:
                return None
            if attempt is not None and marks.get(delivery_id) != self._reservation(attempt):
                return None
            mark: Mark | None = None
            if delivery in _ACCEPTED:
                mark = "accepted"
            elif delivery == "reply_ambiguous":
                mark = "unconfirmed"
            elif delivery == "not_delivered":
                mark = "not_delivered"
            if wake is not None:
                if self.directory and self._recovery_path(session_id, wake).exists():
                    return None
                result: _Settlement = {"mark": mark or "unconfirmed", "attempt": wake}
                if stage and reason:
                    result.update(stage=stage, reason=reason)
                try:
                    self._write(session_id, {**marks, delivery_id: result})
                except OSError:
                    if self.directory is None or mark not in ("accepted", "not_delivered"):
                        raise
                    # 予約を上書きできないときも、同じ予約からだけ照合できる確証を残す。  # pyfltr: allow-comment
                    atomic_write(
                        self._recovery_path(session_id, wake),
                        json.dumps(dict(result, session=session_id, delivery_id=delivery_id)),
                        fsync=True,
                    )
                return self._receipt(result)
            if mark is None:
                marks.pop(delivery_id, None)
            elif stage is not None and reason is not None:
                marks[delivery_id] = {"mark": mark, "stage": stage, "reason": reason}
            else:
                marks[delivery_id] = mark
            self._write(session_id, marks)
            return self._receipt(marks[delivery_id]) if mark is not None else None

    def _path(self, session_id: str) -> pathlib.Path | None:
        return None if self.directory is None else self.directory / f"{session_id}.json"

    def _read(self, session_id: str) -> _Marks:
        path = self._path(session_id)
        if path is None:
            return self.memory.get(session_id, {})
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict):
            raise ValueError("配送管理表の書式を解釈できない")
        return value

    def _write(self, session_id: str, marks: _Marks) -> None:
        path = self._path(session_id)
        if path is None:
            self.memory[session_id] = marks
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(marks, ensure_ascii=False), fsync=True)
