"""wi-stage-costsが使う、agents_serverの登録記録と各担当のセッション記録の読取。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import collections
import concurrent.futures
import contextlib
import dataclasses
import datetime
import itertools
import json
import os
import pathlib
import re
import stat
from collections.abc import Iterator
from typing import Any, NamedTuple

from agent_toolkit._agents_server import peer_sessions
from agent_toolkit._atk.lane_records import FINALIZED_TREATMENTS
from agent_toolkit._common import background_priority, display_time, renamed_fields, session_cost, session_record_paths
from agent_toolkit._common.bash_invocations import extract_bash_effects
from agent_toolkit._common.record_operations import codex_call
from agent_toolkit._common.session_record_data import _load_records, _Record, _record_timestamp
from session_evidence_execution import read_operands
from session_evidence_stats import _codex_normalized_tokens, _codex_token_usages, _compaction_event, _latest_claude_usages
from wi_stage_costs_history import historical_records
from wi_stage_costs_use import (
    _EXEC_CELL_COMMAND,
    _text_of,
    _tool_output,
    response_uses_and_reads,
)

_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_LANE_ROLE = "exec"
_REVIEW_ROLES = ("exec-review", "ui-ux-review")
_STAGES = {
    "plan-review": "計画",
    "reader-fit-review": "セルフレビュー",
    "similar-review": "セルフレビュー",
    "recurrence-review": "セルフレビュー",
    "bulk-replace-review": "セルフレビュー",
    "exec-review": "実行レビュー",
    "order-review": "実行レビュー",
    "ui-ux-review": "UI/UXレビュー",
    "lane-integration": "取り込み",
    "publication": "公開とCIの修正",
    "add-wi": "WIの登録",
    "wi-draft-review": "WIの登録",
}
"""直下の担当の役割から工程を決める。孫以下の担当は直下の担当の工程とラウンドへ含める。

