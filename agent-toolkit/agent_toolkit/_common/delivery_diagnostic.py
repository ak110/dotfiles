"""失敗で終わった担当の、追送の配送を判断するための診断。
`atk agents wait`は失敗の終了を待機記録の行に残す時、`error`から例外の種類、送出前の失敗か、`codexErrorInfo`だけをこ
の鍵で置く（`agents_wait.py`）。
process-loopのスーパーバイザーは担当の終了の項目へコピーし、本文が空の失敗でもオーケストレーターが同じ追送を再送して
よいか判断できるようにする（`_atk/loop/supervisor_inbox.py`）。 pyfltr: allow-comment(連動先)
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
    if not isinstance(error, Mapping) or not isinstance(error.get("exceptionType"), str):
        return None
    picked: DeliveryDiagnostic = {"exceptionType": error["exceptionType"]}
    if "requestNotSent" in error:
        picked["requestNotSent"] = error["requestNotSent"]
    if "codexErrorInfo" in error:
        picked["codexErrorInfo"] = error["codexErrorInfo"]
    return redact_diagnostic_values(picked)
