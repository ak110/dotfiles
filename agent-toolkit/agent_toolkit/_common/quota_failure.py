"""利用上限・残高不足による失敗の判定情報。  pyfltr: allow-comment

agents_serverは失敗で終わったsessionの`error`をこのモジュールで分類し、結果が未回収の間は`atk agents show`の
`quota_failure`（`status_file.py`）へ、回収の後は回収した待機が追記する待機記録の行（`agents_wait.py`）へ出す。
process-loopのスーパーバイザーはそのどちらか（なければ`error`）を同じ分類で読み、
失敗に数えるか、待つか、拒否されたengineを外して後任を起動するかを決める（`_atk/loop/supervisor.py`）。
公開する欄は失敗の種類、接続ごとの理由と待機の判断、解除予定、上限の種類に限り、本文や資格情報を含めない。
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from collections.abc import Mapping
from typing import Final, Literal, NotRequired, TypedDict, cast

USAGE_LIMIT: Final = "usage_limit"
"""利用上限（Claudeの5時間・週次の枠、Codexの`usageLimitExceeded`）。  pyfltr: allow-comment"""
CREDIT_SHORTAGE: Final = "api_credits"
"""APIの残高不足。  pyfltr: allow-comment"""
AUTHENTICATION: Final = "authentication"
CODEX_UNAUTHORIZED = "unauthorized"
"""Codexの`codexErrorInfo`が認証の失敗を示す値。  pyfltr: allow-comment"""
_AUTHENTICATION_STATUS = frozenset({401, 403})
_AUTHENTICATION_MARKERS = ("authentication_error", "invalid_api_key", "not logged in")
_AUTHENTICATION_REASON_MARKERS = (*_AUTHENTICATION_MARKERS, "unauthorized")
REASONS = frozenset({USAGE_LIMIT, CREDIT_SHORTAGE, AUTHENTICATION})

JOURNAL_KEY: Final = "quota_failure"
"""失敗で終わったsessionの判定を、`atk agents show`の行と待機記録の行に載せる鍵。  pyfltr: allow-comment

結果の回収の前は状態ファイルの行（`show`）に、回収の後は回収した待機が追記した待機記録の行に残る。
"""
CONNECTION_DETAILS_KEY = "connectionDetails"
"""Claudeの全接続候補の不成立の`error`に、接続ごとの判定を構造化して載せる鍵（`resume_waits.py`が書く）。

pyfltr: allow-comment
"""

CREDIT_SHORTAGE_MARKERS = (
    "credit balance is too low",
    "credit balance too low",
    "billing_error",
    "insufficient credits",
)
_USAGE_LIMIT_PATTERN = re.compile(r"usage ?limit|usage_limit|hit your (?:[a-z-]+ )?limit|out of usage credits")
"""利用上限の本文の印。`You've hit your weekly limit`のように間に種類の語を置いた文言も含める。  pyfltr: allow-comment