レーン担当の本体は、最初のレビューの起動までを計画・実装・セルフレビュー、最後のレビューの終了までを`_LANE_REVIEW_SPAN`、
その後を取り込みと推定する。
過去の会話に`plan_ready`・`integration_ready`の報告があれば、その時刻で計画の終わりとレビュー対応の終わりを分ける。
レビューも無いレーンは`レーン担当（区切り不明）`とする。
pyfltr: allow-comment(判断の理由)
"""
_KNOWN_ROLES = tuple(sorted({*_STAGES, _LANE_ROLE}, key=len, reverse=True))
_LANE_PREFIX = re.compile(r"^(?:[a-z0-9]+-)*lane-[0-9a-z-]*?-(?=[a-z])")
_INPUT_LINE = re.compile(r"^(?P<key>[^:\s][^:]{0,40}):[ \t]*(?P<value>.*)$")
_PREMISE_KEYS = (
    renamed_fields.VERIFICATION_RESULT_FILE,
    "受理済みの完成条件証拠",
    "CI記録",
    "rewrite_map",
    "計画",
    "WI記録",
)
_INHERITED_KEYS = (
    "対象HEAD",
    "レビュー基準",
    "レビュー種別",
    *_PREMISE_KEYS,
    renamed_fields.FORMER_NAMES[renamed_fields.VERIFICATION_RESULT_FILE],
)
_REVIEW_INPUT_KEYS = frozenset({*_INHERITED_KEYS, "round", "レーン識別子", "対象HEAD引継ぎ"})
_WI_NAME = re.compile(r"\b(\d{8}-\d{6}-\d{3}\.md)\b", re.ASCII)
_TABLE_SUFFIX = ".exec-review.tsv"
_NAME_BOUNDARY = frozenset(" \t\r\n/\\\"'`<>|:*?")


class Settled(NamedTuple):
    """処置を終えたWIに、`atk lane submit`が残した記録。 pyfltr: allow-comment(判断の理由)"""

    branch: str | None
    at: datetime.datetime
    lanes: frozenset[str]
    """渡したブランチの名前と処理結果のメモにある、レーンの識別子。 pyfltr: allow-comment(判断の理由)"""


type Adoptions = dict[str, Settled]
_HANDOFF_LANE = re.compile(r"handoff/(lane-\d{8}-\d{6}-\d{3})-[0-9a-f]+", re.ASCII)
_NOTED_LANE = re.compile(r"^  レーン: (lane-\d{8}-\d{6}-\d{3})$", re.ASCII | re.MULTILINE)


def lanes_of(branch: str | None, text: str) -> frozenset[str]:
    """番号だけの識別子（`lane-01`など）は、別の場所や後の割当と重なるため使わない。 pyfltr: allow-comment(判断の理由)"""
    handed = _HANDOFF_LANE.fullmatch(branch or "")
    return frozenset(([handed[1]] if handed else []) + _NOTED_LANE.findall(text)[-1:])


type _Layout = dict[pathlib.Path, tuple[int, ...]]


def _record_tree(path: pathlib.Path, depth: int, entries: _Layout) -> None:
    stamp = path.stat()
    if not stat.S_ISDIR(stamp.st_mode) or not stamp.st_ino:
        raise ValueError("記録の配置を照合できない")
    entries[path] = (stamp.st_dev, stamp.st_ino)
    with os.scandir(path) as children:
        for child in children:
            if depth:
                if child.is_dir():
                    _record_tree(path / child.name, depth - 1, entries)
            elif child.name.lower().endswith(session_record_paths.RECORD_SUFFIX):
                entry = path / child.name
                current = entry.stat()
                if not current.st_ino:
                    raise ValueError("記録の実体を照合できない")
                entries[entry] = (current.st_dev, current.st_ino, current.st_mode)


class _RecordSources:
    """同じ集計の中だけ記録の所在を共有する。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, codex: pathlib.Path, claude: pathlib.Path, state: pathlib.Path, *, indexed: bool) -> None:
        self.codex = codex
        self.claude = claude
        self.state = state
        self._index = (
            session_record_paths.RecordLocator(codex_home=codex, claude_home=claude, state_root=state) if indexed else None
        )
        self.detailed = False
        self.reviews: set[str] = set()
        self.table_since: datetime.datetime | None = None
        self.index_prefix = ""
        """前日の集計は、直近の集計のために残した読み取り結果を期間の外として捨てるため、索引を分ける。
        pyfltr: allow-comment(判断の理由)
        """
        self._requested: set[str] = set()
        self.lanes: set[str] = set()
        self.orchestrators: set[str] = set()
        self._codex_ids: set[str] | None = None

    def record_layout(self) -> _Layout | None:
        """記録の名前と実体を照合する。本文の追記は通常どおり各記録を開いて読む。 pyfltr: allow-comment(判断の理由)"""
        entries: _Layout = {}
        sessions, archive = session_record_paths.codex_record_roots(self.codex)
        for path, depth in ((self.claude / "projects", 1), (sessions, 3), (archive, 0)):
            try:
                path.stat()
            except FileNotFoundError:
                entries[path] = ()
                continue
            except OSError:
                return None
            try:
                _record_tree(path, depth, entries)
            except OSError, ValueError:
                return None
        if self._index is not None and self._codex_ids is None:
            try:
                self._codex_ids = self._index.index_codex()
            except OSError:
                return None
        return entries

    def same_records(self, before: _Layout, after: _Layout) -> bool:
        """集計中に別の会話が始まっても、照会した記録の候補が同じなら再集計しない。 pyfltr: allow-comment(判断の理由)"""
        return all(
            path.stem not in self._requested and session_record_paths.codex_session_id(path) not in self._requested
            for path, _ in before.items() ^ after.items()
            if path.suffix == session_record_paths.RECORD_SUFFIX
        )

    def _could_have_codex(self, session_id: str) -> bool:
        if self._codex_ids is None:
            self._codex_ids = {
                session_record_paths.codex_session_id(path) for path in session_record_paths.codex_rollouts(self.codex)
            }
        return session_id in self._codex_ids

    def find(self, session_id: str) -> session_record_paths.SessionRecord | None:
        self._requested.add(session_id)
        if self._index is not None and not session_id.startswith("agent-"):
            try:
                found = self._index.find(session_id)
                if found is None:
                    return None
                if _can_use_indexed_record(found, session_id) and (
                    found.engine in {"claude", "codex"} or not self._could_have_codex(session_id)
                ):
                    return found
            except OSError:
                self._index = None
        return session_record_paths.find_session_record(
            session_id, codex_home=self.codex, claude_home=self.claude, state_root=self.state
        )


