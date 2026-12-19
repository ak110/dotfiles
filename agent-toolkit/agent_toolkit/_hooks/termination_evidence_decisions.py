"""終了工程の判断記録と公開CLI。"""

from __future__ import annotations

import json
import os
import pathlib
from typing import TYPE_CHECKING
lazy from typing import Any

from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._hooks.termination_evidence_state import (
        DecisionAction,
        DecisionRecord,
        PublishScopeOrigin,
        PublishScopeRecord,
        PublishScopeValue,
    )

lazy from agent_toolkit._atk.wi import layout, uwi_scan
lazy from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES
lazy from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import session_state, skill_modes
lazy from agent_toolkit._hooks import agent_id, agents_server_observations
lazy from agent_toolkit._hooks.termination_evidence_state import (
    _compact,
    _data,
    _FailureEvidenceError,
    _InactiveWaitError,
    _new_work,
    _sync_queued_inputs,
)


def _waiting_uwi(document: dict[str, Any], session_id: str) -> pathlib.Path:
    path_text = document.get("uwi_file")
    root = uwi_scan.private_notes_root()
    if root is None or not isinstance(path_text, str):
        raise ValueError(Check.MISTAKE.explain("確認待ちには未回答UWIの絶対パスを渡す"))
    path = pathlib.Path(path_text)
    if not path.is_absolute() or path not in layout.iter_entry_paths(root):
        raise ValueError(Check.MISTAKE.explain("確認待ちのUWIはactive状態のキューから取得する"))
    text = path.read_text(encoding="utf-8")
    if layout.entry_state_of(path, text) not in WI_PROCESSABLE_STATES:
        raise ValueError(Check.MISTAKE.explain("確認待ちのUWIはactive状態のキューから取得する"))
    parsed = parse_frontmatter(text)
    if parsed is None or parsed[0].get("type") != "uwi" or parsed[0].get("submitter_session") != session_id:
        raise ValueError(Check.MISTAKE.explain("現在の会話が投入したUWIを指定する"))
    if uwi_scan.is_report(text):
        raise ValueError(Check.MISTAKE.explain("回答を求めない報告は確認待ちに使えない。回答が要る時は質問のUWIを指定する"))
    if uwi_scan.is_uwi_answered(text):
        raise ValueError(Check.MISTAKE.explain("未回答のUWIを指定する"))
    if "quote" in document and document["quote"] != text:
        raise ValueError(Check.MISTAKE.explain("quoteは指定した未回答UWIの全文と一致させるか省略する"))
    return path


