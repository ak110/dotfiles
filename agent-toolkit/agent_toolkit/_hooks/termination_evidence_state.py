"""終了工程の作業状態と入力の保持。"""

from __future__ import annotations

import json
import pathlib
from typing import Literal, NamedTuple, NotRequired, TypedDict
lazy from typing import Any

lazy from agent_toolkit._atk.wi import uwi_scan
lazy from agent_toolkit._common import automated_prompt, review_batch_observation, runtime_inserted, session_state
lazy from agent_toolkit._common.transcript import queued_prompt_text
lazy from agent_toolkit._hooks import agent_id, agents_server_observations, plugin_resources
lazy from agent_toolkit._hooks.stop_session import append_stop_log

STATE_KEY = "termination_evidence"

DecisionAction = Literal["start", "cancel", "replace", "resume", "wait", "blocked", "publish-scope"]
PublishScopeValue = Literal["既存の判断基準どおり", "push・CIまで", "commitまで", "commitしない"]
PublishScopeOrigin = Literal["instruction", "answer", "standing-authorization"]
EntrySource = Literal["explicit", "purpose"]
CallKind = Literal["async", "deliverable", "failure", "tell"]


class InputRecord(TypedDict):
    text: str
    human: bool
    offset: int
    transcript_path: NotRequired[str]


class NamedWorkOrigin(TypedDict):
    transcript_path: str
    offset: int


class PublishScopeRecord(TypedDict):
    scope: PublishScopeValue
    origin: PublishScopeOrigin
    reason: str
    input_id: NotRequired[str]
    policy_file: NotRequired[str]
    policy_text: NotRequired[str]


class DecisionRecord(TypedDict):
    action: DecisionAction
    reason: str
    input_id: NotRequired[str]
    target_session_id: NotRequired[str]
    uwi_file: NotRequired[str]
    call_id: NotRequired[str]


class WorkResultRecord(TypedDict):
    input: str | None
    call: str
    operation: str
    filename: NotRequired[str]


class WorkRecord(TypedDict):
    reference: str
    calls: list[str]
    decisions: list[DecisionRecord]
    deliverables: list[str]
    async_targets: dict[str, str]
    offset: int
    input_at_last_call: str | None
    entry: NotRequired[str]
    entry_source: NotRequired[EntrySource]
    transcript_path: NotRequired[str]
    publish_scope: NotRequired[PublishScopeRecord]
    failure_call: NotRequired[str]
    recovery_input: NotRequired[str | None]
    result: NotRequired[WorkResultRecord]
    repositories: NotRequired[list[str | None]]
    edits: NotRequired[dict[str | None, list[str]]]


class InvocationRecord(TypedDict):
    kind: CallKind
    started_response_only: NotRequired[bool]
    labels: NotRequired[list[str]]
    repository: NotRequired[str | None]
    paths: NotRequired[list[str]]
    response: NotRequired[Any]
    work_id: NotRequired[str]
    sequence: NotRequired[int]
    observed: NotRequired[bool]


class TerminationEvidenceData(TypedDict):
    version: Literal[1]
    session_id: str
    sequence: int
    works: dict[str, WorkRecord]
    calls: dict[str, list[InvocationRecord]]
    inputs: dict[str, InputRecord]
    last_input: NotRequired[str]
    last_human_input: NotRequired[str]
    current_work: NotRequired[str]
    transcript_path: NotRequired[str]
    queued_offset: NotRequired[int]
    named_work: NotRequired[str]
    named_work_input: NotRequired[str]
    named_work_origin: NotRequired[NamedWorkOrigin]
    intake_edit_notice_input: NotRequired[str]


TARGET_ENTRY_WORKS = ("add-awi-by-user", "implement", "process-user-comments", "process-wi")


"""入口`atk-mode`の作業のうち、開始した時点で成果作業となる名前。適用条件は完了報告の手順書「適用の判定」に従う。

同名スキルか入口の起動の引数の先頭語、またはスキル本文`skills/<名前>/SKILL.md`の読取（スキルを読取で始めるホスト）で開始を観測する。
開始の記録は終了時の報告の要求に使い、認可には使わない。
"""


def completion_playbook_path() -> pathlib.Path:
    return plugin_resources.skill_document_path(review_batch_observation.REPORT_PLAYBOOK)


def termination_evidence_reference() -> str:
    return f"`{plugin_resources.skill_document_path('report-to-user/SKILL.md')}`"


class _FailureEvidenceError(ValueError):
    """実際の失敗呼び出しを欠く技術的不成立を表す。"""


class _InactiveWaitError(ValueError):
    """所有する委譲先への有効な待機が終わっていることを表す。"""


def host_stop_fix() -> str:
    return f"技術的不成立の判定と確認手段は{termination_evidence_reference()}「終了方法の分岐」に従ってください。"


