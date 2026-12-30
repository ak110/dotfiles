"""自分を起動した委譲元へ通知を送る。待機結果で受け取るのは委譲先を起動した主体である。

宛先は`AGENT_TOOLKIT_OWNER_SESSION`の所有者セッションから解決し、会話IDの索引は読まない。
現在のセッション識別子から解決すると、委譲先が自分自身を宛先と誤認するためである。 pyfltr: allow-comment(判断の理由)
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
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


class NoRecipientError(ActionableError):
    pass


def send_notification(
    body: str,
    *,
    environment: Mapping[str, str] | None = None,
    state_root: pathlib.Path | None = None,
) -> int:
    if not body.strip():
        outcome.report_failure(
            Check.MISTAKE.explain("通知本文は空文字列または空白だけにできません"),
            next_action="空でない本文を`--body`か`--body-file`で渡して再実行してください",
        )
        return 5
    try:
        deliver(body, environment=environment, state_root=state_root)
    except NoRecipientError as error:
        outcome.report_failure(error.reason, next_action=error.next_action)
        return 4
    outcome.report_success("委譲元へ通知を1件保存した")
    return 0


def notify_owner(body: str) -> bool:
    try:
        deliver(body)
    except NoRecipientError:
        return False
    return True


def deliver(body: str, *, environment: Mapping[str, str] | None = None, state_root: pathlib.Path | None = None) -> None:
    values = os.environ if environment is None else environment
    if agent_id := values.get(agents_db.AGENT_ENV):
        delivery = auto_message(body, source="agents-notify", kind="delivery", attributes={"from": f"delegate:{agent_id}"})
        with agents_db.connect(state_root) as connection:
            message_id = agents_db.post(connection, agent_id, "notice", {"sent_at": agents_db.now(), "body": delivery})
        if message_id is None:
            raise NoRecipientError(
                "この担当は破棄済みか記録がないため、委譲元へ通知を届けられない",
                next_action="再送せず、同じ本文を完了報告へ含める",
            )
        return

    identity = shared_roots.resolve_status_file_identity(values)
    if identity is None or identity.host_session_id is None:
        raise NoRecipientError(
            "委譲先のセッション識別子またはルートセッションを解決できません",
            next_action=(
                "`atk agents notify`はagents_serverが起動した委譲先の中でだけ使える。"
                "ルートのセッションでは通知は不要なため、結果は通常の応答で返す"
            ),
        )
    save_notification(body, shared_roots.with_conversation_id(identity, state_root), state_root=state_root)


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
