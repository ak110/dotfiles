import datetime
import re
import shutil
import sys
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import context_policy, display_time, usage_observation, windows_job

AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"
AUTO_COMPACT_ENV = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_AUTO_COMPACT_TOKENS = re.compile(r"(?P<count>\d+(?:\.\d+)?)(?P<unit>[KM]?)", re.IGNORECASE | re.ASCII)
API_KEY_AUTH = "gemini-api-key"

QUOTA_REASON_PREFIX = "agyの利用枠が上限に達している"
USAGE_ACCOUNT = "local-agy"
_GROUP_MODELS = re.compile(r"Models within this group:\s*(?P<models>[^\n]+)")

# ACPは上限の拒否をJSON-RPCのエラーでなく、警告記号で始まる本文と`end_turn`で返す（agy 1.5.27）。
# 2026-12-16には`5-hour third-party usage limit reached`の文言でも届いた。 pyfltr: allow-comment(外部制約)
_QUOTA_NOTICE = re.compile(
    r"⚠\s*(?P<notice>.*\b(?:quota|usage limit)\b.*\b(?:reached|exceeded|exhausted)\b.*)", re.IGNORECASE | re.ASCII
)
_QUOTA_MARK = re.compile(r"\bthird-party (?:quota|usage limit)\b|\bResets in \d", re.IGNORECASE | re.ASCII)
_THIRD_PARTY = re.compile(r"\bthird-party\b", re.IGNORECASE | re.ASCII)
THIRD_PARTY_LIMIT_WINDOW = "third-party-limit"
_RESETS_IN = re.compile(
    r"\bResets in (?:(?P<d>\d+)d)?(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?", re.IGNORECASE | re.ASCII
)

CAPTURED_CREATIONFLAGS = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def binary(environment: Mapping[str, str]) -> str:
    executable = shutil.which("agy", path=environment.get("PATH", ""))
    if executable is None:
        raise FileNotFoundError("agyが見つかりません")
    return executable


def launch_environment(environment: Mapping[str, str], *, windows: bool = sys.platform == "win32") -> dict[str, str]:
    """agyを起動する環境を返す。Windowsでだけ自動更新の確認を止める。

    Windowsの更新確認（`agy --bg-updater`）はコンソールを持たずに`agy --version`を起動し、そのコンソールが
    既定の端末（Windows Terminal）へ引き渡されて前面に出る。起動フラグは孫へ届かないため環境変数で止める。
    値は`true`に限る（`1`では止まらない）。止めた分の更新は`update-dotfiles`が行う。
    以上は2026年12月9日にagy 1.5.27で観測した。Linuxでは自動更新を残す。 pyfltr: allow-comment(判断の理由)
    """
    result = {key: value for key, value in environment.items() if key.upper() not in {"GEMINI_API_KEY", "GOOGLE_API_KEY"}}
    if windows:
        result[AUTO_UPDATE_ENV] = "true"
    _cap_auto_compact(result)
    _use_basic_grep(result)
    return result


def _cap_auto_compact(environment: dict[str, str]) -> None:
    """起動し続ける親（process-loopなど）は配布の値を下げた後も古い大きい値を渡すため、起動のたびに抑える。
    未設定、割合の指定、より小さい値は呼び出し元の選択として残す。 pyfltr: allow-comment(判断の理由)
    """
    match = _AUTO_COMPACT_TOKENS.fullmatch(environment.get(AUTO_COMPACT_ENV, ""))
    if match is None:
        return
    tokens = float(match["count"]) * {"": 1, "K": 1_000, "M": 1_000_000}[match["unit"].upper()]
    if tokens > context_policy.ANTIGRAVITY_FALLBACK_TOKENS:
        environment[AUTO_COMPACT_ENV] = str(context_policy.ANTIGRAVITY_FALLBACK_TOKENS)


def _use_basic_grep(environment: dict[str, str]) -> None:
    """エージェントは`git grep "a\\|b"`を「aかb」のつもりで書くため、ユーザーのGit設定に関わらず標準の解釈にする。
    呼び出し元の`GIT_CONFIG_COUNT`の設定は残して足す。 pyfltr: allow-comment(判断の理由)
    """
    count = environment.get("GIT_CONFIG_COUNT") or "0"
    if not (count.isascii() and count.isdecimal()):
        return
    keys = (environment.get(f"GIT_CONFIG_KEY_{index}", "").lower() for index in range(int(count)))
    if "grep.patterntype" in keys:
        return
    environment[f"GIT_CONFIG_KEY_{count}"] = "grep.patternType"
    environment[f"GIT_CONFIG_VALUE_{count}"] = "basic"
    environment["GIT_CONFIG_COUNT"] = str(int(count) + 1)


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
    return _THIRD_PARTY.search(notice) is not None


def describe_quota(notice: str, resets_at: datetime.datetime | None) -> str:
    reset_text = display_time.format_display_time(resets_at, weekday=True)
    return f"{QUOTA_REASON_PREFIX}（次回リセット={reset_text}、通知={notice}）"


def group_models(description: str) -> list[str]:
    match = _GROUP_MODELS.search(description)
    if match is None:
        return []
    names = (name.strip() for name in match["models"].split(","))
    return [re.sub(r"[\s.]+", "-", name.lower()) for name in names if name]


def quota_family(window_id: str) -> str:
    """`/usage`の枠のIDは、系統と期間を`gemini-weekly`・`3p-5h`の形でつなぐ（2026-12-27に観測）。
    pyfltr: allow-comment(外部制約)
    """
    if window_id == THIRD_PARTY_LIMIT_WINDOW:
        return "3p"
    return window_id.rpartition("-")[0] or window_id


def in_group(model: str | None, window: Mapping[str, Any]) -> bool:
    """`/usage`の組の説明は、`gemini-4-neon`を世代の番号なしの`Gemini Neon`と書く（2026-12-26に観測）。
    pyfltr: allow-comment(外部制約)
    """
    if model is None:
        return False
    names = {model, re.sub(r"^gemini-\d+(?:-\d+)?-", "gemini-", model)}
    return not names.isdisjoint(str(window.get("group") or "").split(","))


def record_third_party_limit(model: str | None, notice: str, resets_at: float) -> None:
    """agyが返したthird-party上限の通知を、同じ系統のモデルが使えない枠としてリセットまで保存する。
    `/usage`の残量はこの上限を反映しない（2026-12-16、残81.96%の表示中に起動が上限で失敗した）。
    pyfltr: allow-comment(外部制約)
    """
    if not model:
        return
    groups = {
        str(window["group"])
        for window in usage_observation.latest_windows("agy", USAGE_ACCOUNT)
        if window.get("window_id") != THIRD_PARTY_LIMIT_WINDOW and in_group(model, window)
    }
    members = sorted({name for group in groups for name in group.split(",") if name} | {model})
    hours = re.search(r"\b(\d+)-hour\b", notice, re.ASCII)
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
    usage_observation.observe([window])