_GIT_PUSH_VALUE_OPTIONS = frozenset(
    {
        "--repo",
        "--receive-pack",
        "--exec",
        "-o",
        "--push-option",
    }
)


"""`git push`の値を伴うオプション。値のトークンを実行抑止の判定から除く。"""


def _parse(payload_text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str) or not payload["session_id"]:
        return None
    return payload if agent_id.is_main_agent_context(payload) else None


def _data(state: dict[str, Any], session_id: str) -> TerminationEvidenceData:
    current = state.get(STATE_KEY)
    if (
        not isinstance(current, dict)
        or current.get("session_id") != session_id
        or current.get("version") != 1
        or not all(isinstance(current.get(key), dict) for key in ("works", "calls", "inputs"))
        or not isinstance(current.get("sequence"), int)
    ):
        if current is not None:
            append_stop_log(session_id, "termination_evidence_unavailable", {"reason": "状態のバージョンまたは形式が異なる"})
        fresh: TerminationEvidenceData = {
            "version": 1,
            "session_id": session_id,
            "sequence": 0,
            "works": {},
            "calls": {},
            "inputs": {},
        }
        state[STATE_KEY] = fresh
        return fresh
    return current  # type: ignore[return-value] -- 境界の実行時検査を通過した保存形式


def _compact(data: TerminationEvidenceData) -> None:
    referenced: set[str] = {data.get("last_input", ""), data.get("last_human_input", ""), data.get("named_work_input", "")}
    for work in data["works"].values():
        publish_scope = work.get("publish_scope")
        if publish_scope:
            work.pop("edits", None)
            referenced.add(publish_scope.get("input_id", ""))
        decisions = work.get("decisions", [])
        if decisions:
            work["decisions"] = decisions[-1:]
            referenced.add(decisions[-1].get("input_id", ""))
        referenced.add(work["reference"])
        retained = set(work.get("async_targets", {}).values())
        if decisions:
            retained.add(decisions[-1].get("call_id", ""))
        retained.add(work.get("failure_call", ""))
        for call_id in list(work["calls"]):
            records = data["calls"].get(call_id, [])

            unresolved = any(record.get("kind") == "deliverable" and record.get("repository") is None for record in records)
            if unresolved:
                continue
            if call_id not in retained and all(record.get("observed") for record in records):
                data["calls"].pop(call_id, None)
                work["calls"].remove(call_id)
    data["inputs"] = {key: value for key, value in data["inputs"].items() if key in referenced}


def _new_work(data: TerminationEvidenceData, reference: str) -> tuple[str, WorkRecord]:
    data["sequence"] += 1
    work_id = f"work-{data['sequence']}"
    input_record = data["inputs"].get(reference)
    work: WorkRecord = {
        "reference": reference,
        "calls": [],
        "decisions": [],
        "deliverables": [],
        "async_targets": {},
        "offset": input_record["offset"] if input_record is not None else 0,
        "input_at_last_call": data.get("last_human_input", data.get("last_input")),
    }
    if data.get("named_work_input") == reference and "named_work" in data:
        work["entry"] = data["named_work"]
        work["entry_source"] = "explicit"
    if input_record is not None and (path := input_record.get("transcript_path")):
        work["transcript_path"] = path
    data["works"][work_id] = work
    data["current_work"] = work_id
    return work_id, work


def _current_work(data: TerminationEvidenceData) -> tuple[str, WorkRecord] | None:
    work_id = data.get("current_work")
    if not isinstance(work_id, str):
        return None
    work = data["works"].get(work_id)
    return (work_id, work) if isinstance(work, dict) else None


def _last_decision(work: WorkRecord) -> DecisionAction | Literal[""]:
    decisions = work.get("decisions", [])
    return decisions[-1]["action"] if decisions else ""


def _position(payload: dict[str, Any]) -> int:
    path = payload.get("transcript_path")
    try:
        return pathlib.Path(path).stat().st_size if isinstance(path, str) else 0
    except OSError:
        return 0


def _store_input(data: TerminationEvidenceData, reference: str, text: str, *, human: bool, offset: int) -> None:
    """入力を1件の事象として保存し、直近の入力と人間入力の参照を進める。

    Claude Codeの`prompt_id`は人間の入力と同じターンに届くtask-notificationなどにも付くため、事象の一意キーにならない。
    同じキーに本文か由来の異なる入力が既にある場合は別のキーで保存し、人間入力の本文と由来を書き換えない。
    同じ入力を重ねて観測した場合は同じキーを使う。
    """
    existing = data["inputs"].get(reference)
    if isinstance(existing, dict) and (existing.get("text") != text or existing.get("human") is not human):
        data["sequence"] += 1
        reference = f"{reference}#{data['sequence']}"
    entry: InputRecord = {"text": text, "human": human, "offset": offset}
    if human and (transcript_path := data.get("transcript_path")):
        entry["transcript_path"] = transcript_path
    data["inputs"][reference] = entry
    data["last_input"] = reference
    if human:
        data["last_human_input"] = reference