def _can_use_indexed_record(found: session_record_paths.SessionRecord, session_id: str) -> bool:
    if found.engine == "codex":
        if len(found.paths) != 1:
            return False
        name = found.paths[0].name.removeprefix(session_record_paths.CODEX_ROLLOUT_PREFIX)
        if not name.endswith(f"-{session_id}{session_record_paths.RECORD_SUFFIX}"):
            return False
    return all(path.is_file() for path in found.paths)


@dataclasses.dataclass
class _Session:
    session_id: str
    engine: str | None
    role: str | None
    label: str
    created_at: datetime.datetime | None
    launcher: str | None
    prompts: list[str]
    successor: str | None
    registration: str | None = None
    launch_kind: str | None = None


@dataclasses.dataclass
class _Turn:
    started_at: datetime.datetime | None
    tokens: dict[str, int] = dataclasses.field(default_factory=lambda: dict.fromkeys(_TOKEN_KEYS, 0))
    first_at: datetime.datetime | None = None
    last_at: datetime.datetime | None = None
    texts: list[str] = dataclasses.field(default_factory=list)
    wake: str | None = None
    """ターンを始めたスーパーバイザーの伝言の種類（`wake_kind`）。同じターンへの追送では変えない。
    pyfltr: allow-comment(判断の理由)
    """


@dataclasses.dataclass
class _Usage:
    """1担当のセッション記録のうち集計に使う値。記録の本体は読んだ後に捨てる。 pyfltr: allow-comment(判断の理由)"""

    runtime: str | None
    turns: list[_Turn]
    points: list[tuple[datetime.datetime | None, dict[str, int]]]
    integrations: list[dict[str, Any]]
    markers: list[tuple[datetime.datetime, str]]
    mentions: set[str]
    rereads: list[tuple[datetime.datetime | None, int]]
    tables: set[str] = dataclasses.field(default_factory=set)
    responses: list[tuple[session_cost.ResponsePrice, bool, dict[str, float], dict[str, tuple[int, int, int]]]] = (
        dataclasses.field(default_factory=list)
    )
    """応答の費用、内部のサブエージェントの応答か、使い道別の額、その応答へ入った読取文字数統計。 pyfltr: allow-comment(判断の理由)"""
    compactions: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    handoffs: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    """ブランチで渡した変更。統合先に入ったかは、WIの採用の記録で決まる。 pyfltr: allow-comment(判断の理由)"""
    historical: bool = False
    unread: bool = False
    """読めない記録があった。次の実行では読めることがあるため、索引に残さない。 pyfltr: allow-comment(判断の理由)"""
    zero_cost_responses: bool = False

    def settle_handoffs(self, adoptions: Adoptions) -> None:
        """統合先に入った変更を取り込みへ移す。
        マージキューから戻された変更は、渡し直した別のブランチで採用されるため数えない。 pyfltr: allow-comment(判断の理由)
        """
        waiting = []
        for event in self.handoffs:
            adopted = {name: adoptions[name] for name in event["handed"] if name in adoptions}
            moments = [settled.at for settled in adopted.values() if settled.branch == event["branch"]]
            if event["branch"] is not None and not moments:
                waiting.append(event)
                continue
            names = {name for name, settled in adopted.items() if settled.branch == event["branch"]}
            self.integrations.append(
                {
                    "at": max(moments, default=event["at"]),
                    "lane": event["lane"],
                    "source": event["source"],
                    "handed": sorted(names),
                    "wis": sorted({*names, *(name for name in event["wis"] if name not in event["handed"])}),
                }
            )
        self.handoffs = waiting
        self.integrations.sort(key=_integration_key)

    def tokens(self, since: datetime.datetime | None = None, until: datetime.datetime | None = None) -> dict[str, int]:
        total = dict.fromkeys(_TOKEN_KEYS, 0)
        for at, tokens in self.points:
            if (
                since is None
                and until is None
                or at is not None
                and (since is None or at >= since)
                and (until is None or at <= until)
            ):
                _add(total, tokens)
        return total


def _integration_key(event: dict[str, Any]) -> tuple[Any, ...]:
    return (event["at"] is None, event["at"] or 0, event["lane"])


