from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal, TypedDict

_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "agy"}

# App Serverは、ログイン切れを区別するコードを返さない（codex-cli 0.180.0で2026-12-28に確認。401も更新の失敗も-32603）。
# pyfltr: allow-comment(外部制約)
_CODEX_SIGN_IN_ERRORS = ("401 Unauthorized", "Your access token could not be refreshed")
# `refresh_failure_details`を持たない以前のバージョンの文。今の文を変えても足さない。 pyfltr: allow-comment(外部制約)
_LEGACY_SIGN_IN_TEXTS = ("認証", "Codexのサブスクリプションアカウントを確認できない", *_CODEX_SIGN_IN_ERRORS)


class Failure(TypedDict):
    engine: str | None
    kind: Literal["sign_in", "other"]
    message: str


class Fields(TypedDict):
    refresh_failures: list[str]
    refresh_failure_details: list[Failure]


class SignInError(ValueError):
    pass


def _kind(error: Exception | None) -> Literal["sign_in", "other"]:
    return "sign_in" if isinstance(error, SignInError) else "other"


def codex_sign_in_lost(error: Exception) -> bool:
    return any(text in str(error) for text in _CODEX_SIGN_IN_ERRORS)


def antigravity_sign_in_lost(stderr: str | None) -> bool:
    """標準出力のJSONの`authentication failed or timed out`は、時間切れと区別できない（agy 1.6.4で2026-12-28に確認）。
    pyfltr: allow-comment(外部制約)
    """
    return "authentication required" in (stderr or "").lower()


def from_error(engine: str, error: Exception) -> Failure:
    return {
        "engine": engine,
        "kind": _kind(error),
        "message": f"{_NAMES[engine]}: {type(error).__name__}: {error}",
    }


def without_reason(engine: str, error: Exception | None = None) -> Failure:
    return {"engine": engine, "kind": _kind(error), "message": f"{_NAMES[engine]}: 取得失敗"}


def fields(failures: Iterable[Failure]) -> Fields:
    """以前のバージョンの画面・CLI・別のホストは`refresh_failures`の文字列だけを読むため、両方を渡す。 pyfltr: allow-comment(外部制約)"""
    details = list(failures)
    return {"refresh_failures": [failure["message"] for failure in details], "refresh_failure_details": details}


def received(source: Mapping[str, Any]) -> list[Failure]:
    """同じ設定ファイルへ以前のバージョンが書くと、`refresh_failures`だけが新しくなるため、文が一致する値だけを使う。
    pyfltr: allow-comment(外部制約)
    """
    details = {failure["message"]: failure for failure in source.get("refresh_failure_details", [])}
    return [details.get(text) or _from_legacy_text(text) for text in source.get("refresh_failures", [])]


def _from_legacy_text(text: str) -> Failure:
    return {
        "engine": next((engine for engine, name in _NAMES.items() if text.startswith(f"{name}:")), None),
        "kind": "sign_in" if any(sign in text for sign in _LEGACY_SIGN_IN_TEXTS) else "other",
        "message": text,
    }


def split_antigravity(failures: Iterable[Failure]) -> tuple[list[Failure], list[Failure]]:
    rows = list(failures)
    return [row for row in rows if row["engine"] != "agy"], [row for row in rows if row["engine"] == "agy"]
