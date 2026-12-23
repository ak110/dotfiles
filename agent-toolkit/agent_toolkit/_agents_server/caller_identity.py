"""操作を頼んだ会話のIDと、担当の状態を置く場所を、呼出元の環境から決める。  pyfltr: allow-comment"""

from __future__ import annotations

from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import shared_roots
from agent_toolkit._common import delegated_session, runtime_environment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


def resolve(
    caller: runtime_environment.CallerContext,
    params: CallToolRequestParams,
    *,
    identifier_override: str | None = None,
) -> tuple[str | None, dict[str, str], bool]:
    env = dict(caller.environment)
    metadata = params.meta
    identifier = metadata.get("threadId") if metadata else None
    if identifier is not None and (not isinstance(identifier, str) or not shared_roots.valid_session_id(identifier)):
        raise ActionableError(
            Check.MISTAKE.explain("MCPリクエストのthreadIdが不正"),
            next_action="ホストのMCPリクエストの会話IDを確認して再接続する",
        )
    if identifier is not None:
        env["CODEX_THREAD_ID"] = identifier
    elif env.get("CLAUDE_CODE_SESSION_ID"):
        env.pop("CODEX_THREAD_ID", None)
    native_codex = bool(env.get("CODEX_THREAD_ID"))
    if identifier_override is not None:
        identifier = identifier_override
    if identifier is None:
        identifier = delegated_session.current_conversation_session_id(env)
        writer = env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
        if not identifier or (writer and not native_codex and not env.get("CLAUDE_CODE_SESSION_ID")):
            identifier = writer
    if identifier and not shared_roots.valid_session_id(identifier):
        raise ActionableError(
            Check.MISTAKE.explain("MCP接続の会話IDが不正"), next_action="接続元の会話識別子を確認して再接続する"
        )
    return identifier, env, native_codex


def status_identity(identifier: str, env: dict[str, str], native_codex: bool) -> shared_roots.StatusFileIdentity:
    """会話の状態の置き場所を返す。Codexの通常の会話では、`env`へ会話IDを書き足す。  pyfltr: allow-comment"""
    writer = env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
    if native_codex and not writer:
        env["CODEX_THREAD_ID"] = identifier
        return shared_roots.StatusFileIdentity(identifier, "root.json", None)
    identity_env = env
    if writer and writer == identifier:
        # agyの実会話IDは通知の送信元に使うため保持する。  # pyfltr: allow-comment
        identity_env = {key: value for key, value in env.items() if key != "ANTIGRAVITY_CONVERSATION_ID"}
    identity = shared_roots.resolve_status_file_identity(identity_env)
    if identity is None and not identifier.startswith(shared_roots.PROCESS_ROOT_PREFIX):
        root = shared_roots.resolve_root_session_id(identity_env)
        host = delegated_session.current_conversation_session_id(identity_env) or writer
        if root is None or host != identifier:
            raise ActionableError(
                Check.OWNER.explain("呼出元の会話と状態を所有するrootの組を特定できません"),
                next_action="接続元の会話IDと所有会話を確認してから再接続する",
            )
        identity = shared_roots.StatusFileIdentity(root, f"{identifier}.json", identifier)
    return identity or shared_roots.create_process_root_identity()
