"""管理サービスを起動する時に、子へ渡す環境を実プロセスで確かめる。  pyfltr: allow-comment"""

import json
import os
import pathlib
import sys

import pytest

from agent_toolkit._agents_server import child_environment, service_forward, service_transport
from agent_toolkit._common import plugin_environment, runtime_environment
from agent_toolkit._testing.service_stand_in import write_service_stand_in


def _launched_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> dict[str, str]:
    """`environment`を持つ呼出元から代替サービスを起動し、サービスが受け取った環境を返す。  pyfltr: allow-comment"""
    directory = tmp_path / "services" / "agents-server"
    root = tmp_path / "root"
    signals = tmp_path / "signals"
    signals.mkdir()
    (signals / "go").touch()
    write_service_stand_in(root, signals)
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)
    caller = runtime_environment.CallerContext(environment, tmp_path)
    service_forward.ensure_service(caller, root, python=pathlib.Path(sys.executable))
    return json.loads((signals / "environment.json").read_text(encoding="utf-8"))


@pytest.mark.windows
def test_service_inherits_launcher_environment_except_caller_specific_names(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理サービスは起動者の通常の環境を引き継ぎ、会話・呼出元・端末に固有の名前だけを持たない。  pyfltr: allow-comment

    2026-12-04、許可した名前だけで起動した管理サービスの子がWindowsで`PROCESSOR_ARCHITECTURE`を持たず、
    アーキテクチャの照会に失敗した時だけ別の共有依存環境を探して「共有依存環境が未準備」で終了した（PR #313）。
    """
    inherited = {
        "PROCESSOR_ARCHITECTURE": "AMD64",
        "COMSPEC": "C:\\Windows\\system32\\cmd.exe",
        "LANG": "ja_JP.UTF-8",
        "HTTPS_PROXY": "http://proxy.invalid:8080",
        "SSL_CERT_FILE": str(tmp_path / "ca.pem"),
        "UV_INDEX_URL": "https://index.invalid/simple",
        plugin_environment.RUNTIME_DATA_ENV: str(tmp_path / "runtime-data"),
    }
    excluded = {
        "CLAUDE_CODE_SESSION_ID": "conversation",
        "CODEX_THREAD_ID": "thread",
        "CLAUDE_PLUGIN_ROOT": str(tmp_path / "root"),
        "ANTHROPIC_API_KEY": "launcher-key",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "launcher-claude"),
        "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE": "minimal",
        "TMUX_PANE": "%1",
        "VIRTUAL_ENV": str(tmp_path / "launcher-venv"),
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "launcher-venv"),
    }
    environment = _launched_environment(tmp_path, monkeypatch, {**os.environ, **inherited, **excluded})
    assert {name: environment.get(name) for name in inherited} == inherited
    assert not {name.casefold() for name in environment} & {name.casefold() for name in excluded}
    assert environment[service_transport.AUTO_PUBLISH_ENV] == "1"


@pytest.mark.windows
def test_launcher_credentials_do_not_reach_another_conversations_delegate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会話Aがトークン付きで起動したサービスから、トークンの無い会話Bの委譲先へAのトークンが届かない。  pyfltr: allow-comment

    Claude Agent SDKは委譲先の環境を、サービスのプロセス環境へ呼出元の環境を重ねて作り、名前を消せない。
    """
    credentials = {
        "GH_TOKEN": "a-gh",
        "GITHUB_TOKEN": "a-github",
        "NPM_TOKEN": "a-npm",
        "MCP_CLIENT_SECRET": "a-mcp",
        "Example_Api_Key": "a-key",
        "DB_PASSWORD": "a-password",
        "SERVICE_CREDENTIALS": "a-credentials",
    }
    folded = {name.casefold() for name in credentials}
    conversation_b = {name: value for name, value in os.environ.items() if name.casefold() not in folded}
    service = _launched_environment(tmp_path, monkeypatch, {**conversation_b, **credentials})
    with runtime_environment.bind(runtime_environment.CallerContext(conversation_b, tmp_path)):
        delegate = {**service, **child_environment.inherited()}
    assert not {name.casefold() for name in delegate} & folded
    assert delegate.get("PATH") == conversation_b.get("PATH")