def _add(target: dict[str, int], source: dict[str, int]) -> None:
    for key in _TOKEN_KEYS:
        target[key] = target.get(key, 0) + int(source.get(key, 0))


def _total(tokens: dict[str, int]) -> int:
    return sum(int(tokens.get(key, 0)) for key in _TOKEN_KEYS)


def _non_cache(tokens: dict[str, int]) -> int:
    return _total(tokens) - int(tokens.get("cache_read_input_tokens", 0))


def _iso(value: datetime.datetime | None) -> str | None:
    return None if value is None else value.astimezone().isoformat()


def role_of(role: object, label: str) -> str | None:
    if isinstance(role, str) and role:
        return role.removesuffix(".subagent.md")
    rest = _LANE_PREFIX.sub("", label)
    return next((known for known in _KNOWN_ROLES if rest == known or rest.startswith(f"{known}-")), None)


def _turn_inputs(prompts: list[str]) -> list[dict[str, str]]:
    turns: list[dict[str, str]] = []
    previous: dict[str, str] = {}
    for prompt in prompts:
        values: dict[str, str] = {}
        for line in prompt.split("## 手順・参照資料", 1)[0].splitlines():
            match = _INPUT_LINE.match(line.strip().removeprefix("- "))
            if match is not None and match["key"].strip() not in values:
                values[match["key"].strip()] = match["value"].strip()
        replaced = {renamed_fields.other_name(key) for key in values}
        merged = {key: previous[key] for key in _INHERITED_KEYS if key in previous and key not in replaced}
        merged.update(values)
        if turns and "対象HEAD" not in values:
            merged["対象HEAD引継ぎ"] = "1"
        turns.append(merged)
        previous = merged
    return turns


def load_registry(state_dir: pathlib.Path) -> dict[str, _Session]:
    sessions: dict[str, _Session] = {}
    records: list[Any] = []
    for path in sorted((state_dir / "agents-server" / "sessions").glob("*.json")):
        with contextlib.suppress(OSError, ValueError):
            records.append(json.loads(path.read_text(encoding="utf-8")))
    for raw in (*records, *peer_sessions.launch_records(state_dir).values()):
        if not isinstance(raw, dict) or not isinstance(raw.get("session_id"), str):
            continue
        info: Any = raw.get("handoff_info") if isinstance(raw.get("handoff_info"), dict) else raw
        label = info.get("label") if isinstance(info.get("label"), str) else ""
        prompts = [info["prompt"]] if isinstance(info.get("prompt"), str) else []
        prompts += [text for text in info.get("followup_prompts") or [] if isinstance(text, str)]
        launcher = raw.get("launcher_session_id") or info.get("launcher_session_id")
        successor = raw.get("handoff_successor") or info.get("handoff_successor")
        sessions[raw["session_id"]] = _Session(
            session_id=raw["session_id"],
            engine=info.get("engine") if isinstance(info.get("engine"), str) else None,
            role=role_of(info.get("task_role"), label),
            label=label,
            created_at=display_time.parse_or_utc(info.get("created_at")),
            launcher=launcher if isinstance(launcher, str) else None,
            prompts=prompts,
            successor=successor if isinstance(successor, str) else None,
            registration=_turn_inputs(prompts[:1])[0].get("所有登録") if prompts else None,
            launch_kind=info.get("launch_kind") if isinstance(info.get("launch_kind"), str) else None,
        )
    return sessions


def lane_chain(sessions: dict[str, _Session], session_id: str) -> list[str]:
    predecessors = {item.successor: key for key, item in sessions.items() if item.successor}
    first = session_id
    visited = {first}
    while first in predecessors and predecessors[first] not in visited:
        first = predecessors[first]
        visited.add(first)
    chain: list[str] = []
    current: str | None = first
    while current is not None and current not in chain:
        chain.append(current)
        current = sessions[current].successor if current in sessions else None
    return chain


def _created_key(item: _Session) -> tuple[datetime.datetime, str]:
    return (item.created_at or datetime.datetime.min.replace(tzinfo=datetime.UTC), item.session_id)


