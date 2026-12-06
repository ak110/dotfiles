"""常駐の統括（agents_server上のLLMのセッション）を起こし、交代させ、生かしておく監督の本体。  pyfltr: allow-comment

監督は判断をしない。担当のturn終了・ユーザーの伝言・時刻の契機を統括のturnの区切りで1通にまとめて送り、
統括が止まったか交代を求めた時に後任を起動するだけである（設計は`docs/development/design-process-loop-llm-orchestrator.md`）。
監督の記録（`state.json`）は配送の読み位置と統括の会話IDだけで、レーンとWIの状態は持たない（正はレーンの登録・WIのリース・Git）。
読み位置は送信の成功の後に進めるので、途中で落ちた時は同じ伝言を送り直す（少なくとも1回）。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import shutil
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Literal, Protocol

from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import display_time, json_lines
from agent_toolkit._common.atomic_file import atomic_write

HANDOFF_TOKENS = 400_000
"""コンテキスト使用量の交代の目安。超えたら統括へ知らせ、統括が区切りで交代を求める。  pyfltr: allow-comment"""
CEILING_TOKENS = 600_000
"""統括の求めが無くても交代させる安全側の上限。エンジンの上限の9割の方が小さければそちらを使う。  pyfltr: allow-comment"""
IDLE_WAKE_SECONDS = 1800
"""契機が無くても統括を起こす間隔。  pyfltr: allow-comment"""
FAILURE_WINDOW_SECONDS = 3600
FAILURE_LIMIT = 3
"""この時間内にこの回数だけ統括が止まったら、起こし直さずに監督を止める。  pyfltr: allow-comment"""
LABEL = "統括"
UNREACHABLE = "unreachable"
"""agents_serverへ照会できなかった。統括が止まったとは見なさず、次の点検で確かめ直す。  pyfltr: allow-comment"""

BOOT_PROMPT = """process-loopの統括として動く。
`agent-toolkit:process-loop`スキルを読み、目的・制約・判断基準に従う。
状態は会話に持たず、レーンの登録、WI（`atk wi list`）、Gitから毎回読み直して続ける。
交代で起動された時は、監督の最初の伝言にある前任の引き継ぎを読む。
担当の起動・送信・停止、レーンとWIの状態を変える`atk`の操作は`atk wi process-loop exec -- <atkの引数>`で行う。
この操作は監督の会話IDを所有者にするので、統括が交代しても担当・レーン・WIのリースの所有は変わらない。
agents_serverのMCPツールで担当を起動しない（所有が統括の会話に付き、交代で失われる）。
担当の終了は`atk agents wait`で待たずにturnを終える。監督が担当のturn終了・ユーザーの伝言・時刻の契機で次のturnを起こす。
各turnの最後の応答は先頭行を`状態: completed`にし、そのturnで行ったことと次に待つ契機を短く書く。
統括として続けられない時だけ、続行できない区分と理由で返す（監督は後任を起動する）。
コンテキストの使用量が目安を超えたと知らされたら、作業の区切りで引き継ぎ（進行中の意図と約束だけ）をファイルに書き、
`atk wi process-loop handoff --file <ファイル>`で交代を求めてturnを終える。
"""

CONTRACT = """# process-loopの統括の作業契約