class QueuedCommand(NamedTuple):
    """`offset`は行の終わりの位置（バイト）、`source_uuid`はユーザーが送った発話の識別子（なければ空）。

    pyfltr: allow-comment
    """

    offset: int
    reference: str
    source_uuid: str
    prompt: str
    human: bool


def read_queued_commands(path: str, start: int) -> tuple[list[QueuedCommand], int]:
    """Claude Codeのセッション記録から、位置`start`より後に`queued_command`として届いた入力と、読み終えた位置を返す。

    ターンの途中で人間が送った指示はUserPromptSubmitを経ずに`attachment.type=queued_command`として記録される。
    人間の入力は記録の`origin.kind=human`で判定し、通知や他エージェントの配送は非人間入力とする。
    サイドチェーンと書きかけの行は読まない。記録を読めなければ`OSError`を送出する。  pyfltr: allow-comment
    """
    queued: list[tuple[int, bytes]] = []
    position = start
    with pathlib.Path(path).open("rb") as stream:
        stream.seek(start)
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            position += len(raw)
            if b'"queued_command"' in raw:
                queued.append((position, raw))
    commands: list[QueuedCommand] = []
    for offset, raw in queued:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        attachment = entry.get("attachment") if isinstance(entry, dict) and entry.get("type") == "attachment" else None
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command" or entry.get("isSidechain"):
            continue
        prompt = queued_prompt_text(attachment.get("prompt"))
        if not prompt:
            continue
        origin = attachment.get("origin")
        human = (
            isinstance(origin, dict)
            and origin.get("kind") == "human"
            and not runtime_inserted.is_runtime_inserted_text(prompt)
            and not automated_prompt.contains(prompt)
        )
        uuid = entry.get("uuid")
        reference = f"queued-{uuid}" if isinstance(uuid, str) and uuid else f"queued-{offset}"
        source_uuid = attachment.get("source_uuid")
        source_uuid = source_uuid if isinstance(source_uuid, str) else ""
        commands.append(QueuedCommand(offset, reference, source_uuid, prompt, human))
    return commands, position


def _sync_queued_inputs(data: TerminationEvidenceData, transcript_path: object) -> None:
    """`queued_command`として届いた入力を、前回の読取位置から取り込む。  pyfltr: allow-comment"""
    if isinstance(transcript_path, str) and transcript_path and transcript_path != data.get("transcript_path"):
        data["transcript_path"] = transcript_path
        data["queued_offset"] = 0
    path = data.get("transcript_path")
    if not isinstance(path, str) or not path:
        return
    start = data.get("queued_offset", 0)
    start = start if isinstance(start, int) and not isinstance(start, bool) and start >= 0 else 0
    try:
        commands, position = read_queued_commands(path, start)
    except OSError:
        return
    for command in commands:
        _store_input(data, command.reference, command.prompt, human=command.human, offset=command.offset)
    data["queued_offset"] = position


NAMED_WORK_KEY = "named_work"
"""ユーザーが明示の起動で最後に名指しした入口の作業を保持する鍵。

エージェントによる対象スキルの起動（`implement`の手順が`add-awi-by-user`を使うなど）では上書きしない。  pyfltr: allow-comment
"""


def named_work(state: dict[str, Any], session_id: str) -> str | None:
    """ユーザーが明示の起動（`/atk-mode <作業>`か`/<作業>`）で最後に名指しした作業を返す。

    別の作業を明示の起動で名指しするたびに上書きされるため、起動なしの発話や回答が続いても同じ作業の続きとして扱う。
    記録がない会話、別の会話の記録や従来形式の記録では`None`を返す。  pyfltr: allow-comment
    """
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("version") != 1:
        return None
    work = data.get(NAMED_WORK_KEY)
    return work if isinstance(work, str) else None


NAMED_WORK_ORIGIN_KEY = "named_work_origin"
"""`named_work`を記録した入力の時点の記録のパスと長さ（バイト）を保持する鍵。  pyfltr: allow-comment"""


def named_work_origin(state: dict[str, Any], session_id: str) -> tuple[str, int] | None:
    """`named_work`を記録した時点の記録のパスと長さを返す。

    名指しの値は起動なしで別の作業へ移っても残るため、その後に同じ作業が終わったかを記録から確かめる起点に使う。
    記録がない会話、別の会話の記録や従来形式の記録では`None`を返す。  pyfltr: allow-comment
    """
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("version") != 1:
        return None
    origin = data.get(NAMED_WORK_ORIGIN_KEY)
    if not isinstance(origin, dict):
        return None
    path, offset = origin.get("transcript_path"), origin.get("offset")
    if not isinstance(path, str) or not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return None
    return path, offset