def _children(sessions: dict[str, _Session]) -> dict[str, list[_Session]]:
    children: dict[str, list[_Session]] = collections.defaultdict(list)
    for item in sessions.values():
        if item.launcher is not None:
            children[item.launcher].append(item)
    for items in children.values():
        items.sort(key=_created_key)
    return children


def _json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    end = 0
    for match in re.finditer(r"\{", text):
        if match.start() < end:
            continue
        try:
            value, end = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and "phase" in value:
            found.append(value)
        elif isinstance(value, dict):
            found.extend(_json_objects(value["output"]) if isinstance(value.get("output"), str) else [])
    return found


def _settled(output: dict[str, Any], labels: tuple[str, ...] = ("採用", "不採用", "差し戻し")) -> list[str]:
    """`atk lane submit`の応答の`treatments`（`<WI>: <扱い>`）から、処置を終えたWIを得る。 pyfltr: allow-comment(判断の理由)"""
    lines = [line.partition(": ") for line in output.get("treatments", []) if isinstance(line, str)]
    return [name for name, _, label in lines if label.startswith(labels)]


def _lane_events(at: datetime.datetime | None, text: str) -> tuple[list[dict[str, Any]], list[tuple[datetime.datetime, str]]]:
    """ツール出力から、取り込みの完了とレーンの段階を読む。

    今の会話には`atk lane submit`の出力が残る。過去の会話には、なくした`atk lane integrate`（`finalized`）と
    `atk lane report`（`plan_ready`・`integration_ready`・`integrated`）の出力が残るため、両方を読む。
    pyfltr: allow-comment(判断の理由)
    """
    events: list[dict[str, Any]] = []
    markers: list[tuple[datetime.datetime, str]] = []
    if not any(word in text for word in ("finalized", "integrated", "submitted", "plan_ready", "integration_ready")):
        return events, markers
    for value in _json_objects(text):
        phase = value.get("phase")
        if phase == "finalized" and isinstance(value.get("record_path"), str):
            saved = value.get("input") or {}
            processed = (saved.get("manifest") or {}).get("processed_wis") or [
                row["name"] for row in saved.get("wis", []) if row.get("treatment") in FINALIZED_TREATMENTS
            ]
            events.append(
                {
                    "at": at,
                    "lane": pathlib.PurePath(value["record_path"]).stem,
                    "source": str(value.get("new_head") or value.get("old_head")),
                    "wis": processed if isinstance(processed, list) else [],
                }
            )
        elif isinstance(value.get("report"), str) and isinstance(phase, str):
            event = {"at": at, "lane": str(value.get("lane_id")), "source": value["report"], "wis": _settled(value)}
            if phase == "integrated":
                events.append(event)
            elif phase == "submitted":
                events.append({**event, "branch": value.get("branch"), "handed": _settled(value, ("採用",))})
            if at is not None:
                markers.append((at, phase))
    return events, markers


def _record_files(session_id: str, homes: _RecordSources) -> tuple[str | None, list[pathlib.Path], list[pathlib.Path]]:
    found = homes.find(session_id)
    if found is None:
        return None, [], []
    paths = list(found.paths)
    subagents = (
        [sub for path in paths for sub in sorted((path.parent / session_id / "subagents").glob("*.jsonl"))]
        if found.engine == "claude"
        else []
    )
    return found.engine, paths, subagents


