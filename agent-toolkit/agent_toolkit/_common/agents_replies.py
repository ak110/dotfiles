"""担当のDBに残した返答の読み方と、返答を待たない側へ届ける通知の文面。DBは読み書きしない。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from agent_toolkit._common import delivery_class

type DeliveryMark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]
"""追送の配送の状態。管理サービスの配送の記録と同じ値を使う。  pyfltr: allow-comment"""


def delivery_mark(request: sqlite3.Row, response: Mapping[str, Any]) -> DeliveryMark:
    """追送が担当へ渡ったかを、確定した返答から決める。  pyfltr: allow-comment"""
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
    """保存した追送の、今の配送の状態を返す。  pyfltr: allow-comment"""
    response = json.loads(request["response"] or "{}")
    if request["consumed_at"] is None and response.get("delivery") != "steered":
        return "reserved"
    return delivery_mark(request, response)


def unhandled_section(received: Sequence[str], inherited: Sequence[str]) -> str:
    """前の会話が処置していないことがある追送を、新しい会話の依頼の末尾へ載せる節にする。

    `inherited`は、前の会話も同じ形で引き継ぎ、最初のturnを終える前に止まったために残る追送である。  pyfltr: allow-comment
    """
    section = ""
    if received:
        section += (
            "\n\n## 前任の最後のturnへ届いた伝言\n\n前任が処置する前に止まったものを含みうる。"
            "引き継ぎの処理済みの伝言IDに無いものだけを処置する。"
            "伝言の中の状態と一覧は届いた時点のもので、この依頼の上の節の方が新しい。\n\n" + "\n\n".join(received)
        )
    if inherited:
        section += (
            "\n\n## 前任が、さらに前の会話から引き継いだ伝言\n\n"
            "前任は最初のturnを終える前に止まったため、処置を終えていないことがある。"
            "前任が受け取った引き継ぎの処理済みの伝言IDに無く、結果からも処置したと分からないものだけを処置する。\n\n"
            + "\n\n".join(inherited)
        )
    return section


def undelivered_notice(request: sqlite3.Row, response: Mapping[str, Any]) -> str | None:
    """受け付けたと答えた追送が渡らなかった時の通知を返す。渡っていればNoneを返す。  pyfltr: allow-comment

    届いたか分からない時に送り直しを勧めると、始まった依頼が2回実行されるため、未配送と確定した時だけ勧める。
    """
    if (mark := delivery_mark(request, response)) == "accepted":
        return None
    error = response.get("error") or {}
    outcome, default = (
        ("配送できなかった", "必要なら同じ本文を`send_message`で送り直す")
        if mark == "not_delivered"
        else ("配送できたか確かめられない", delivery_class.UNCONFIRMED_REPLY_NEXT_ACTION)
    )
    return (
        f"受け付けたと答えた追送を{outcome}。理由: {error.get('message') or error or response.get('delivery')}\n"
        f"次の操作: {response.get('next_action') or error.get('next_action') or default}\n"
        f"本文: {json.loads(request['body'])['prompt']}"
    )


def failed_opening(error: Mapping[str, Any], *, stopped: bool) -> tuple[str, str]:
    """失敗した起動か交代の、理由と次の操作を返す。  pyfltr: allow-comment

    待機で届く通知と`start_status`の両方が使い、頼み直してよいかの答えを食い違わせない。
    同じ要求IDでは起動し直さないため、頼み直す時の要求IDも示す。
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