def record_decision(document: dict[str, Any]) -> str:
    session_id = document.get("session_id")
    raw_action = document.get("action")
    if (
        not isinstance(session_id, str)
        or not session_id
        or raw_action not in {"start", "cancel", "replace", "resume", "wait", "blocked", "publish-scope"}
    ):
        raise ValueError(Check.MISTAKE.explain("session_idと受理する判断のactionを指定する"))
    action: DecisionAction = raw_action  # type: ignore[assignment] -- 上の集合検査でDecisionActionに限定済み
    if not agent_id.is_main_agent_context({"agent_id": document.get("agent_id", "main")}):
        raise ValueError(Check.AUTHORITY.explain("終了工程の判断はメインが記録する"))
    owner = _delegated_session.owner_session_id(os.environ)
    if owner and owner != session_id:
        raise ValueError(Check.AUTHORITY.explain("現在の会話のsession_idを指定する"))
    if not isinstance(document.get("reason"), str) or not document["reason"].strip():
        raise ValueError(Check.MISTAKE.explain("判断の理由を指定する"))
    entry = document.get("entry")
    if entry is not None:
        if action != "start" or not isinstance(entry, str) or entry not in (*skill_modes.DIALOGUE_WORKS, "answer"):
            raise ValueError(Check.MISTAKE.explain("目的から選んだ対話の作業かanswerをstartで指定する"))
        if _delegated_session.current_conversation_session_id(os.environ) != session_id:
            raise ValueError(Check.MISTAKE.explain("作業の選択は現在の対話で記録する"))
    selected = ""

    def update(state: dict[str, Any]) -> dict[str, Any]:
        nonlocal selected
        data = _data(state, session_id)
        _sync_queued_inputs(data, None)
        evidence: dict[str, str] = {}
        if action == "wait":
            target = document.get("target_session_id")
            child = agents_server_observations.session_record(state, target)
            work_for_wait = data["works"].get(document.get("work_id"), {})
            if target is not None:
                if not isinstance(target, str) or target not in work_for_wait.get("async_targets", {}):
                    raise ValueError(
                        Check.MISTAKE.explain(
                            f"委譲先待機の対象が作業に対応しません: {target}。実際のwork_idと対象sessionを指定する"
                        )
                    )
                if not isinstance(child, dict) or child.get("owner_agent_id") != "main":
                    raise ValueError(
                        Check.OWNER.explain(
                            f"委譲先待機の対象を所有していません: {target}。この作業が起動した所有済みの対象を指定する"
                        )
                    )
                active = agents_server_observations.actively_waited_session_ids([target])
                if child.get("pending_observation") is not True and target not in active:
                    raise _InactiveWaitError(Check.MISTAKE.explain(f"対象sessionの有効なCLI待機がありません: {target}"))
                evidence["target_session_id"] = target
            else:
                evidence["uwi_file"] = str(_waiting_uwi(document, session_id))
        elif action == "blocked":
            call_id = document.get("call_id")
            records = data["calls"].get(call_id)
            if (
                not isinstance(records, list)
                or len(records) != 1
                or records[0].get("kind") != "failure"
                or records[0].get("work_id") != document.get("work_id")
            ):
                raise _FailureEvidenceError(Check.MISTAKE.explain("対象作業の実際の失敗call_idを指定する"))
            if (
                "quote" in document
                and json.dumps(records[0]["response"], ensure_ascii=False, sort_keys=True) != document["quote"]
            ):
                raise ValueError(Check.MISTAKE.explain("quoteは実際の失敗応答全体のJSONと一致させるか省略する"))
            if not isinstance(call_id, str):
                raise _FailureEvidenceError(Check.MISTAKE.explain("対象作業の実際の失敗call_idを指定する"))
            evidence["call_id"] = call_id
        elif action == "publish-scope" and document.get("origin") == "standing-authorization":
            policy = document.get("policy_file")
            input_id = document.get("input_id")
            reference = data["inputs"].get(input_id) if isinstance(input_id, str) else None
            if not isinstance(input_id, str) or not isinstance(reference, dict) or reference.get("human") is not True:
                raise ValueError(Check.AUTHORITY.explain("適用済み認可を使う作業の人間入力のinput_idを渡す"))
            if not isinstance(policy, str) or not pathlib.Path(policy).is_absolute():
                raise ValueError(Check.AUTHORITY.explain("適用済み認可の実在するpolicy_fileを絶対パスで渡す"))
            text = pathlib.Path(policy).read_text(encoding="utf-8")
            if "quote" in document and text != document["quote"]:
                raise ValueError(Check.AUTHORITY.explain("quoteは適用済み認可の全文と一致させるか省略する"))
            evidence = {"policy_file": policy, "input_id": input_id, "policy_text": text}
        else:
            input_id = document.get("input_id")
            reference = data["inputs"].get(input_id) if isinstance(input_id, str) else None
            if not isinstance(input_id, str) or not isinstance(reference, dict) or reference.get("human") is not True:
                raise ValueError(Check.AUTHORITY.explain("原入力のinput_idを渡す。生成入力は人間の判断の根拠にできない"))
            if "quote" in document and reference.get("text") != document["quote"]:
                raise ValueError(Check.AUTHORITY.explain("quoteは指定した原入力の全文と一致させるか省略する"))
            evidence["input_id"] = input_id
        if action == "publish-scope":
            raw_scope = document.get("scope")
            raw_origin = document.get("origin")
            if raw_scope not in {
                "既存の判断基準どおり",
                "push・CIまで",
                "commitまで",
                "commitしない",
            } or raw_origin not in {"instruction", "answer", "standing-authorization"}:
                raise ValueError(Check.AUTHORITY.explain("公開範囲のscopeと原入力のoriginを指定する"))
            scope: PublishScopeValue = raw_scope  # type: ignore[assignment] -- 上の集合検査で限定済み
            origin: PublishScopeOrigin = raw_origin  # type: ignore[assignment] -- 上の集合検査で限定済み
            selected = document.get("work_id", "")
            if selected:
                work = data["works"].get(selected)
                if not isinstance(work, dict):
                    raise ValueError(Check.MISTAKE.explain("実在するwork_idを指定する"))
            else:
                selected, work = _new_work(data, document.get("input_id", data.get("last_input", "")))
            publish_record: PublishScopeRecord = {
                "scope": scope,
                "origin": origin,
                "reason": document["reason"],
            }
            if "input_id" in evidence:
                publish_record["input_id"] = evidence["input_id"]
            if "policy_file" in evidence:
                publish_record["policy_file"] = evidence["policy_file"]
            if "policy_text" in evidence:
                publish_record["policy_text"] = evidence["policy_text"]
            work["publish_scope"] = publish_record
            work["input_at_last_call"] = data.get("last_human_input", data.get("last_input"))
        elif action == "start":
            if entry is not None and document["input_id"] != data.get("last_human_input"):
                raise ValueError(Check.MISTAKE.explain("独立した依頼の選択には直近の人間入力を指定する"))
            selected, work = _new_work(data, document["input_id"])
            if entry is not None:
                if "entry" in work:
                    raise ValueError(Check.MISTAKE.explain("名指しされた作業の入力は目的による選択へ置き換えない"))
                work["entry"] = entry
                work["entry_source"] = "purpose"
        else:
            selected = document.get("work_id", "")
            work = data["works"].get(selected)
            if not isinstance(work, dict):
                raise ValueError(Check.MISTAKE.explain("実在するwork_idを指定する"))
        if action != "publish-scope":
            decision: DecisionRecord = {"action": action, "reason": document["reason"]}
            if "input_id" in evidence:
                decision["input_id"] = evidence["input_id"]
            if "target_session_id" in evidence:
                decision["target_session_id"] = evidence["target_session_id"]
            if "uwi_file" in evidence:
                decision["uwi_file"] = evidence["uwi_file"]
            if "call_id" in evidence:
                decision["call_id"] = evidence["call_id"]
            work["decisions"].append(decision)
        if action == "resume":
            data["current_work"] = selected
        _compact(data)
        return state

    if not session_state.update_state(session_id, update):
        raise ValueError("判断の証拠を読み書きできない。対象の実体と状態の保存先を確かめる")
    return selected
