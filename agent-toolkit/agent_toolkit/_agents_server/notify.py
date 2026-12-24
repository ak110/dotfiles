"""自分を起動した委譲元へ通知を送る。待機結果で受け取るのは委譲先を起動した主体である。

宛先は`AGENT_TOOLKIT_OWNER_SESSION`の所有者sessionから解決し、会話IDの索引は読まない。
現在のsession識別子から解決すると、委譲先が自分自身を宛先と誤認するためである。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import uuid
from collections.abc import Mapping
from typing import Literal

from agent_toolkit._agents_server import shared_layout, shared_roots
from agent_toolkit._atk import outcome
from agent_toolkit._common import agents_db
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.next_action import report_failure
from agent_toolkit._common.rejection import Check


def send_notification(
    body: str,
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
) -> int:
    if not body.strip():
        report_failure(
            Check.MISTAKE.explain("通知本文は空文字列または空白だけにできません"),
            next_action="空でない本文を`--body`か`--body-file`で渡して再実行してください",
        )
        return 5

    if agent_id := (os.environ if environment is None else environment).get(agents_db.AGENT_ENV):
        delivery = auto_message(body, source="agents-notify", kind="delivery", attributes={"from": f"delegate:{agent_id}"})
        with agents_db.connect(state_root) as connection:
            message_id = agents_db.post(connection, agent_id, "notice", {"sent_at": agents_db.now(), "body": delivery})
        if message_id is None:
            report_failure(
                "この担当は破棄済みか記録がないため、委譲元へ通知を届けられない",
                next_action="再送せず、同じ本文を完了報告へ含める",
            )
            return 4
        outcome.report_success("委譲元へ通知を1件保存した")
        return 0

    identity = shared_roots.resolve_status_file_identity(os.environ if environment is None else environment)
    if identity is None or identity.host_session_id is None:
        report_failure(
            "委譲先のsession識別子またはルートsessionを解決できません",
            next_action=(
                "`atk agents notify`はagents_serverが起動した委譲先の中でだけ使える。"
                "ルートのsessionでは通知は不要なため、結果は通常の応答で返す"
            ),
        )
        return 4

    identity = shared_roots.with_conversation_id(identity, state_root)
    save_notification(body, identity, state_root=state_root)
    outcome.report_success("委譲元へ通知を1件保存した")
    return 0


def save_notification(
    body: str,
    identity: shared_roots.StatusFileIdentity,
    *,
    state_root: pathlib.Path | None = None,
    actor: Literal["delegate", "server"] = "delegate",
) -> None:
    directory = shared_layout.notices_directory(identity.root_session_id, state_root)
    directory.mkdir(parents=True, exist_ok=True)

    delivery_body = auto_message(
        body,
        source="agents-notify",
        kind="delivery",
        attributes={"from": f"{actor}:{identity.host_session_id}"},
    )
    payload = (
        json.dumps(
            {
                "version": 1,
                "session_id": identity.host_session_id,
                "sent_at": datetime.datetime.now().astimezone().isoformat(),
                "body": delivery_body,
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    sent_at = datetime.datetime.now().astimezone()
    path = directory / f"{identity.host_session_id}.{sent_at.strftime('%Y%m%dT%H%M%S%f')}.{uuid.uuid4().hex[:16]}.json"
    atomic_write(path, payload)