def _user_text(record: _Record, runtime: str) -> str | None:
    entry = record.entry
    if runtime == "codex":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "user":
            return _text_of(payload.get("content"))
        return None
    if entry.get("type") != "user" or entry.get("isMeta"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    if blocks and not any(isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks):
        return _text_of(blocks)
    return None


def _is_read(command: str) -> bool:
    return any(read_operands(item) is not None for item in extract_bash_effects(command))


def _read_paths(read_input: str) -> set[str]:
    """読取の入力から、読んだ資料のパスを返す。

    Readの入力は`file_path`、コマンドは表示コマンドの引数のうちパスらしい語を使う。
    pyfltr: allow-comment(判断の理由)
    """
    if read_input.startswith("{"):
        try:
            value = json.loads(read_input)
        except ValueError:
            value = None
        if isinstance(value, dict):
            return {str(value["file_path"])} if value.get("file_path") else {read_input}
    paths: set[str] = set()
    for item in extract_bash_effects(read_input):
        paths.update(read_operands(item) or ())
    return paths or {read_input}


def _read_calls(record: _Record, runtime: str) -> list[tuple[object, str]]:
    """資料を読むツール呼び出し（ファイルの読取と、cat・sed -nなどの表示コマンド）を、呼び出しIDと入力の組で返す。

    Codexは`exec_command`の関数呼び出しと、`exec`のセル（JavaScriptの中の`tools.exec_command({cmd: ...})`）の両方を読む。
    pyfltr: allow-comment(判断の理由)
    """
    entry = record.entry
    calls: list[tuple[object, str]] = []
    if runtime == "codex":
        call = codex_call(entry.get("payload"))
        if call is None:
            return calls
        command: object = None
        if call.encoded:
            arguments = call.decoded_input
            command = arguments.get("cmd") or arguments.get("command") if isinstance(arguments, dict) else None
            command = " ".join(command) if isinstance(command, list) else command
        elif isinstance(call.input, str):
            command = "\n".join(match[1:-1] for match in _EXEC_CELL_COMMAND.findall(call.input))
        if isinstance(command, str) and command and _is_read(command):
            calls.append((call.call_id, command))
        return calls
    content = (entry.get("message") or {}).get("content")
    for block in content if entry.get("type") == "assistant" and isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use" or not isinstance(block.get("input"), dict):
            continue
        tool_input = block["input"]
        if block.get("name") == "Read":
            calls.append((block.get("id"), json.dumps(tool_input, ensure_ascii=False, sort_keys=True)))
        elif isinstance(tool_input.get("command"), str) and _is_read(tool_input["command"]):
            calls.append((block.get("id"), tool_input["command"]))
    return calls


_WAKE_HEADER = "[スーパーバイザーから "
_WAKE_KINDS = (
    ("ユーザーの指示・回答", re.compile(r"^- \[(?:awi|policies|uwi|kept-msg|msg|release)-", re.MULTILINE)),
    ("担当の通知", re.compile(r"^- \[notice-", re.MULTILINE)),
    ("担当の終了だけ", re.compile(r"^- \[(?:end|lost)-", re.MULTILINE)),
    ("監査役の伝言だけ", re.compile(r"^- \[audit-\d+\] (?!.*伝言は無い。$)", re.MULTILINE)),
    ("リリースの締切だけ", re.compile(r"^- リリースの便", re.MULTILINE)),
    ("定期の仕事だけ", re.compile(r"^- (?:\[periodic-[^\]]+\] )?定期: ", re.MULTILINE)),
    ("引き継ぎの受領だけ", re.compile(r"^- 交代: ", re.MULTILINE)),
)
"""オーケストレーターを起こした伝言の種類。複数の契機を運ぶ伝言は、先に並ぶ種類で数える。
pyfltr: allow-comment(判断の理由)
"""
_REPEATED_END = re.compile(r"^- \[end-\d+\] .*\n  本文は先に通知で届いた報告を指すだけで、新しい事項は無い。$", re.MULTILINE)
"""報告済みの内容だけの終了。他の契機の伝言へ添えられるので、ほかの項目があれば契機として扱わない。
pyfltr: allow-comment(判断の理由)
"""


def wake_kind(text: str) -> str | None:
    """スーパーバイザーの伝言なら、その種類。ほかの発言ではNone。 pyfltr: allow-comment(判断の理由)"""
    _, header, body = text.partition(_WAKE_HEADER)
    if not header:
        return None
    rest = _REPEATED_END.sub("", body)
    return next((name for text in (rest, body) for name, pattern in _WAKE_KINDS if pattern.search(text)), "その他")


def _responses(
    runtime: str, records: list[_Record], *, nested: bool, since: datetime.datetime | None = None
) -> list[tuple[session_cost.ResponsePrice, bool, dict[str, float], dict[str, tuple[int, int, int]]]]:
    prices = list(session_cost.response_prices(runtime, [record.entry for record in records]))
    if since is not None and all(price.moment and price.moment < since for price in prices):
        return [(price, nested, {}, {}) for price in prices]
    uses_list, reads_list = response_uses_and_reads(runtime, records, prices)
    return [(price, nested, uses, reads) for price, uses, reads in zip(prices, uses_list, reads_list, strict=True)]


def read_usage(session_id: str, homes: _RecordSources) -> _Usage:
    """セッション記録をターンごとに分け、集計に使う値だけを残す。

    Codexは`task_started`、Claude Codeは`promptId`の変わり目をターンの開始とし、ターンの`user`の発言を残して指示と対応付ける。
    Claude Codeの内部のサブエージェントの記録は、記録の時刻が属するターンへ含める。
    トークンを読めない実行系と、記録が見つからない担当はターンを持たず、未計測として扱う。
    同じ担当が一度読んだ資料（パス）を範囲や書き方を変えて再び読んだ件数と結果のバイト数を、読み直しの指標として残す。
    担当をまたぐ読み直し（交代の後任、レビュー担当とその子）は含まないため、読み直しの下限である。
    会話に現れた実行レビューのレビュー指摘管理表のファイル名（`*.exec-review.tsv`）も、表とレーンの結び付けに残す。
    pyfltr: allow-comment(判断の理由)
    """
    return _read_files(
        _record_files(session_id, homes),
        None if homes.detailed else homes.table_since,
        session_id in homes.lanes,
        session_id in homes.orchestrators,
    )


type RecordFiles = tuple[str | None, list[pathlib.Path], list[pathlib.Path]]
type ReadRequest = tuple[RecordFiles, datetime.datetime | None, bool, bool, bool, bool]


def read_many(requests: list[ReadRequest]) -> Iterator[_Usage]:
    """索引と集計順は親で保ち、大量の本文の読取だけを分ける。 pyfltr: allow-comment(判断の理由)"""
    workers = min(4, os.process_cpu_count() or 1)
    if workers < 2 or len(requests) < 32:
        yield from itertools.starmap(_read_files, requests)
        return
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers, initializer=background_priority.start_pool_worker) as pool:
        yield from pool.map(_read_files, *zip(*requests, strict=True), buffersize=workers * 2)


