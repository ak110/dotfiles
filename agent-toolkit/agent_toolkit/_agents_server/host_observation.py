from __future__ import annotations

import pathlib

import psutil

from agent_toolkit._common import process_identity

_HOST_EXECUTABLES = frozenset({"codex", "claude", "agy", "antigravity", "opencode", "gemini"})


def observe_host(peer_pid: int) -> tuple[process_identity.ProcessPayload | None, str | None]:
    """uv等の中間親を越え、接続元（MCPの転送かatkのCLI）の祖先のホストCLIを所有主体として観測する。  pyfltr: allow-comment"""
    try:
        for process in process_identity.parents(psutil.Process(peer_pid)):
            # pyfltr: allow-comment ネイティブ版Claude Codeは実行ファイル名がバージョン番号のため、プロセス名でも判定する。
            names = {pathlib.Path(process.exe()).name, process.name()}
            if not any(name.lower().removesuffix(".exe") in _HOST_EXECUTABLES for name in names):
                continue
            arguments = process.cmdline()
            settings = None
            for index, value in enumerate(arguments):
                if value.startswith("--settings="):
                    settings = value.removeprefix("--settings=") or None
                elif value == "--settings" and index + 1 < len(arguments):
                    settings = arguments[index + 1]
            if settings and not settings.lstrip().startswith("{"):
                settings = str((pathlib.Path(process.cwd()) / settings).resolve())
            return process_identity.ProcessIdentity.capture(process).payload(), settings
    except psutil.Error:
        return None, None
    return None, None
