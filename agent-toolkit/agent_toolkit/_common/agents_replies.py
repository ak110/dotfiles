from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from agent_toolkit._common import delivery_class

POLICIES_HEADING = "## AWIの先行適用（前の一覧を置き換える）"

type DeliveryMark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]


def delivery_mark(request: sqlite3.Row, response: Mapping[str, Any]) -> DeliveryMark:
    delivery, error = response.get("delivery"), response.get("error") or {}
    if delivery in {"steered", "reply_started", "queued"}:
        return "accepted"
    refused = (
        request["taken_by"] is None
        or error.get("type") == "Closed"
        or error.get("delivery_class") in {delivery_class.RESENDABLE, delivery_class.REJECTED}
        or delivery not in {None, "reply_ambiguous"}
    )
    return "not_delivered" if refused else "unconfirmed"


def sent_mark(request: sqlite3.Row) -> DeliveryMark:
    response = json.loads(request["response"] or "{}")
    if request["consumed_at"] is None and response.get("delivery") != "steered":
        return "reserved"
    return delivery_mark(request, response)


def unhandled_section(received: Sequence[str], inherited: Sequence[str], *, last_reply: str | None = None) -> str:
    section = ""
    if received:
        if last_reply is not None:
            reply_body = last_reply if last_reply.strip() else "（応答の本文なし）"
            section += (
                "\n\n## 前任の最後のターンへ届いた伝言\n\n"
                "前任はこのターンを正常に終えている。"
                "下の「前任の最後の応答」とこの依頼の上の節（起動時点の状態・引き継ぎ）から処置済みと分かる伝言はもう一度処置せず、"
                "処置が漏れているものだけを処置する。"
                "伝言の中の状態と一覧は届いた時点のもので、この依頼の上の節の方が新しい。\n\n"
                + "\n\n".join(received)
                + f"\n\n### 前任の最後の応答\n\n{reply_body}"
            )
        else:
            section += (
                "\n\n## 前任の最後のターンへ届いた伝言\n\n前任が処置する前に止まったものを含みうる。"
                "引き継ぎの処理済みの伝言IDに無いものだけを処置する。"
                "伝言の中の状態と一覧は届いた時点のもので、この依頼の上の節の方が新しい。\n\n" + "\n\n".join(received)
            )
    if inherited:
        section += (
            "\n\n## 前任が、さらに前の会話から引き継いだ伝言\n\n"
            "前任は最初のターンを終える前に止まったため、処置を終えていないことがある。"
            "前任が受け取った引き継ぎの処理済みの伝言IDに無く、結果からも処置したと分からないものだけを処置する。\n\n"
            + "\n\n".join(inherited)
        )
    return section


def undelivered_notice(request: sqlite3.Row, response: Mapping[str, Any]) -> str | None:
    """届いたか分からない時に送り直しを勧めると、始まった依頼が2回実行されるため、未配送と確定した時だけ勧める。
    pyfltr: allow-comment(判断の理由)
    """
    if (mark := delivery_mark(request, response)) == "accepted":
        return None
    error = response.get("error") or {}
    outcome, default = (
        ("配送できなかった", "必要なら同じ本文を`atk agents send-message`で送り直す")
        if mark == "not_delivered"
        else ("配送できたか確かめられない", delivery_class.UNCONFIRMED_REPLY_NEXT_ACTION)
    )
    return (
        f"受け付けたと答えた追送を{outcome}。理由: {error.get('message') or error or response.get('delivery')}\n"
        f"次の操作: {response.get('next_action') or error.get('next_action') or default}\n"
        f"本文: {json.loads(request['body'])['prompt']}"
    )


def failed_opening(error: Mapping[str, Any], *, stopped: bool) -> tuple[str, str]:
    """失敗した起動か交代の、理由と次の操作を返す。

    待機で届く通知と`start_status`の両方が使い、頼み直してよいかの答えを食い違わせない。
    同じ要求IDでは起動し直さないため、頼み直す時の要求IDも示す。 pyfltr: allow-comment(判断の理由)
    """
    if stopped:
        action = "中断を頼んでいない場合だけ、新しい要求IDで頼み直す"
    elif error.get("next_action"):
        action = f"{error['next_action'].rstrip('。')}。頼み直す時は新しい要求IDを使う"
    else:
        action = "作業場所に途中の変更がないかを確かめ、必要なら新しい要求IDで頼み直す"
    return str(error.get("message") or error), action


def failed_opening_notice(request: sqlite3.Row, error: Mapping[str, Any], *, stopped: bool) -> str:
    reason, action = failed_opening(error, stopped=stopped)
    accepted = "起動" if request["kind"] == "start" else "交代"
    return f"受け付けた{accepted}が失敗し、新しい会話は動いていない。理由: {reason}\n次の操作: {action}"
