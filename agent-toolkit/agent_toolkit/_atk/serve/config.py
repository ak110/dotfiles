import dataclasses
import os

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import config_settings


@dataclasses.dataclass(frozen=True)
class PlansConfig:
    # 未指定時はprivate-notes配下のplansと`~/.claude/plans`の2つのrootを用いる。
    root: str | None = None
    remote_hosts: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class SessionsConfig:
    remote_hosts: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class ServeConfig:
    host: str
    port: int
    plans: PlansConfig = dataclasses.field(default_factory=PlansConfig)
    sessions: SessionsConfig = dataclasses.field(default_factory=SessionsConfig)
    host_source: str = "atk config"
    port_source: str = "atk config"
    encrypted_transport: bool = False


def installed() -> bool:
    return _config.resolve_mutable_setting("serve_installed") != "false"


def resolve_config(*, host: str | None = None, port: int | None = None, read_only: bool = False) -> ServeConfig:
    """CLI、`AGENT_TOOLKIT_SERVE_HOST`・`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の実効値の順で設定を解決する。

    `atk config`の実効値は環境変数`AGENT_TOOLKIT_CONFIG_SERVE_*`、保存値、省略時の値の順に決まる。
    """
    shared = None
    if read_only:
        path = config_settings.shared_settings_path()
        shared = config_settings.load_shared_settings(path) if path is not None else {}
    resolved_host = host
    if resolved_host is None:
        resolved_host = os.environ.get("AGENT_TOOLKIT_SERVE_HOST") or _config.resolve_mutable_setting(
            "serve_host", shared=shared
        )
    resolved_port = port
    if resolved_port is None:
        raw_port = os.environ.get("AGENT_TOOLKIT_SERVE_PORT")
        if raw_port is not None:
            try:
                resolved_port = int(raw_port)
            except ValueError as error:
                raise ValueError("AGENT_TOOLKIT_SERVE_PORTは整数で指定してください") from error
        else:
            resolved_port = int(_config.resolve_mutable_setting("serve_port", shared=shared))
    if not isinstance(resolved_host, str) or not resolved_host.strip():
        raise ValueError("hostは空でない文字列で指定してください")
    if not isinstance(resolved_port, int) or isinstance(resolved_port, bool) or not 1 <= resolved_port <= 65535:
        raise ValueError("portは1から65535までの整数で指定してください")
    remote_hosts = _config.parse_remote_hosts(_config.resolve_mutable_setting("remote_hosts", shared=shared))
    encrypted_transport = _config.resolve_mutable_setting("serve_encrypted_transport", shared=shared) == "true"
    return ServeConfig(
        resolved_host,
        resolved_port,
        PlansConfig(remote_hosts=remote_hosts),
        SessionsConfig(remote_hosts=remote_hosts),
        host_source=(
            "--host"
            if host is not None
            else "AGENT_TOOLKIT_SERVE_HOST"
            if os.environ.get("AGENT_TOOLKIT_SERVE_HOST")
            else "atk config"
        ),
        port_source=(
            "--port"
            if port is not None
            else "AGENT_TOOLKIT_SERVE_PORT"
            if "AGENT_TOOLKIT_SERVE_PORT" in os.environ
            else "atk config"
        ),
        encrypted_transport=encrypted_transport,
    )
