import json
import os
import subprocess

lazy import pytilpack.jsonc

from agent_toolkit._common import claude_connection as _claude_connection
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common.delegated_session import is_delegated

# 同コマンドは外側の`timeout`を付けずにBashツールの背景実行で待つため、Claude CodeのBashツールの背景実行で上限を指定し
# ない場合の1800秒（Claude Code 2.1.285の実装では`max(1800000, BASH_DEFAULT_TIMEOUT_MS)`ミリ秒）も下回る必要がある。
# 上回るとホストが先に待機を打ち切り、上限到達時の終了コード3が委譲元へ届かず、同じコマンドを再発行して待機を続
# けられない。 pyfltr: allow-comment(外部制約)
_WAIT_TIMEOUT_FOR_5M_TTL = 270.0
_WAIT_TIMEOUT_FOR_1H_TTL = 1740.0
# Claude Codeを確認できないホスト向けの上限。
# Codexは1回のツール呼び出しへ300秒の上限を課し、これを超える待機は`timed out awaiting tools/call after 300s`で失敗する
# ため、この上限より短い値とする。 pyfltr: allow-comment(外部制約)
_WAIT_TIMEOUT_FOR_UNKNOWN_HOST = 270.0
_WAIT_TIMEOUT_FOR_FOREGROUND = 540.0
_WAIT_TIMEOUT_FOR_DELEGATED_SESSION = 240.0
_BUCKET_TTL_ENV = {
    "main": "CLAUDE_CODE_PROMPT_CACHE_TTL",
    "subagent": "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL",
}
_BUCKET_TTL_SETTING = {
    "main": "promptCacheTtl",
    "subagent": "subagentPromptCacheTtl",
}
_ACCEPTED_TTL_VALUES = ("5m", "1h")
_CREDENTIAL_ENV = _claude_connection.CREDENTIAL_ENV
_PROVIDER_ENV = _claude_connection.PROVIDER_ENV


def _user_settings_ttl(request_bucket: str) -> str | None:
    path = _host_homes.claude_config_dir() / "settings.json"
    try:
        settings = pytilpack.jsonc.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    if not isinstance(settings, dict):
        return None
    value = settings.get(_BUCKET_TTL_SETTING[request_bucket])
    if isinstance(value, str) and value in _ACCEPTED_TTL_VALUES:
        return value
    return None


def _has_valid_subscription_status() -> bool:
    try:
        result = subprocess.run(  # noqa: S603
            ["claude", "auth", "status"],
            capture_output=True,
            check=False,
            shell=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except OSError, UnicodeError, subprocess.TimeoutExpired:
        return False
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return False
    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    if not isinstance(status, dict):
        return False
    return (
        status.get("loggedIn") is True
        and status.get("authMethod") == "claude.ai"
        and isinstance(status.get("subscriptionType"), str)
        and bool(status["subscriptionType"])
    )


def get_prompt_cache_ttl(request_bucket: str) -> str:
    if request_bucket not in _BUCKET_TTL_ENV:
        raise ValueError(f"未対応のrequest bucket: {request_bucket}")

    if os.environ.get("FORCE_PROMPT_CACHING_5M") == "1":
        return "5m"

    bucket_ttl = os.environ.get(_BUCKET_TTL_ENV[request_bucket])
    if bucket_ttl == "5m":
        return "5m"
    if bucket_ttl == "1h":
        return "1h"

    settings_ttl = _user_settings_ttl(request_bucket)
    if settings_ttl is not None:
        return settings_ttl

    if os.environ.get("ENABLE_PROMPT_CACHING_1H") == "1":
        return "1h"
    if os.environ.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB") == "1":
        return "5m"
    if request_bucket == "subagent":
        return "5m"
    if request_bucket == "main" and any(os.environ.get(name) for name in _CREDENTIAL_ENV):
        return "5m"
    if request_bucket == "main" and any(os.environ.get(name) == "1" for name in _PROVIDER_ENV):
        return "5m"
    if _has_valid_subscription_status():
        return "1h"
    return "5m"


def _ttl_wait_timeout(request_bucket: str) -> float:
    timeout = _WAIT_TIMEOUT_FOR_1H_TTL if get_prompt_cache_ttl(request_bucket) == "1h" else _WAIT_TIMEOUT_FOR_5M_TTL
    if "CLAUDECODE" not in os.environ:
        timeout = min(timeout, _WAIT_TIMEOUT_FOR_UNKNOWN_HOST)
    return timeout


BACKGROUND_TASKS_DISABLED_ENV = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"


def background_tasks_disabled() -> bool:
    """CLIの待機期限、出力接続の警告、SessionStartの待機案内は同じ条件で切り替える。
    条件を別々に書くと、期限だけが前景向けに縮み案内が背景待機を示すような組合せが生じるためである。
    pyfltr: allow-comment(判断の理由)
    """
    return os.environ.get(BACKGROUND_TASKS_DISABLED_ENV) == "1"


def get_cli_wait_timeout(request_bucket: str) -> float:
    timeout = _ttl_wait_timeout(request_bucket)
    if "CLAUDECODE" in os.environ and background_tasks_disabled():
        timeout = min(timeout, _WAIT_TIMEOUT_FOR_FOREGROUND)
    return timeout


def get_wait_timeout(request_bucket: str) -> float:
    timeout = _ttl_wait_timeout(request_bucket)
    if is_delegated(os.environ):
        timeout = min(timeout, _WAIT_TIMEOUT_FOR_DELEGATED_SESSION)
    return timeout
