"""Antigravity CLIの非対話引数と、stream-jsonの会話識別を共有する。"""

import datetime
import re
import shutil
import sys
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import display_time, usage_observation, windows_job

AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"

QUOTA_REASON_PREFIX = "agyの利用枠が上限に達している"
"""agyの利用上限で候補を外した時の除外理由の先頭。利用枠による除外の判定がこの先頭で照合する。  pyfltr: allow-comment"""
USAGE_ACCOUNT = "local-agy"
"""agyの利用枠の観測を保存するアカウント名。agyの`/usage`はアカウントを示さないため固定する。  pyfltr: allow-comment"""
_GROUP_MODELS = re.compile(r"Models within this group:\s*(?P<models>[^\n]+)")

# ACPは上限の拒否をJSON-RPCのerrorでなく、警告記号で始まる本文と`end_turn`で返す（agy 1.5.27）。 pyfltr: allow-comment
# 2026-12-16には`5-hour third-party usage limit reached`の文言でも届いた。 pyfltr: allow-comment
_QUOTA_NOTICE = re.compile(r"⚠\s*(?P<notice>.*\b(?:quota|usage limit)\b.*\b(?:reached|exceeded|exhausted)\b.*)", re.IGNORECASE)
_QUOTA_MARK = re.compile(r"\bthird-party (?:quota|usage limit)\b|\bResets in \d", re.IGNORECASE)
_THIRD_PARTY = re.compile(r"\bthird-party\b", re.IGNORECASE)
THIRD_PARTY_LIMIT_WINDOW = "third-party-limit"
"""third-party上限の到達を`/usage`の残量と別に保存する枠の識別子。  pyfltr: allow-comment

`/usage`の取り直しはこの枠を置き換えない。
"""
_RESETS_IN = re.compile(r"\bResets in (?:(?P<d>\d+)d)?(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?", re.IGNORECASE)

CAPTURED_CREATIONFLAGS = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def binary(environment: Mapping[str, str]) -> str:
    executable = shutil.which("agy", path=environment.get("PATH", ""))
    if executable is None:
        raise FileNotFoundError("agyが見つかりません")
    return executable


def launch_environment(environment: Mapping[str, str], *, windows: bool = sys.platform == "win32") -> dict[str, str]:
    """agyを起動する環境を返す。Windowsでだけ自動更新の確認を止める。  pyfltr: allow-comment

    Windowsの更新確認（`agy --bg-updater`）はコンソールを持たずに`agy --version`を起動し、そのコンソールが
    既定の端末（Windows Terminal）へ引き渡されて前面に出る。起動フラグは孫へ届かないため環境変数で止める。
    値は`true`に限る（`1`では止まらない）。止めた分の更新は`update-dotfiles`が行う。
    以上は2026年12月9日にagy 1.5.27で観測した。Linuxでは自動更新を残す。
    """
    result = {key: value for key, value in environment.items() if key.upper() not in {"GEMINI_API_KEY", "GOOGLE_API_KEY"}}
    if windows:
        result[AUTO_UPDATE_ENV] = "true"
    return result


def build_command(
    prompt: str, model: str | None, effort: str | None, conversation_id: str | None, *, timeout: int = 3600
) -> list[str]:
    command = ["agy", "-p", prompt, "--output-format", "stream-json", "--print-timeout", f"{timeout}s"]
    if model is not None:
        command += ["--model", model]
    if effort is not None:
        command += ["--effort", effort]
    if conversation_id is not None:
        command += ["--conversation", conversation_id]

    command.append("--dangerously-skip-permissions")
    return command


def event_session_id(payload: dict[str, Any]) -> str | None:
    if (payload.get("type") or payload.get("event")) != "init":
        return None
    value = payload.get("conversation_id") or payload.get("conversationId")
    return value if isinstance(value, str) and value else None


def quota_notice(message: str) -> str | None:
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    match = _QUOTA_NOTICE.fullmatch(lines[-1]) if lines else None
    return match["notice"].strip() if match and _QUOTA_MARK.search(match["notice"]) else None


def quota_notice_pending(message: str) -> bool:
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    return not lines or lines[-1].startswith("⚠")


def quota_resets_at(notice: str, now: datetime.datetime) -> datetime.datetime | None:
    match = _RESETS_IN.search(notice)
    if match is None or not any(match[name] for name in ("d", "h", "m", "s")):
        return None
    days, hours, minutes, seconds = (int(match[name] or 0) for name in ("d", "h", "m", "s"))
    return now + datetime.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def third_party_notice(notice: str) -> bool:
    """通知がClaude系などのthird-party上限か。Gemini系の上限の通知と分ける。  pyfltr: allow-comment"""
    return _THIRD_PARTY.search(notice) is not None


def describe_quota(notice: str, resets_at: datetime.datetime | None) -> str:
    reset_text = display_time.format_display_time(resets_at, weekday=True)
    return f"{QUOTA_REASON_PREFIX}（次回リセット={reset_text}、通知={notice}）"


def group_models(description: str) -> list[str]:
    """`/usage`の系統の説明に並ぶモデルを、工程別設定のモデル名の形（`claude-sonnet-5-5`）で返す。  pyfltr: allow-comment

    説明の「Models within this group: Claude Opus 5.5, Claude Sonnet 5.5」を小文字にし、空白と`.`を`-`へ変える。
    """
    match = _GROUP_MODELS.search(description)
    if match is None:
        return []
    names = (name.strip() for name in match["models"].split(","))
    return [re.sub(r"[\s.]+", "-", name.lower()) for name in names if name]


def record_third_party_limit(model: str | None, notice: str, resets_at: float) -> None:
    """agyが返したthird-party上限の通知を、同じ系統のモデルが使えない枠としてリセットまで保存する。  pyfltr: allow-comment

    `/usage`の残量はこの上限を反映しない（2026-12-16、残81.96%の表示中に起動が上限で失敗した）。
    そこで`/usage`の枠と別の識別子で保存し、起動前の判定（`antigravity_usage.antigravity_exhausted_until`）、
    `atk config usage`、期間配分の見込みが同じ系統の全モデルを到達済みとして扱えるようにする。
    系統は`/usage`の観測で`model`を含む枠のモデル群とし、観測がなければ`model`だけとする。
    """
    if not model:
        return
    groups = {
        str(window["group"])
        for window in usage_observation.latest_windows("agy", USAGE_ACCOUNT)
        if window.get("window_id") != THIRD_PARTY_LIMIT_WINDOW and model in str(window.get("group") or "").split(",")
    }
    members = sorted({name for group in groups for name in group.split(",") if name} | {model})
    hours = re.search(r"\b(\d+)-hour\b", notice)
    window = usage_observation.QuotaWindow(
        "agy",
        USAGE_ACCOUNT,
        THIRD_PARTY_LIMIT_WINDOW,
        100.0,
        resets_at,
        time.time(),
        duration_seconds=float(int(hours[1]) * 3600) if hours else None,
        rejected=True,
        group=",".join(members),
        limit_name="third-party上限",
    )
    usage_observation.observe([window], setting_signature="unattributed", active_seconds=0.0, mixed=True)