def _read_files(
    files: RecordFiles,
    since: datetime.datetime | None,
    is_lane: bool,
    orchestrator: bool,
    detailed: bool = False,
    review: bool = False,
) -> _Usage:
    runtime, paths, subagent_paths = files
    usage = _Usage(runtime, [], [], [], [], set(), [])
    if runtime is None:
        return usage
    read_inputs: set[str] = set()
    repeated_calls: set[object] = set()
    found: dict[tuple[str, str], dict[str, Any]] = {}

    def current(record: _Record) -> _Turn:
        if not usage.turns:
            usage.turns.append(_Turn(started_at=_record_timestamp(record)))
        return usage.turns[-1]

    def whole(path: pathlib.Path) -> list[_Record]:
        records = _load_records(str(path))
        usage.unread = usage.unread or records is None
        return records or []

    def load(path: pathlib.Path, *, lane: bool = False) -> list[_Record]:
        if since and runtime in {"codex", "claude", "agy"}:
            history = historical_records(path, runtime, since, lane=lane)
            if history is not None:
                usage.historical = True
                return history
        return whole(path)

    for path in paths:
        complete = (orchestrator or detailed) and (subagent_paths or len(paths) > 1)
        records = whole(path) if complete else load(path, lane=is_lane)
        usage.responses.extend(_responses(runtime, records, nested=False, since=since))
        if (
            runtime == "claude"
            and not usage.zero_cost_responses
            and session_cost.has_zero_cost_synthetic_responses(runtime, [record.entry for record in records])
        ):
            usage.zero_cost_responses = True
        if runtime not in {"codex", "claude"}:
            continue
        if not since or is_lane:
            for record in records:
                if ".md" in record.text:
                    for suffix in re.finditer(r"\.md\b", record.text, re.ASCII):
                        if suffix.start() >= 19 and (match := _WI_NAME.match(record.text, suffix.start() - 19)):
                            usage.mentions.add(match[1])
                for _, output in _tool_output(record.entry, runtime):
                    at = _record_timestamp(record)
                    events, markers = _lane_events(at, output)
                    usage.markers.extend(markers)
                    for event in events:
                        key = (event["lane"], event["source"])
                        previous = found.get(key)
                        if previous is None or (at is not None and (previous["at"] is None or at < previous["at"])):
                            found[key] = event
        if since and not (orchestrator or detailed):
            continue
        usages = (
            {record.line: _codex_normalized_tokens(tokens) for record, tokens in _codex_token_usages(records)}
            if runtime == "codex"
            else {record.line: tokens for record, tokens in _latest_claude_usages(records)}
        )
        prompt_id: object = None
        for record in records:
            at = _record_timestamp(record)
            text = _user_text(record, runtime)
            event = _compaction_event(record, path.name)
            if event is not None:
                payload = record.entry.get("payload")
                if runtime == "codex" and isinstance(payload, dict):
                    event["trigger"] = payload.get("trigger")
                usage.compactions.append(event)
            if runtime == "codex":
                payload = record.entry.get("payload")
                if isinstance(payload, dict) and payload.get("type") == "task_started":
                    usage.turns.append(_Turn(started_at=at))
            else:
                marker = record.entry.get("promptId")
                if text is not None and marker and marker != prompt_id:
                    prompt_id = marker
                    usage.turns.append(_Turn(started_at=at))
            if text is not None:
                turn = current(record)
                if since is None or review:
                    turn.texts.append(" ".join(text.split()))
                turn.wake = turn.wake or wake_kind(text)
            if record.line in usages:
                _count(current(record), usages[record.line], at)
                usage.points.append((at, usages[record.line]))
            if _TABLE_SUFFIX in record.text:
                usage.tables.update(table_names(record.text))
            for call_id, read_input in _read_calls(record, runtime):
                inputs = _read_paths(read_input)
                if inputs & read_inputs:
                    repeated_calls.add(call_id)
                read_inputs.update(inputs)
            if repeated_calls:
                for call_id, output in _tool_output(record.entry, runtime):
                    if call_id in repeated_calls:
                        usage.rereads.append((at, len(output.encode("utf-8", errors="replace"))))
    for path in subagent_paths:
        records = whole(path) if detailed else load(path)
        usage.responses.extend(_responses("claude", records, nested=True, since=since))
        if not usage.zero_cost_responses and session_cost.has_zero_cost_synthetic_responses(
            "claude", [record.entry for record in records]
        ):
            usage.zero_cost_responses = True
        if since and not detailed:
            continue
        for record, tokens in _latest_claude_usages(records):
            at = _record_timestamp(record)
            if not usage.turns:
                usage.turns.append(_Turn(started_at=at))
            index = max(
                (number for number, turn in enumerate(usage.turns) if turn.started_at and at and turn.started_at <= at),
                default=0,
            )
            _count(usage.turns[index], tokens, at)
            usage.points.append((at, tokens))
    events = sorted(
        ({**event, "wis": sorted(str(name) for name in event["wis"] if name)} for event in found.values()),
        key=_integration_key,
    )
    usage.integrations = [event for event in events if "handed" not in event]
    usage.handoffs = [event for event in events if "handed" in event]
    usage.markers.sort()
    return usage