NAMED_WORK_INPUT_KEY = "named_work_input"


def named_work_input(state: dict[str, Any], session_id: str) -> str | None:
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("version") != 1:
        return None
    inputs = data.get("inputs")
    record = inputs.get(data.get(NAMED_WORK_INPUT_KEY)) if isinstance(inputs, dict) else None
    text = record.get("text") if isinstance(record, dict) else None
    return text if isinstance(text, str) else None


def _active_entry(state: dict[str, Any], session_id: str) -> WorkRecord | Literal["cleared"] | None:
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("version") != 1:
        return None
    if not isinstance(data.get("works"), dict):
        return None
    current = _current_work(data)  # type: ignore[arg-type] -- 境界の実行時検査を通過した保存形式
    if current is None:
        return None
    work = current[1]
    if _last_decision(work) in {"cancel", "replace"}:
        return "cleared"
    if "entry" not in work:
        return None
    return work


def active_work(state: dict[str, Any], session_id: str) -> str | None:
    work = _active_entry(state, session_id)
    if work is None:
        return named_work(state, session_id)
    if work == "cleared":
        return None
    return work.get("entry")


def active_work_origin(state: dict[str, Any], session_id: str) -> tuple[str, int] | None:
    work = _active_entry(state, session_id)
    if work is None:
        return named_work_origin(state, session_id)
    if work == "cleared":
        return None
    path = work.get("transcript_path")
    offset = work.get("offset")
    return (path, offset) if isinstance(path, str) and isinstance(offset, int) and offset >= 0 else None


def _session_works(state: dict[str, Any], session_id: str) -> dict[str, WorkRecord]:
    data = state.get(STATE_KEY)
    if not isinstance(data, dict) or data.get("session_id") != session_id or data.get("version") != 1:
        return {}
    works = data.get("works")
    return works if isinstance(works, dict) else {}


def _async_target_alive(state: dict[str, Any], work: WorkRecord, target: object) -> bool:
    child = agents_server_observations.session_record(state, target)
    return (
        isinstance(target, str)
        and target in work.get("async_targets", {})
        and isinstance(child, dict)
        and child.get("owner_agent_id") == "main"
        and (
            child.get("pending_observation") is True
            or target in agents_server_observations.actively_waited_session_ids([target])
        )
    )


def session_works(payload: dict[str, Any]) -> list[tuple[str, WorkRecord]]:
    works = _session_works(session_state.read_state(payload["session_id"]), payload["session_id"])
    return [(work_id, work) for work_id, work in works.items() if isinstance(work, dict)]


def waits_on_delegated_session(payload: dict[str, Any], work: WorkRecord) -> bool:
    state = session_state.read_state(payload["session_id"])
    return any(_async_target_alive(state, work, target) for target in work.get("async_targets", {}))


def pending_work(payload: dict[str, Any]) -> list[tuple[str, WorkRecord]]:
    """現在の会話の観測済み作業のうち、中止・置換・技術的不成立・正当な待機に当たらないものを返す。"""
    state = session_state.read_state(payload["session_id"])
    pending: list[tuple[str, WorkRecord]] = []
    for work_id, work in _session_works(state, payload["session_id"]).items():
        if not isinstance(work, dict) or _last_decision(work) in {"cancel", "replace", "blocked"}:
            continue
        if _last_decision(work) == "wait":
            decision = work["decisions"][-1]
            if _async_target_alive(state, work, decision.get("target_session_id")):
                continue
            path = decision.get("uwi_file")
            if isinstance(path, str):
                try:
                    if not uwi_scan.is_uwi_answered(pathlib.Path(path).read_text(encoding="utf-8")):
                        continue
                except (OSError, UnicodeError) as error:
                    append_stop_log(
                        payload["session_id"], "termination_wait_unknown", {"work_id": work_id, "reason": str(error)}
                    )
                    continue
        pending.append((work_id, work))
    return pending


def decision_hint(payload: dict[str, Any]) -> str:
    data = session_state.read_state(payload["session_id"]).get(STATE_KEY)
    last = data.get("last_human_input", data.get("last_input")) if isinstance(data, dict) else None
    entry = data.get("inputs", {}).get(last) if isinstance(data, dict) else None
    lines = [f"判断記録の`session_id`: {payload['session_id']}"]
    if isinstance(entry, dict) and entry.get("human") is True:
        lines.append(f"直近のユーザー入力の`input_id`: {last}")
    return "\n".join(lines)
