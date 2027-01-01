from __future__ import annotations

from collections.abc import Mapping, MutableMapping

from agent_toolkit._agents_server import logging_config
from agent_toolkit._atk import claude_connection as claude_settings
from agent_toolkit._common import claude_connection, delegated_session, inherited_venv, mcp_environment, runtime_environment

_INHERITED: dict[str, str] = {}

THREAD_LIMITS = {
    "RAYON_NUM_THREADS": "2",
    "RIPGREP_THREADS": "2",
    "DOTNET_PROCESSOR_COUNT": "2",
    "CARGO_BUILD_JOBS": "4",
}
"""静的検査・検索・C#とRustのコンパイルは、指定がなければ論理CPUと同じ数の処理を一度に動かす。
担当が並ぶホストでは、所要が延びる代わりに、動くか待つスレッドを減らす。
測定はdocs/development/design-agents-server.md「同時に動かす委譲先の上限」にある。
pyfltr: allow-comment(外部制約)
"""


def prepare(environment: MutableMapping[str, str]) -> None:
    environment.pop(delegated_session.HANDOFF_PATH_ENV, None)
    environment.pop(delegated_session.SLOT_PRIORITY_ENV, None)
    paths = claude_settings.isolation_env_files()
    keys = claude_connection.api_environment_keys(paths) | {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"}
    for key in keys:
        if key in environment:
            _INHERITED[key] = environment.pop(key)


def inherited(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    source = runtime_environment.environment() if environment is None else environment
    result = dict(source) if runtime_environment.current() is not None else {**_INHERITED, **source}
    inherited_venv.strip_inherited_venv(result)
    inherited_venv.strip_distribution_pythonpath(result)
    mcp_environment.strip_conversation_context(result)
    result.pop(delegated_session.HANDOFF_PATH_ENV, None)
    result.pop(delegated_session.SLOT_PRIORITY_ENV, None)
    result.pop(logging_config.LAUNCH_RECORD_ENV, None)
    limit_threads(result)
    return result


def limit_threads(environment: MutableMapping[str, str]) -> None:
    for name, limit in THREAD_LIMITS.items():
        environment.setdefault(name, limit)
