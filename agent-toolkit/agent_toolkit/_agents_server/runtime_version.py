import logging
import os
import pathlib
import re

from agent_toolkit._agents_server import service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment, service_distribution

_LOGGER = logging.getLogger(__name__)
_GENERATION = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?")


def observe() -> tuple[bool, str | None]:
    """共有領域の受付世代を`(稼働中か, 稼働バージョン)`で返す。 pyfltr: allow-comment

    受付中の世代がないか、その受付プロセスが終了していれば未起動の`(False, None)`とする。
    MCP接続を持つ会話がない間はアイドル終了して常駐しないため、未起動は版照合の失敗ではない。
    受付プロセスが生きていて版を確かめられなければ`(True, None)`とする。
    """
    caller = runtime_environment.CallerContext(os.environ, pathlib.Path.cwd())
    return _observe(service_distribution.normal_namespace(caller))


def observe_isolated() -> tuple[str, str | None] | None:
    caller = runtime_environment.CallerContext(os.environ, pathlib.Path.cwd())
    root = pathlib.Path(__file__).resolve().parents[2]
    directory = service_transport.namespace(service_transport.plugin_caller(caller, root))
    if directory == service_distribution.normal_namespace(caller):
        return None
    return directory.name, _observe(directory)[1]


def _observe(directory: pathlib.Path) -> tuple[bool, str | None]:
    try:
        (directory / "generations.json").stat()
    except FileNotFoundError:
        return False, None
    except OSError as error:
        _LOGGER.warning("agents_serverの稼働中の版を取得できない: 世代の記録を読めない（%s）", type(error).__name__)
        return True, None
    registry = GenerationRegistry(directory)
    try:
        current = registry.current()
        if not current or not current.get("ready") or not service_transport.process_alive(current.get("process")):
            return False, None
        result = service_rpc.request_sync(current, "ping", {}, timeout=3)
        generation = current["generation"]
        version = current["version"]
        if (
            isinstance(result, dict)
            and result.get("generation") == generation
            and isinstance(generation, str)
            and _GENERATION.fullmatch(generation)
            and isinstance(version, str)
            and _VERSION.fullmatch(version)
            # pyfltr: allow-comment 引き継ぎの確定の追記は同じ起動単位のまま起きるため、pingした起動単位と版だけを照合する。
            and (after := registry.current()) is not None
            and (after.get("generation"), after.get("process"), after.get("version"))
            == (generation, current["process"], version)
        ):
            return True, f"{version}/{generation}"
        reason = "応答が受付中の世代と一致しない"
    except (OSError, EOFError, RuntimeError, ValueError, KeyError, TypeError) as error:
        reason = type(error).__name__
    _LOGGER.warning("agents_serverの稼働中の版を取得できない: %s", reason)
    return True, None
