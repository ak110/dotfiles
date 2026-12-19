"""失敗で終わった担当の、追送の配送を判断するための診断。  pyfltr: allow-comment

`atk agents wait`は失敗の終了を待機記録の行に残す時、`error`から例外の種類、送出前の失敗か、`codexErrorInfo`だけを
この鍵で置く（`agents_wait.py`）。process-loopのスーパーバイザーは担当の終了の項目へコピーし、本文が空の失敗でも
オーケストレーターが同じ追送を再送してよいか判断できるようにする（`_atk/loop/supervisor_inbox.py`）。
本文、追送の指示、例外の文面は置かない。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NotRequired, TypedDict

from agent_toolkit._common.diagnostic_redaction import redact_diagnostic_values

JOURNAL_KEY = "delivery_diagnostic"


class DeliveryDiagnostic(TypedDict):
    exceptionType: str
    requestNotSent: NotRequired[object]
    codexErrorInfo: NotRequired[object]


def from_error(error: object) -> DeliveryDiagnostic | None:
    """`error`から配送の判断に要る項目だけを、マスキングを通して返す。項目がなければNoneを返す。  pyfltr: allow-comment"""
    if not isinstance(error, Mapping) or not isinstance(error.get("exceptionType"), str):
        return None
    picked: DeliveryDiagnostic = {"exceptionType": error["exceptionType"]}
    if "requestNotSent" in error:
        picked["requestNotSent"] = error["requestNotSent"]
    if "codexErrorInfo" in error:
        picked["codexErrorInfo"] = error["codexErrorInfo"]
    return redact_diagnostic_values(picked)
