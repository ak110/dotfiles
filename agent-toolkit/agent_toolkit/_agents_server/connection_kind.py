"""委譲先が使う課金の接続の種別を、一覧と状態ファイルに出す値へまとめる。  pyfltr: allow-comment

接続の記録から種別が決まるものは記録から求める。
ホストの認証を引き継ぐClaudeとCodexは、接続が決まった時に確かめて`confirmed_connection`へ残す。
表示のたびに設定を読むと、後の設定変更で過去の会話の種別の表示まで変わるためである。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from agent_toolkit._agents_server.claude_options import _parent_settings
from agent_toolkit._agents_server.codex_instructions import logged_in_payment
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import codex_connection
from agent_toolkit._common import claude_connection

if TYPE_CHECKING:
    from agent_toolkit._agents_server.session_state import SessionState

_LOGIN_QUERY_SECONDS = 10
"""表示のためのログインの照会で、turnの開始を待たせる上限。  pyfltr: allow-comment"""


async def inherited_claude(env: Mapping[str, str], cwd: str) -> str | None:
    confirmed = await run_file_operation(
        lambda: claude_connection.inherited_subscription(env, cwd=cwd, parent=_parent_settings())
    )
    return "subscription" if confirmed else None


async def confirm_codex(
    session: SessionState, request: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
) -> None:
    """接続先が決まったCodexの会話へ種別を残す。  pyfltr: allow-comment

    `request`は、接続を設定していない環境のログインの確認に使う。
    """
    provider = session.codex_model_provider
    if provider is not None:
        session.confirmed_connection = await run_file_operation(
            lambda: codex_connection.provider_kind(provider, subscription_provider=session.codex_subscription_provider)
        )
    elif request is not None and session.codex_state_provider == codex_connection.SUBSCRIPTION_PROVIDER:
        try:
            async with asyncio.timeout(_LOGIN_QUERY_SECONDS):
                session.confirmed_connection = await logged_in_payment(request, None)
        except TimeoutError:
            session.confirmed_connection = None
    else:
        session.confirmed_connection = None