一時的な流量制限の429（`rate_limit_error`など）はこの印を持たないため、利用上限と分類しない。
"""


type FailureKind = Literal["usage_limit", "api_credits"]
type ConnectionReason = FailureKind | Literal["authentication"]


class PublicConnection(TypedDict):
    reason: ConnectionReason
    waits: bool
    limit_type: NotRequired[str]
    resets_at: NotRequired[str]
    api_error_status: NotRequired[int]


class PublicFailure(TypedDict):
    kind: FailureKind
    waits: bool
    limit_type: NotRequired[str]
    resets_at: NotRequired[str]
    engine: NotRequired[str]
    connections: NotRequired[dict[str, PublicConnection]]


class Authentication(TypedDict):
    kind: Literal["authentication"]


class StatusField(TypedDict):
    quota_failure: NotRequired[PublicFailure | Authentication]


@dataclasses.dataclass(frozen=True)
class Connection:
    """1つの接続が拒否された理由。`waits`は失敗の時点に生成側が確定した、解除まで待つ対象かの判断。  pyfltr: allow-comment"""

    reason: ConnectionReason
    waits: bool = False
    limit_type: str | None = None
    resets_at: str | None = None
    api_error_status: int | None = None

    def public(self) -> PublicConnection:
        value: PublicConnection = {"reason": self.reason, "waits": self.waits}
        if self.limit_type is not None:
            value["limit_type"] = self.limit_type
        if self.resets_at is not None:
            value["resets_at"] = self.resets_at
        if self.api_error_status is not None:
            value["api_error_status"] = self.api_error_status
        return value


@dataclasses.dataclass(frozen=True)
class Failure:
    """利用上限・残高不足による失敗。  pyfltr: allow-comment

    `connections`はClaudeの接続ごとの理由で、接続を持たない形（Codex、単一の接続）では空にし、最上位の値だけを持つ。
    """

    kind: FailureKind
    waits: bool = False
    limit_type: str | None = None
    resets_at: str | None = None
    connections: Mapping[str, Connection] = dataclasses.field(default_factory=dict)
    engine: str | None = None

    def public(self) -> PublicFailure:
        value: PublicFailure = {"kind": self.kind, "waits": self.waits}
        if self.engine is not None:
            value["engine"] = self.engine
        if self.limit_type is not None:
            value["limit_type"] = self.limit_type
        if self.resets_at is not None:
            value["resets_at"] = self.resets_at
        if self.connections:
            value["connections"] = {name: item.public() for name, item in self.connections.items()}
        return value

    def retry_at(self, now: float, default_seconds: float) -> float:
        """待つか、拒否されたengineを外しておく期限（epoch秒）。  pyfltr: allow-comment

        待つ上限なら、待つ接続のうち最も早い解除予定まで待つ。
        待たない上限と残高不足なら、どれか1つの接続が回復しうる最も早い時刻までengineを外す。
        解除予定が取れないか過ぎた接続は`default_seconds`後とする。
        """

        def until(stamp: str | None) -> float:
            value = _epoch(stamp)
            return value if value is not None and value > now else now + default_seconds

        items = self._limiting()
        if not items:
            return until(self.resets_at)
        return min(until(item.resets_at) for item in items)

    def resets(self) -> float | None:
        """`retry_at`と同じ接続のうち最も早い解除予定（epoch秒）。どれも取れなければNone。  pyfltr: allow-comment

        `retry_at`と違い、過ぎた解除予定もそのまま返す。解除予定を過ぎても回復しない状態の判定に使う。
        """
        items = self._limiting()
        stamps = [_epoch(item.resets_at) for item in items] if items else [_epoch(self.resets_at)]
        return min((stamp for stamp in stamps if stamp is not None), default=None)

    def _limiting(self) -> list[Connection]:
        items = [item for item in self.connections.values() if item.reason in (USAGE_LIMIT, CREDIT_SHORTAGE)]
        if self.waits:
            items = [item for item in items if item.waits]
        return items


def classify(error: object, *, engine: str | None = None) -> Failure | None:
    """失敗の`error`が利用上限・残高不足によるものなら、その判定を返す。  pyfltr: allow-comment

    次の形を読む。
    - Claudeの全接続候補の不成立（`resume_waits.py`）。接続ごとの判定の構造化欄があればそれを使い、
      ない旧来の形は`connectionFailures`の各文字列と`cause`を本文の印で分類する。
    - Claudeの単一の失敗（`usageLimit`、`apiErrorStatus`と本文の印）とCodexの`codexErrorInfo: usageLimitExceeded`。
    利用上限・残高不足と無関係な400・429（入力の誤り、一時的な流量制限）は分類しない。
    """
    if not isinstance(error, Mapping):
        return None
    details = error.get(CONNECTION_DETAILS_KEY)
    if isinstance(details, Mapping) and details:
        connections = {str(name): item for name, raw in details.items() if (item := _detail(raw)) is not None}
        return _combine(connections, engine)
    failures = error.get("connectionFailures")
    if isinstance(failures, Mapping) and failures:
        cause = _single(error.get("cause"))
        connections = {}
        for name, text in failures.items():
            reason = _text_reason(str(text))
            if reason is None:
                continue
            same = cause if cause is not None and cause.kind == reason else None
            connections[str(name)] = Connection(
                reason,
                limit_type=same.limit_type if same is not None else None,
                resets_at=same.resets_at if same is not None else None,
                api_error_status=_status_in_text(str(text)),
            )
        if connections:
            return _combine(connections, engine)
        return dataclasses.replace(cause, engine=engine) if cause is not None else None
    single = _single(error)
    return dataclasses.replace(single, engine=engine) if single is not None else None


def authentication(error: object) -> bool:
    """失敗の`error`が認証・権限の不受理によるかを返す。接続ごとの内訳と`cause`の入れ子も読む。  pyfltr: allow-comment"""
    if not isinstance(error, Mapping):
        return False
    info = error.get("codexErrorInfo")
    details = error.get(CONNECTION_DETAILS_KEY)
    return (
        error.get("apiErrorStatus") in _AUTHENTICATION_STATUS
        or info == CODEX_UNAUTHORIZED
        or any(
            isinstance(item, Mapping) and item.get("httpStatusCode") in _AUTHENTICATION_STATUS
            for item in (info.values() if isinstance(info, Mapping) else ())
        )
        or any(
            isinstance(item, Mapping) and item.get("reason") == AUTHENTICATION
            for item in (details.values() if isinstance(details, Mapping) else ())
        )
        or any(marker in str(error).casefold() for marker in _AUTHENTICATION_MARKERS)
        or authentication(error.get("cause"))
    )


def public_judgement(error: object, engine: str | None = None) -> PublicFailure | Authentication | None:
    """`error`の判定の公開形。利用上限・残高不足でなければ、認証の失敗かだけを示す。  pyfltr: allow-comment

    認証の失敗はユーザーの操作が要るため、スーパーバイザーが利用上限に起因する停止と区別する。
    """
    if (failure := classify(error, engine=engine)) is not None:
        return failure.public()
    return {"kind": AUTHENTICATION} if authentication(error) else None


def authentication_reason(reason: str) -> bool:
    """起動除外の理由など単一の理由文字列が認証の失敗を示すかを返す。

    HTTP 401・403は理由の全体が一致する時だけとし、文中の数字には当てない。  pyfltr: allow-comment
    """
    stripped = reason.strip()
    if stripped in {"401", "403"}:
        return True
    lowered = stripped.casefold()
    return any(marker in lowered for marker in _AUTHENTICATION_REASON_MARKERS)


def is_authentication(value: object) -> bool:
    return isinstance(value, Mapping) and value.get("kind") == AUTHENTICATION


def status_field(status: str | None, error: object, engine: str | None) -> StatusField:
    """失敗で終わったsessionの判定を、結果の回収の後も`atk agents show`で照会できるよう状態の行へ載せる欄。

    `error`は結果が未回収の間、`api_error`は実行中の間だけ公開されるため、process-loopのスーパーバイザーが
    rootの待機による回収の後に照会しても判定できるよう、本文を含まない判定だけを残す（`status_file.py`が使う）。
    pyfltr: allow-comment
    """
    if status != "failed":
        return {}
    judgement = public_judgement(error, engine)
    return {JOURNAL_KEY: judgement} if judgement is not None else {}


def from_public(value: object) -> Failure | None:
    """`atk agents show`の`quota_failure`欄を読む。認証の失敗と形の違う値はNone。  pyfltr: allow-comment"""
    if not isinstance(value, Mapping) or value.get("kind") not in (USAGE_LIMIT, CREDIT_SHORTAGE):
        return None
    raw = value.get("connections")
    connections = (
        {str(name): item for name, entry in raw.items() if (item := _public_connection(entry)) is not None}
        if isinstance(raw, Mapping)
        else {}
    )
    return Failure(
        cast(FailureKind, str(value["kind"])),
        value.get("waits") is True,
        _text(value.get("limit_type")),
        _text(value.get("resets_at")),
        connections,
        _text(value.get("engine")),
    )


def _combine(connections: Mapping[str, Connection], engine: str | None) -> Failure | None:
    quota = [item for item in connections.values() if item.reason in (USAGE_LIMIT, CREDIT_SHORTAGE)]
    if not quota:
        return None
    waiting = [item for item in quota if item.waits]
    limits = [item for item in quota if item.reason == USAGE_LIMIT]
    # 待つ上限が残高不足と同居するときは、待てば回復する接続があるので待つ上限の値を代表にする。  # pyfltr: allow-comment
    representative = waiting or limits
    resets = sorted(stamp for item in representative if (stamp := item.resets_at) is not None and _epoch(stamp) is not None)
    return Failure(
        USAGE_LIMIT if limits else CREDIT_SHORTAGE,
        bool(waiting),
        next((item.limit_type for item in representative if item.limit_type), None),
        resets[0] if resets else None,
        dict(connections),
        engine,
    )


def _single(node: object) -> Failure | None:
    """接続ごとの内訳を持たない1件の失敗を分類する。`cause`の入れ子も読む。  pyfltr: allow-comment"""
    if not isinstance(node, Mapping):
        return None
    window = node.get("usageLimit")
    if isinstance(window, Mapping):
        return Failure(USAGE_LIMIT, limit_type=_text(window.get("type")), resets_at=_text(window.get("resetsAt")))
    if node.get("codexErrorInfo") == "usageLimitExceeded":
        return Failure(USAGE_LIMIT)
    message = str(node.get("message") or "")
    status = node.get("apiErrorStatus")
    if status in (429, None) and _USAGE_LIMIT_PATTERN.search(message.casefold()):
        return Failure(USAGE_LIMIT)
    if status in (400, None) and _credit_shortage(message):
        return Failure(CREDIT_SHORTAGE)
    return _single(node.get("cause"))


def _text_reason(text: str) -> FailureKind | None:
    folded = text.casefold()
    if _credit_shortage(folded):
        return CREDIT_SHORTAGE
    if _USAGE_LIMIT_PATTERN.search(folded):
        return USAGE_LIMIT
    return None


def _credit_shortage(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in CREDIT_SHORTAGE_MARKERS)


def _status_in_text(text: str) -> int | None:
    match = re.search(r"['\"]apiErrorStatus['\"]\s*:\s*(\d{3})", text)
    return int(match.group(1)) if match else None


def _detail(raw: object) -> Connection | None:
    if not isinstance(raw, Mapping) or raw.get("reason") not in REASONS:
        return None
    status = raw.get("apiErrorStatus")
    return Connection(
        cast(ConnectionReason, str(raw["reason"])),
        raw.get("waits") is True,
        _text(raw.get("limitType")),
        _text(raw.get("resetsAt")),
        status if isinstance(status, int) and not isinstance(status, bool) else None,
    )


def _public_connection(raw: object) -> Connection | None:
    if not isinstance(raw, Mapping) or raw.get("reason") not in REASONS:
        return None
    status = raw.get("api_error_status")
    return Connection(
        cast(ConnectionReason, str(raw["reason"])),
        raw.get("waits") is True,
        _text(raw.get("limit_type")),
        _text(raw.get("resets_at")),
        status if isinstance(status, int) and not isinstance(status, bool) else None,
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _epoch(stamp: str | None) -> float | None:
    if stamp is None:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None
