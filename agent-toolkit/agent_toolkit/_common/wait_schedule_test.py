import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._common import wait_schedule as _wait_schedule

_MAIN_ENV = "CLAUDE_CODE_PROMPT_CACHE_TTL"
_SUB_ENV = "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"
_ONE_HOUR = "ENABLE_PROMPT_CACHING_1H"
_ALL_ENV = (
    "FORCE_PROMPT_CACHING_5M",
    _MAIN_ENV,
    _SUB_ENV,
    _ONE_HOUR,
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
    "CLAUDECODE",
    "AGENT_TOOLKIT_DELEGATED_SESSION",
    "AGENT_TOOLKIT_OWNER_SESSION",
)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ALL_ENV:
        monkeypatch.delenv(name, raising=False)


def _write_user_settings(text: str) -> None:
    path = pathlib.Path.home() / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _forbid_auth_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[Any]:
        raise AssertionError("claude auth statusは呼び出さない分岐で実行された")

    monkeypatch.setattr(_wait_schedule.subprocess, "run", fail)


def _auth_status(monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[Any] | BaseException) -> None:
    def run(cmd: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[Any]:
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(_wait_schedule.subprocess, "run", run)


@pytest.mark.parametrize(
    ("bucket", "env", "settings", "expected"),
    [
        # 環境変数: 強制5分 > bucket別TTL > 共通1時間 > ユーザー設定の順
        ("main", {"FORCE_PROMPT_CACHING_5M": "1", _MAIN_ENV: "1h", _SUB_ENV: "1h", _ONE_HOUR: "1"}, None, "5m"),
        ("subagent", {"FORCE_PROMPT_CACHING_5M": "1", _MAIN_ENV: "1h", _SUB_ENV: "1h", _ONE_HOUR: "1"}, None, "5m"),
        ("main", {"FORCE_PROMPT_CACHING_5M": "1"}, {"promptCacheTtl": "1h"}, "5m"),
        ("main", {_MAIN_ENV: "5m"}, None, "5m"),
        ("main", {_MAIN_ENV: "1h"}, None, "1h"),
        ("subagent", {_SUB_ENV: "5m"}, None, "5m"),
        ("subagent", {_SUB_ENV: "1h"}, None, "1h"),
        ("main", {_MAIN_ENV: "5m", _ONE_HOUR: "1"}, None, "5m"),
        ("main", {_MAIN_ENV: "10m", _ONE_HOUR: "1"}, None, "1h"),
        ("subagent", {_SUB_ENV: "10m", _ONE_HOUR: "1"}, None, "1h"),
        ("main", {_ONE_HOUR: "1"}, None, "1h"),
        ("subagent", {_ONE_HOUR: "1"}, None, "1h"),
        ("main", {_MAIN_ENV: "5m"}, {"promptCacheTtl": "1h"}, "5m"),
        ("subagent", {_SUB_ENV: "5m"}, {"subagentPromptCacheTtl": "1h"}, "5m"),
        # ユーザー設定
        ("main", {}, {"promptCacheTtl": "5m"}, "5m"),
        ("main", {}, {"promptCacheTtl": "1h"}, "1h"),
        ("subagent", {}, {"subagentPromptCacheTtl": "5m"}, "5m"),
        ("subagent", {}, {"subagentPromptCacheTtl": "1h"}, "1h"),
        # 分類できない・読めない設定は無視して下位へ落ちる
        ("main", {_ONE_HOUR: "1"}, '{"promptCacheTtl": "10m"}', "1h"),
        ("main", {_ONE_HOUR: "1"}, '{"promptCacheTtl": "1H"}', "1h"),
        ("main", {_ONE_HOUR: "1"}, '{"promptCacheTtl": 3600}', "1h"),
        ("main", {_ONE_HOUR: "1"}, '{"subagentPromptCacheTtl": "1h"}', "1h"),
        ("main", {_ONE_HOUR: "1"}, "{", "1h"),
        ("main", {_ONE_HOUR: "1"}, "[]", "1h"),
        ("main", {_ONE_HOUR: "1"}, None, "1h"),
        ("main", {_ONE_HOUR: "1"}, "directory", "1h"),
        ("main", {}, '{\n  // 保持期間\n  "promptCacheTtl": "1h"\n}\n', "1h"),
        # 5分系へ分類する入力
        ("main", {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, None, "5m"),
        ("subagent", {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, None, "5m"),
        ("subagent", {}, None, "5m"),
        *(
            ("main", {name: value}, None, "5m")
            for name, value in (
                ("ANTHROPIC_API_KEY", "api-key-secret"),
                ("ANTHROPIC_AUTH_TOKEN", "auth-token-secret"),
                ("ANTHROPIC_BASE_URL", "https://example.invalid"),
                ("CLAUDE_CODE_USE_BEDROCK", "1"),
                ("CLAUDE_CODE_USE_MANTLE", "1"),
                ("CLAUDE_CODE_USE_VERTEX", "1"),
                ("CLAUDE_CODE_USE_FOUNDRY", "1"),
                ("CLAUDE_CODE_USE_ANTHROPIC_AWS", "1"),
            )
        ),
    ],
)
def test_prompt_cache_ttl_selected_without_auth_status(
    monkeypatch: pytest.MonkeyPatch, bucket: str, env: dict[str, str], settings: str | dict[str, str] | None, expected: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if settings == "directory":
        (pathlib.Path.home() / ".claude" / "settings.json").mkdir(parents=True)
    elif settings is not None:
        _write_user_settings(settings if isinstance(settings, str) else json.dumps(settings))
    _forbid_auth_status(monkeypatch)
    assert _wait_schedule.get_prompt_cache_ttl(bucket) == expected


def test_user_settings_ttl_reads_claude_config_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """`CLAUDE_CONFIG_DIR`が絶対パスなら、その配下の`settings.json`のTTL指定を採用する。"""
    _write_user_settings(json.dumps({"promptCacheTtl": "5m"}))
    configured = tmp_path / "configured"
    configured.mkdir()
    (configured / "settings.json").write_text(json.dumps({"promptCacheTtl": "1h"}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configured))
    _forbid_auth_status(monkeypatch)
    assert _wait_schedule.get_prompt_cache_ttl("main") == "1h"


def test_valid_subscription_status_uses_one_hour_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """正常なClaude.aiサブスクリプション応答を1時間系へ分類する。"""
    calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], *_args: object, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        stdout = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"})
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(_wait_schedule.subprocess, "run", fake_run)
    assert _wait_schedule.get_prompt_cache_ttl("main") == "1h"
    assert calls == [
        {
            "cmd": ["claude", "auth", "status"],
            "kwargs": {
                "capture_output": True,
                "check": False,
                "shell": False,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 5,
            },
        }
    ]


_THIRD_PARTY = {"loggedIn": True, "authMethod": "third_party", "analyticsDisabled": True}


@pytest.mark.parametrize(
    "completed",
    [
        *(
            subprocess.CompletedProcess([], 0, stdout=json.dumps(status), stderr="")
            for status in (
                {**_THIRD_PARTY, "apiProvider": "anthropicAws"},
                {**_THIRD_PARTY, "apiProvider": "bedrock"},
                {**_THIRD_PARTY, "apiProvider": "future-provider"},
                {"loggedIn": False, "authMethod": "claude.ai", "subscriptionType": "max"},
                {"loggedIn": True, "authMethod": "other", "subscriptionType": "max"},
                {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": ""},
                {"loggedIn": True, "authMethod": "claude.ai"},
            )
        ),
        *(subprocess.CompletedProcess([], 0, stdout=stdout, stderr="diagnostic") for stdout in ("not-json", "null", "[]")),
        subprocess.CompletedProcess([], 1, stdout="", stderr="auth failed"),
        FileNotFoundError("claude"),
        UnicodeDecodeError("utf-8", b"\\xff", 0, 1, "invalid start byte"),
        subprocess.TimeoutExpired(["claude", "auth", "status"], 5),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else f"rc{value.returncode}-{value.stdout[:24]}",
)
def test_unconfirmed_subscription_status_uses_five_minute_ttl(
    monkeypatch: pytest.MonkeyPatch, completed: subprocess.CompletedProcess[Any] | BaseException
) -> None:
    _auth_status(monkeypatch, completed)
    assert _wait_schedule.get_prompt_cache_ttl("main") == "5m"


@pytest.mark.parametrize(
    ("environment", "expected_wait", "expected_cli_wait"),
    [
        ({"CLAUDECODE": "1", _MAIN_ENV: "1h"}, 1740.0, 1740.0),
        ({"CLAUDECODE": "1", _MAIN_ENV: "5m"}, 270.0, 270.0),
        ({_MAIN_ENV: "1h"}, 270.0, 270.0),
        ({"CLAUDECODE": "1", _MAIN_ENV: "1h", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, 240.0, 1740.0),
        ({"CLAUDECODE": "1", _MAIN_ENV: "1h", "AGENT_TOOLKIT_OWNER_SESSION": "owner"}, 240.0, 1740.0),
        ({"CLAUDECODE": "1", _MAIN_ENV: "5m", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, 240.0, 270.0),
    ],
    ids=["1h", "5m", "unknown-host", "delegated-1h", "owner-1h", "delegated-5m"],
)
def test_wait_timeouts_follow_ttl_host_and_delegation(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str], expected_wait: float, expected_cli_wait: float
) -> None:
    """MCP内の待機は委譲先で240秒へ収める。CLIの待機は保持期間とホストだけから導く。

    CLIはMCPのツール呼び出しを経由しないため、240秒を適用すると背景待機が約4分ごとに終了と再発行を反復する。
    """
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    _forbid_auth_status(monkeypatch)
    assert _wait_schedule.get_wait_timeout("main") == expected_wait
    assert _wait_schedule.get_cli_wait_timeout("main") == expected_cli_wait


def test_rejects_unknown_request_bucket() -> None:
    with pytest.raises(ValueError, match="未対応のrequest bucket"):
        _wait_schedule.get_prompt_cache_ttl("worker")
    with pytest.raises(ValueError, match="未対応のrequest bucket"):
        _wait_schedule.get_wait_timeout("worker")


# test-copy-contract: 待機値が独立したホスト上限1800秒とTTL3600秒を下回り、ホスト先行打切りとcache満了を防ぐ制約を検査する。
def test_1h_wait_timeout_below_host_limits() -> None:
    """保持期間1hの待機上限は、Bashツールの背景実行で上限を指定しない場合の1800秒とキャッシュTTLの3600秒を下回る。

    CLIの`atk agents wait`は外側の`timeout`を付けずに背景実行で待つため、上限が1800秒以上になると
    ホストが先に待機を打ち切り、終了コード3を受けて待機を再発行できない。3600秒以上ではキャッシュが満了してから戻る。
    """
    limit = _wait_schedule._WAIT_TIMEOUT_FOR_1H_TTL  # pylint: disable=protected-access
    assert limit < 1800.0
    assert limit < 3600.0
