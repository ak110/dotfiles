"""コメントの受付を撤去する前（2026年12月6日より前）の記録を、記録の再生なしに今の形へ読み替える。  pyfltr: allow-comment

旧版の環境が無くなったら、このモジュールごと消す。
"""

from __future__ import annotations

import json
from typing import Any

from agent_toolkit._atk.loop import model as m

REMOVED_COMMENT = "コメントの受付は撤去した。操作は/interveneの会話から依頼する"


_REMOVED_ACTIONS = frozenset({"submit_wi", "abort"})
_REMOVED_APPLY = frozenset({"judgment_id", "text", "quote", "applied"})


def read_state(raw: bytes) -> m.LoopState:
    return m.LoopState.model_validate_json(current_json(raw))


def read_response(raw: bytes) -> m.Response:
    """`responses/`の処置を読む。撤去前の処置が持つ判断の識別子は捨てる。  pyfltr: allow-comment"""
    data = json.loads(raw)
    if isinstance(data, dict) and "judgment_id" in data:
        raw = json.dumps({key: value for key, value in data.items() if key != "judgment_id"}).encode()
    return m.Response.model_validate_json(raw)


def current_json(raw: bytes, *, key: str | None = None) -> bytes | str:
    """状態のJSON（`key`を指定すればその欄の状態）が撤去前の形なら、今の形のJSONへ直す。  pyfltr: allow-comment

    読めないJSONはそのまま返し、呼び出し側の検証で誤りにする。
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    state = data.get(key) if key is not None and isinstance(data, dict) else data
    if not isinstance(state, dict) or "requests" not in state:
        return raw
    current = _without_comments(state)
    return json.dumps({**data, key: current} if key is not None else current)


def _without_comments(data: dict[str, Any]) -> dict[str, Any]:
    """判断を待つコメントの要求には却下の処置を積み、コメントの判断と撤去した欄・操作を捨てる。  pyfltr: allow-comment"""
    state = {key: value for key, value in data.items() if key != "requests"}
    answers = {
        f"legacy-{request_id}": {
            "effect_id": f"legacy-{request_id}",
            "kind": "write_response",
            "response": {"request_id": request_id, "at": request["at"], "status": "rejected", "text": REMOVED_COMMENT},
        }
        for request_id, request in data["requests"].items()
        if request_id not in data.get("waiting_responses", {})
    }
    state["judgments"] = {
        key: {name: value for name, value in pending.items() if name != "lanes"}
        for key, pending in data.get("judgments", {}).items()
        if pending.get("kind") != "comment"
    }
    state["waiting_responses"] = {
        key: {name: value for name, value in waiting.items() if name not in ("judgment_id", "text")}
        for key, waiting in data.get("waiting_responses", {}).items()
    }
    for slot in ("outbox", "inflight"):
        state[slot] = {
            key: _current_effect(effect)
            for key, effect in data.get(slot, {}).items()
            if not (effect.get("kind") == "start_judgment" and effect.get("input", {}).get("kind") == "comment")
        }
    state["outbox"] = {**state["outbox"], **answers}
    return state


def _current_effect(effect: dict[str, Any]) -> dict[str, Any]:
    if effect.get("kind") == "write_response":
        response = {key: value for key, value in effect["response"].items() if key != "judgment_id"}
        return effect | {"response": response}
    if effect.get("kind") != "apply_actions":
        return effect
    kept = {key: value for key, value in effect.items() if key not in _REMOVED_APPLY}
    return kept | {"actions": [action for action in effect["actions"] if action.get("kind") not in _REMOVED_ACTIONS]}