目的: WIの処理を選定から公開まで進め、ユーザーへ届く有益な完了と新しい知見を増やし、コストと無益な残存情報を減らす。
制約: ユーザーの時間・費用・計算資源。状態はレーンの登録・WIのリース・Gitに置き、会話に持たない。
"""


@dataclasses.dataclass(frozen=True)
class Launch:
    state: str
    session_id: str | None = None
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class SessionInfo:
    status: str | None  # Noneはagents_serverが会話を知らない  # pyfltr: allow-comment
    tokens: float | None = None
    window: float | None = None


class Operations(Protocol):
    """監督が外部（agents_server）へ行う操作。試験では偽物に差し替える。  pyfltr: allow-comment"""

    def start(self, key: str, arguments: Mapping[str, Any]) -> Launch: ...
    def stop(self, session_id: str) -> None: ...
    def info(self, session_id: str) -> SessionInfo: ...
    def send(self, session_id: str, text: str) -> bool: ...
    def journal(self) -> Iterable[Mapping[str, Any]]: ...
    def notify(self, title: str) -> None: ...


Outcome = Literal["continue", "stop"]


@dataclasses.dataclass
class State:
    supervisor_id: str
    orchestrator: str | None = None
    generation: int = 0
    distribution: str = ""
    cursor: int = 0
    last_wake_at: float = 0.0
    token_notice: bool = False
    pending_handoff: dict[str, str] | None = None
    rotation_notice: dict[str, str] | None = None
    failures: list[float] = dataclasses.field(default_factory=list)


def _load(path: pathlib.Path) -> State:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        raw = None
    if not isinstance(raw, dict) or not isinstance(raw.get("supervisor_id"), str):
        return State(supervisor_id=str(uuid.uuid4()))
    fields = {field.name for field in dataclasses.fields(State)}
    return State(**{key: value for key, value in raw.items() if key in fields})


class Supervisor:
    def __init__(self, directory: pathlib.Path, ops: Operations) -> None:
        self.directory = directory
        self.ops = ops
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "work").mkdir(exist_ok=True)
        self.state = _load(directory / "state.json")
        self._save()

    @property
    def supervisor_id(self) -> str:
        return self.state.supervisor_id

    def _save(self) -> None:
        atomic_write(self.directory / "state.json", json.dumps(dataclasses.asdict(self.state), ensure_ascii=False))

    def step(self, now: float, distribution: str) -> Outcome:
        """1回の点検。統括のturnの区切りでだけ送信と交代を行う。  pyfltr: allow-comment"""
        st = self.state
        if st.pending_handoff is not None:
            return self._continue_handoff(now, distribution)
        if st.orchestrator is None:
            return self._start(now, distribution)
        info = self.ops.info(st.orchestrator)
        if info.status in ("running", "pending", "starting", UNREACHABLE):
            return "continue"
        if info.status not in ("completed",):
            return self._begin_handoff(now, distribution, f"統括が止まった（状態: {info.status or '不明'}）", failure=True)
        if (self.directory / "stop.json").exists():
            (self.directory / "stop.json").unlink(missing_ok=True)
            return "stop"
        request = self._handoff_request()
        if request is not None:
            return self._begin_handoff(now, distribution, "統括の求め", note=request)
        if st.distribution != distribution:
            return self._begin_handoff(now, distribution, "配布物の更新")
        if info.tokens is not None and info.tokens >= _ceiling(info.window):
            return self._begin_handoff(now, distribution, f"コンテキスト使用量{int(info.tokens)}が上限を超えた")
        self._wake(now, info)
        return "continue"

    def _arguments(self) -> dict[str, Any]:
        contract = self.directory / "contract.md"
        if not contract.exists():
            atomic_write(contract, CONTRACT)
        return {
            "cwd": str(self.directory / "work"),
            "mode": "delegate",
            "model_type": "orchestrate",
            "prompt": BOOT_PROMPT,
            "whole_contract_path": str(contract),
            "label": LABEL,
        }

    def _start(self, now: float, distribution: str) -> Outcome:
        st = self.state
        launch = self.ops.start(f"orchestrator:{st.generation + 1}", self._arguments())
        if launch.state == "started" and launch.session_id:
            self._adopt(launch.session_id, now, distribution, reason="起動", predecessor=None)
        elif launch.state not in ("pending",):
            return self._failed(now, f"統括を起動できない: {launch.detail}")
        return "continue"

    def _begin_handoff(
        self, now: float, distribution: str, reason: str, *, note: str | None = None, failure: bool = False
    ) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        if failure and self._record_failure(now):
            self.ops.stop(st.orchestrator)
            return self._failed(now, f"統括が{FAILURE_LIMIT}回止まった。最後: {reason}")
        st.pending_handoff = {"predecessor": st.orchestrator, "reason": reason, "note": note or ""}
        self._save()
        return self._continue_handoff(now, distribution)

    def _continue_handoff(self, now: float, distribution: str) -> Outcome:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        # 後任は会話を引き継がずに新しく起動する。  # pyfltr: allow-comment
        # 状態はレーンの登録・WI・Gitにあり、所有は監督の会話IDにあるため。  # pyfltr: allow-comment
        launch = self.ops.start(f"orchestrator:{st.generation + 1}", self._arguments())
        if launch.state == "started" and launch.session_id:
            st.rotation_notice = dict(pending)
            st.pending_handoff = None
            self._adopt(launch.session_id, now, distribution, reason=pending["reason"], predecessor=pending["predecessor"])
            self.ops.stop(pending["predecessor"])
        elif launch.state not in ("pending",):
            st.pending_handoff = None
            self._save()
            if self._record_failure(now):
                return self._failed(now, f"後任を起動できない: {launch.detail}")
        return "continue"

    def _adopt(self, session_id: str, now: float, distribution: str, *, reason: str, predecessor: str | None) -> None:
        st = self.state
        st.orchestrator = session_id
        st.generation += 1
        st.distribution = distribution
        st.token_notice = False
        st.last_wake_at = now
        self._save()
        record = {
            "generation": st.generation,
            "session_id": session_id,
            "started_at": now,
            "reason": reason,
            "predecessor": predecessor,
        }
        with (self.directory / "orchestrators.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _record_failure(self, now: float) -> bool:
        st = self.state
        st.failures = [at for at in st.failures if now - at < FAILURE_WINDOW_SECONDS] + [now]
        self._save()
        return len(st.failures) >= FAILURE_LIMIT

    def _failed(self, now: float, detail: str) -> Outcome:
        atomic_write(self.directory / "stopped.json", json.dumps({"at": now, "detail": detail}, ensure_ascii=False))
        self.ops.notify("process-loopの監督が止まった")
        return "stop"

    def _handoff_request(self) -> str | None:
        path = self.directory / "handoff.json"
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        path.unlink(missing_ok=True)
        if not isinstance(request, dict) or request.get("session_id") != self.state.orchestrator:
            return None
        return str(request.get("note", ""))

    def orchestrator_sessions(self) -> set[str]:
        sessions: set[str] = set()
        try:
            lines = json_lines.split_lines((self.directory / "orchestrators.jsonl").read_text(encoding="utf-8"))
        except OSError:
            return sessions
        for line in lines:
            try:
                sessions.add(str(json.loads(line)["session_id"]))
            except ValueError, KeyError, TypeError:
                continue
        return sessions

    def _wake(self, now: float, info: SessionInfo) -> None:
        st = self.state
        assert st.orchestrator is not None
        lines: list[str] = []
        latest = st.cursor
        own = self.orchestrator_sessions()
        for entry in self.ops.journal():
            seq = entry.get("seq")
            if not isinstance(seq, int) or seq <= st.cursor:
                continue
            latest = max(latest, seq)
            raw = entry.get("row")
            row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
            session = row.get("session_id")
            if session in own:
                continue
            body = row.get("agent_message_path") or "（本文なし）"
            lines.append(f"- 担当 {session} のturnが終わった。状態 {row.get('status')}。本文 {body}")
        inbox = sorted((self.directory / "inbox").glob("*.json")) if (self.directory / "inbox").is_dir() else []
        for path in inbox:
            try:
                text = str(json.loads(path.read_text(encoding="utf-8"))["text"])
            except OSError, ValueError, KeyError, TypeError:
                text = f"（読めない伝言 {path.name}）"
            lines.append(f"- ユーザーの指示（/intervene経由）: {text}")
        if (notice := st.rotation_notice) is not None:
            note = notice.get("note") or "（無し）"
            lines.insert(
                0,
                f"- 交代: 前任 {notice['predecessor']} から引き継いだ（理由: {notice['reason']}）。引き継ぎ: {note}",
            )
        cutoff, slot = process_loop_release.release_cutoff(now)
        if st.last_wake_at < cutoff <= now:
            lines.append(f"- リリースの便（{_clock(slot)}）の締切（{_clock(cutoff)}）を過ぎた。")
        if not lines and now - st.last_wake_at >= IDLE_WAKE_SECONDS:
            lines.append(f"- 定期: 前回の起こしから{int((now - st.last_wake_at) // 60)}分。状況を点検する。")
        tokens_over = info.tokens is not None and info.tokens >= HANDOFF_TOKENS
        if lines and tokens_over and not st.token_notice:
            lines.append(
                f"- コンテキスト使用量が{int(info.tokens or 0)}で目安{HANDOFF_TOKENS}を超えた。"
                "作業の区切りで引き継ぎを書き、atk wi process-loop handoff --file <ファイル>で交代を求める。"
            )
        if not lines:
            return
        text = f"[監督から {_clock(now)}]\n" + "\n".join(lines)
        if not self.ops.send(st.orchestrator, text):
            return
        st.cursor = latest
        st.last_wake_at = now
        st.rotation_notice = None
        st.token_notice = st.token_notice or tokens_over
        self._save()
        sent = self.directory / "inbox" / "sent"
        for path in inbox:
            sent.mkdir(parents=True, exist_ok=True)
            shutil.move(path, sent / path.name)


def _ceiling(window: float | None) -> float:
    return min(CEILING_TOKENS, window * 0.9) if window else CEILING_TOKENS


def _clock(at: float) -> str:
    return display_time.format_display_time(at)