def table_names(text: str) -> set[str]:
    """本文に現れるレビュー指摘管理表のファイル名を、接尾辞の位置から区切りの文字まで戻って取り出す。

    空白のない長い本文（日本語の段落など）で正規表現が戻り読みを繰り返さないよう、接尾辞の出現ごとに1回だけ走査する。
    pyfltr: allow-comment(判断の理由)
    """
    names: set[str] = set()
    end = text.find(_TABLE_SUFFIX)
    while end >= 0:
        start = end
        while start > 0 and text[start - 1] not in _NAME_BOUNDARY and not text[start - 1].isspace():
            start -= 1
        if start < end:
            names.add(text[start : end + len(_TABLE_SUFFIX)])
        end = text.find(_TABLE_SUFFIX, end + len(_TABLE_SUFFIX))
    return names


def _cached(cache: dict[str, _Usage], session_id: str, homes: _RecordSources) -> _Usage:
    if session_id not in cache:
        cache[session_id] = read_usage(session_id, homes)
    return cache[session_id]


def _count(turn: _Turn, tokens: dict[str, int], at: datetime.datetime | None) -> None:
    _add(turn.tokens, tokens)
    if at is not None:
        turn.first_at = at if turn.first_at is None or at < turn.first_at else turn.first_at
        turn.last_at = at if turn.last_at is None or at > turn.last_at else turn.last_at
