import dataclasses
import os
import pathlib

from agent_toolkit._atk import config as _config
from agent_toolkit._atk import config_settings
from agent_toolkit._common import storage_locations


@dataclasses.dataclass(frozen=True)
class PlansConfig:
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


def linux_unit_path() -> pathlib.Path:
    return storage_locations.process_home() / ".config" / "systemd" / "user" / "atk-serve.service"


def resident() -> bool:
    value = _config.resolve_mutable_setting(config_settings.SERVE_SERVICE_SETTING)
    return linux_unit_path().is_file() if value == "auto" else value == "true"


def resolve_config(*, host: str | None = None, port: int | None = None, read_only: bool = False) -> ServeConfig:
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
