"""スーパーバイザーの本体。  pyfltr: allow-comment

常駐のオーケストレーター（agents_server上のLLMのセッション）を起こし、交代させ、生かしておく。

スーパーバイザーは判断をしない。担当のturn終了・ユーザーの伝言・急ぎのWIの新着・時刻の契機・定期の仕事の期日をオーケストレーターのturnの区切りで1通にまとめて送り、
オーケストレーターが止まったか交代を求めた時に後任を起動するだけである（設計は`docs/development/design-process-loop-llm-orchestrator.md`）。
スーパーバイザーの記録（`state.json`）は配送の読み位置（知らせ済みの急ぎのWIの名前を含む）とオーケストレーターの会話IDだけで、
レーンとWIの状態は持たない（正はレーンの登録・WIのリース・Git）。
読み位置は送信の成功の後に進めるので、途中で落ちた時は同じ伝言を送り直す（少なくとも1回）。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import pathlib
import shutil
import subprocess
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Literal, Protocol

from agent_toolkit._atk.loop import periodic, retention, state_file
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import context_policy, display_time, progress_service_load, service_load, session_registry_state
from agent_toolkit._common.atomic_file import atomic_write

WORK_DIRECTORY = "work"
"""オーケストレーターの作業ディレクトリの、スーパーバイザーの記録の中の名前。  pyfltr: allow-comment

hookはオーケストレーターの判別に使う。
"""
FAILURE_WINDOW_SECONDS = 3600
FAILURE_LIMIT = 3
"""この時間内にこの回数だけオーケストレーターが止まったら、起こし直さずにスーパーバイザーを止める。  pyfltr: allow-comment"""
DISTRIBUTION_QUIET_SECONDS = 600
DISTRIBUTION_LIMIT_SECONDS = 1800
"""配布物の更新による交代は、最後の変化からQUIETたつか、最初の不一致からLIMITたった後のturnの区切りで行う。

手元の統合は数分おきの塊で起きるので、塊の途中で交代せず1回にまとめる。変化が続いても修正が届くまでの遅れはLIMITで抑える。
pyfltr: allow-comment
"""
USAGE_LIMIT_WAIT_SECONDS = 1800
"""オーケストレーターが利用上限で失敗し、解除予定時刻が取れない時に待つ間隔。  pyfltr: allow-comment"""
LABEL = "オーケストレーター"
UNREACHABLE = "unreachable"
"""agents_serverへ照会できなかった。オーケストレーターが止まったとは見なさず、次の点検で確かめ直す。  pyfltr: allow-comment"""

BOOT_PROMPT = "`agent-toolkit:process-loop`スキルを読み、その手順に従ってオーケストレーターとして動く。"

CONTRACT = """# process-loopのオーケストレーターの作業契約

目的: WIの処理を選定から公開まで進め、ユーザーへ届く有益な完了と新しい知見を増やし、コストと無益な残存情報を減らす。
制約: ユーザーの時間・費用・計算資源。状態はレーンの登録・WIのリース・Gitに置き、会話に持たない。
"""
KEPT_HEADING = "## 有効なユーザーの指示"
"""続けて守る指示（`tell --keep`）をスーパーバイザーが書く契約の節。オーケストレーターは書き換えない。  pyfltr: allow-comment"""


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
    usage_limited: bool = False
    resets_at: float | None = None


_USAGE_LIMIT_MARKERS = ("usagelimit", "usage_limit", "usage limit", "hit your limit")


def usage_limit(value: Mapping[str, Any]) -> tuple[bool, float | None]:
    """`atk agents show`の結果から、利用上限による失敗かと、分かれば解除予定時刻（epoch秒）を返す。

    agents_serverは利用上限を`api_error`（`type: usage_limit`か`http_status: 429`、`resets_at`）と、
    終了の`error`（Claudeの`usageLimit`・`apiErrorStatus: 429`、Codexの`codexErrorInfo: usageLimitExceeded`）に残す。
    待つ種類の上限ならagents_server自身が待つので、ここに届くのは待たない種類（週次の上限など）の失敗である。
    pyfltr: allow-comment
    """
    found: list[float] = []
    limited = False

    def visit(node: object) -> None:
        nonlocal limited
        if isinstance(node, Mapping):
            for key, item in node.items():
                if key in ("resets_at", "resetsAt", "retry_at") and isinstance(item, str):
                    with contextlib.suppress(ValueError):
                        stamp = datetime.datetime.fromisoformat(item)
                        if stamp.tzinfo is not None:
                            found.append(stamp.timestamp())
                if (
                    key == "usageLimit"
                    or (key in ("http_status", "apiErrorStatus") and item == 429)
                    or (key == "type" and item == "usage_limit")
                ):
                    limited = True
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str) and any(marker in node.casefold() for marker in _USAGE_LIMIT_MARKERS):
            limited = True

    visit({key: value.get(key) for key in ("api_error", "error")})
    return limited, (max(found) if limited and found else None)


class Operations(Protocol):
    """スーパーバイザーが外部（agents_server）へ行う操作。試験では偽物に差し替える。  pyfltr: allow-comment"""

    def start(self, key: str, arguments: Mapping[str, Any]) -> Launch: ...
    def stop(self, session_id: str) -> None: ...
    def info(self, session_id: str) -> SessionInfo: ...
    def send(self, session_id: str, text: str) -> str | None: ...
    def journal(self) -> Iterable[Mapping[str, Any]]: ...
    def urgent(self) -> Iterable[str] | None:
        """着手前（inbox・processing）で`priority: urgent`のWIのファイル名。読めなければNone。  pyfltr: allow-comment"""

    def notify(self, title: str) -> None: ...
    def read_service_load(self) -> service_load.Snapshot | None: ...
    def registered_lanes(self) -> set[str] | None:
        """レーンの登録にある割当識別子。登録を読めなければNone。  pyfltr: allow-comment"""


Outcome = Literal["continue", "stop"]

DELIVERED = frozenset({"reply_started", "steered", "reply_duplicate"})
"""agents_serverが本文をオーケストレーターへ渡したと確定した配送の結果。  pyfltr: allow-comment"""
UNDELIVERABLE = frozenset({"reply_handoff_required", "reply_ambiguous", "reply_failed"})
"""このオーケストレーターへは届けられない（成否を照合できない）配送の結果。後任へ同じ項目を送る。  pyfltr: allow-comment"""
UNRESUMABLE = "unresumable"
"""送信先の会話の記録が無く、どの送信でも再開できない送信の結果。後任へ同じ項目を送る。  pyfltr: allow-comment"""
SEND_FAILED = "send_failed"
"""送信が失敗した結果。一時的な失敗を含むので、`SEND_FAILURE_LIMIT_SECONDS`続いた時だけ交代する。  pyfltr: allow-comment"""
SEND_FAILURE_LIMIT_SECONDS = 900
"""送信の失敗がこの時間続いたら、再開できないとみなして交代する。  pyfltr: allow-comment

起動枠の待ち、配送の成否の未確定、再開の競合は送信の上限（120秒）の数回分で解ける。
"""
LAUNCH_TIMEOUT_SECONDS = 600
"""起動の結果がこの時間確定しなければ失敗とみなし、次の試行へ進む。  pyfltr: allow-comment

後で現れたオーケストレーターは止める。
"""
AUDIT_INTERVAL_SECONDS = 3600
"""監査役を起動する間隔。前回の監査の起動から数える。  pyfltr: allow-comment"""
AUDIT_TIMEOUT_SECONDS = 3600
"""監査役のturnがこの時間終わらなければ破棄し、次の間隔で起動し直す。  pyfltr: allow-comment"""
AUDIT_ROLE = "process-loop-audit"
AUDIT_LABEL = "監査役"
AUDIT_DIRECTORY = "audit"
AUDIT_LAST = "last.md"
AUDIT_LINE_FINDINGS = (
    "監査役（スーパーバイザーが1時間ごとに起動する独立した会話）の伝言。"
    "各項目を処置するか、処置しない理由をturnの出力に残す（次の監査役が確かめる）。"
)
AUDIT_LINE_QUIET = "監査役（スーパーバイザーが1時間ごとに起動する独立した会話）の結果。伝言は無い。"
"""process-loop画面は`伝言は無い。`の有無で、監査の伝言の有無を見分ける（`static/process_loop.js`）。  pyfltr: allow-comment"""
AUDIT_NOTHING = "オーケストレーターへの伝言: なし"
"""監査役の返却がこの行を持てば、それだけではオーケストレーターを起こさず、次の起こしに添える。  pyfltr: allow-comment"""


@dataclasses.dataclass
class State:
    """スーパーバイザーの永続状態。受付のファイルは内容をここへ書いてから移し、項目は配送が確定してから消す。

    配送は少なくとも1回で、重複はありうる。項目は安定したID（待機記録の連番、受付ファイル名）を持ち、
    オーケストレーターは処理済みのIDを無視する。  pyfltr: allow-comment
    """

    supervisor_id: str
    orchestrator: str | None = None
    generation: int = 0
    launch_attempt: int = 0
    launch_since: float | None = None
    abandoned: list[str] = dataclasses.field(default_factory=list)
    distribution: str = ""
    ingested: int = 0
    pending: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    last_wake_at: float = 0.0
    token_notice: bool = False
    orchestrators: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    pending_handoff: dict[str, str] | None = None
    rotation_notice: dict[str, str] | None = None
    failures: list[float] = dataclasses.field(default_factory=list)
    urgent_seen: list[str] = dataclasses.field(default_factory=list)
    urgent_seq: int = 0
    distribution_seen: str | None = None
    """採用済みと異なる配布物の値のうち最後に見たもの。Noneは不一致が無い。  pyfltr: allow-comment"""
    distribution_first_at: float | None = None
    distribution_changed_at: float | None = None
    usage_limit_until: float | None = None
    """オーケストレーターが利用上限で失敗した時、後任を起動せずに待つ期限。  pyfltr: allow-comment"""
    periodic_sent: dict[str, float] = dataclasses.field(default_factory=dict)
    """定期の仕事ごとに、期日の行を最後に届けた時刻。単独で起こし直す間隔の判定に使う。  pyfltr: allow-comment"""
    load_seen: dict[str, int] = dataclasses.field(default_factory=dict)
    periodic_origin: float | None = None
    """定期の仕事の期日を、記録も配送も無い時に数える起点（最初のオーケストレーターの起動）。  pyfltr: allow-comment

    `orchestrators`を刈り込んでも変わらないよう、専用の値に持つ。
    """
    orchestrators_pruned_until: float | None = None
    """`orchestrators`を刈り込んだ境界。残る最古の世代の起動時刻で、これより前の世代は記録に無い。  pyfltr: allow-comment"""
    kept: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    """届けた続けて守る指示（`tell --keep`）。  pyfltr: allow-comment

    取り消しか置き換えが届くまで契約の節に書き、全ての後任へ渡す。
    """
    send_failed_since: float | None = None
    """今のオーケストレーターへの送信が失敗し続けている最初の時刻。届くか動いていると分かれば消す。  pyfltr: allow-comment"""
    legacy_scheduler_id: str | None = None
    """旧スケジューラーの記録（`process-loop/state.json`）を消す前に移した`scheduler_id`。  pyfltr: allow-comment

    消費の集計（`wi-stage-costs`）が旧スケジューラーの起動したレーンを判別するために残す。
    """
    audit_session: str | None = None
    """実行中の監査役の会話ID。turnの終了か打ち切りで破棄して空に戻す。  pyfltr: allow-comment"""
    audit_attempt: int = 0
    audit_started_at: float | None = None
    """最後に監査役の起動を始めた時刻。次の監査の期日と打ち切りの起点。  pyfltr: allow-comment"""
    audit_launching: bool = False
    audit_ended: bool = False
    audit_abandoned: dict[str, float] = dataclasses.field(default_factory=dict)
    """結果が確定しないまま見限った監査役の起動の鍵と、見限った時刻。後から現れた会話を破棄する。  pyfltr: allow-comment"""
    audit_discarded: list[str] = dataclasses.field(default_factory=list)
    """見限った起動から後で現れて破棄した監査役の会話。そのturn終了を担当の終了として転送しない。  pyfltr: allow-comment"""


def _load(directory: pathlib.Path) -> State:
    raw = state_file.read(directory)
    if raw is None or not isinstance(raw.get("supervisor_id"), str):
        return State(supervisor_id=str(uuid.uuid4()))
    fields = {field.name for field in dataclasses.fields(State)}
    return State(**{key: value for key, value in raw.items() if key in fields})


class Supervisor:
    def __init__(self, directory: pathlib.Path, ops: Operations, *, state_dir: pathlib.Path | None = None) -> None:
        """`state_dir`を渡すと、最初の点検でその配下の旧方式の記録を消す。  pyfltr: allow-comment

        `directory`は`<state_dir>/process-loop/supervisor`である。
        """
        self.directory = directory
        self.ops = ops
        self.state_dir = state_dir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / WORK_DIRECTORY).mkdir(exist_ok=True)
        self.state = _load(directory)
        if self.state.periodic_origin is None and self.state.orchestrators:
            self.state.periodic_origin = float(self.state.orchestrators[0].get("started_at") or 0) or None
        self._save()
        self._legacy_done = False
        self._swept_at: float | None = None

    @property
    def supervisor_id(self) -> str:
        return self.state.supervisor_id

    def _save(self) -> None:
        atomic_write(self.directory / state_file.NAME, json.dumps(dataclasses.asdict(self.state), ensure_ascii=False))

    def step(self, now: float, distribution: str) -> Outcome:
        """1回の点検。  pyfltr: allow-comment

        担当の終了は毎回取り込み、送信と交代はオーケストレーターのturnの区切りでだけ行う。
        """
        st = self.state
        self._ingest()
        self._housekeep(now)
        self._reap_abandoned()
        self._observe_distribution(now, distribution)
        self._audit(now)
        if st.pending_handoff is not None:
            return self._continue_handoff(now, distribution)
        if st.orchestrator is None:
            return self._start(now, distribution)
        if st.usage_limit_until is not None:
            return self._await_usage_limit(now, distribution)
        info = self.ops.info(st.orchestrator)
        if info.status in ("running", "pending", "starting", UNREACHABLE):
            if info.status == "running" and st.send_failed_since is not None:
                st.send_failed_since = None
                self._save()
            return "continue"
        # 照会で不明（None）な会話は、turnを終えて保持期限で解放され、  # pyfltr: allow-comment
        # 管理サービスの手元でだけ再開できるものを含む。  # pyfltr: allow-comment
        # 照会は登録簿しか読めないので、turnの区切りとして扱い、起こしの送信の結果で交代を決める。  # pyfltr: allow-comment
        if info.status not in ("completed", None):
            if info.usage_limited:
                # 同じアカウントの後任も同じ上限で失敗するので、交代せず失敗にも数えずに解除を待つ。  # pyfltr: allow-comment
                st.usage_limit_until = (
                    info.resets_at if info.resets_at is not None and info.resets_at > now else now + USAGE_LIMIT_WAIT_SECONDS
                )
                self._save()
                print(
                    f"オーケストレーターが利用上限で止まった。{_clock(st.usage_limit_until)}まで待ってから後任を起動する",
                    flush=True,
                )
                return "continue"
            return self._begin_handoff(
                now, distribution, f"オーケストレーターが止まった（状態: {info.status or '不明'}）", failure=True
            )
        if (self.directory / "stop.json").exists():
            (self.directory / "stop.json").unlink(missing_ok=True)
            return "stop"
        if (request := self._read_request("handoff.json")) is not None:
            if request.get("session_id") == st.orchestrator:
                outcome = self._begin_handoff(now, distribution, "オーケストレーターの求め", note=str(request.get("note", "")))
                (self.directory / "handoff.json").unlink(missing_ok=True)
                return outcome
            (self.directory / "handoff.json").unlink(missing_ok=True)
        if self._distribution_settled(now):
            return self._begin_handoff(now, distribution, "配布物の更新")
        if info.tokens is not None and info.tokens >= context_policy.rotation_ceiling(info.window):
            return self._begin_handoff(now, distribution, f"コンテキスト使用量{int(info.tokens)}が上限を超えた")
        return self._wake(now, distribution, info)

    def _await_usage_limit(self, now: float, distribution: str) -> Outcome:
        """利用上限の解除を待つ。待つ間も停止要求には従い、期限の後は後任を起動する。  pyfltr: allow-comment"""
        st = self.state
        assert st.usage_limit_until is not None
        if (self.directory / "stop.json").exists():
            (self.directory / "stop.json").unlink(missing_ok=True)
            return "stop"
        if now < st.usage_limit_until:
            return "continue"
        st.usage_limit_until = None
        return self._begin_handoff(now, distribution, "利用上限の解除を待った後の再開")

    def _observe_distribution(self, now: float, distribution: str) -> None:
        """採用済みの配布物との不一致と、値が変わった時刻を記録する。  pyfltr: allow-comment

        オーケストレーターのturnの実行中も記録する。
        """
        st = self.state
        if distribution == st.distribution:
            if st.distribution_seen is None:
                return
            st.distribution_seen = st.distribution_first_at = st.distribution_changed_at = None
        elif distribution != st.distribution_seen:
            st.distribution_first_at = now if st.distribution_first_at is None else st.distribution_first_at
            st.distribution_seen, st.distribution_changed_at = distribution, now
        else:
            return
        self._save()

    def _distribution_settled(self, now: float) -> bool:
        st = self.state
        if st.distribution_first_at is None or st.distribution_changed_at is None:
            return False
        return (
            now - st.distribution_changed_at >= DISTRIBUTION_QUIET_SECONDS
            or now - st.distribution_first_at >= DISTRIBUTION_LIMIT_SECONDS
        )

    def _write_contract(self) -> pathlib.Path:
        """契約を、固定の目的・制約と、届けた続けて守る指示から書く。  pyfltr: allow-comment"""
        contract = self.directory / "contract.md"
        text = CONTRACT
        if self.state.kept:
            rows = [_kept_line(item) for item in self.state.kept]
            text += f"\n{KEPT_HEADING}\n\n解除の知らせが届くまで、交代の後も従うユーザーの指示。\n\n" + "\n".join(rows) + "\n"
        with contextlib.suppress(OSError):
            if contract.read_text(encoding="utf-8") == text:
                return contract
        atomic_write(contract, text)
        return contract

    def _arguments(self) -> dict[str, Any]:
        contract = self._write_contract()
        return {
            "cwd": str(self.directory / WORK_DIRECTORY),
            "mode": "delegate",
            "model_type": "orchestrate",
            "prompt": BOOT_PROMPT,
            "whole_contract_path": str(contract),
            "label": LABEL,
        }

    def _launch(self, now: float) -> tuple[str | None, Outcome | None]:
        """オーケストレーターを起動する。  pyfltr: allow-comment

        要求は試行番号ごとに1回で、失敗が確定した時だけ次の番号で起動し直す。
        """
        st = self.state
        key = f"orchestrator:{st.launch_attempt}"
        launch = self.ops.start(key, self._arguments())
        if launch.state == "started" and launch.session_id:
            st.launch_attempt += 1
            st.launch_since = None
            return launch.session_id, None
        if launch.state != "failed":
            if st.launch_since is None:
                st.launch_since = now
                self._save()
            if now - st.launch_since < LAUNCH_TIMEOUT_SECONDS:
                return None, None
            st.abandoned.append(key)
        st.launch_attempt += 1
        st.launch_since = None
        if self._record_failure(now):
            return None, self._failed(now, f"オーケストレーターを起動できない（{launch.state}）: {launch.detail}")
        return None, None

    def _reap_abandoned(self) -> None:
        """失敗とみなした起動のオーケストレーターが後から現れたら止める。  pyfltr: allow-comment

        オーケストレーターは常に1つにする。
        """
        st = self.state
        kept = []
        for key in st.abandoned:
            launch = self.ops.start(key, self._arguments())
            if launch.state == "started" and launch.session_id:
                if launch.session_id != st.orchestrator:
                    self.ops.stop(launch.session_id)
            elif launch.state != "failed":
                kept.append(key)
        if kept != st.abandoned:
            st.abandoned = kept
            self._save()

    def _start(self, now: float, distribution: str) -> Outcome:
        session, stopped = self._launch(now)
        if session is not None:
            self._adopt(session, now, distribution, reason="起動", predecessor=None)
        return stopped or "continue"

    def _begin_handoff(
        self, now: float, distribution: str, reason: str, *, note: str | None = None, failure: bool = False
    ) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        if failure and self._record_failure(now):
            self.ops.stop(st.orchestrator)
            return self._failed(now, f"オーケストレーターが{FAILURE_LIMIT}回止まった。最後: {reason}")
        st.pending_handoff = {"predecessor": st.orchestrator, "reason": reason, "note": note or ""}
        self._save()
        return self._continue_handoff(now, distribution)

    def _continue_handoff(self, now: float, distribution: str) -> Outcome:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        # 後任は会話を引き継がずに新しく起動する。  # pyfltr: allow-comment
        # 状態はレーンの登録・WI・Gitにあり、所有はスーパーバイザーの会話IDにあるため。  # pyfltr: allow-comment
        session, stopped = self._launch(now)
        if session is None:
            self._save()
            return stopped or "continue"
        st.rotation_notice = dict(pending)
        st.pending_handoff = None
        self._adopt(session, now, distribution, reason=pending["reason"], predecessor=pending["predecessor"])
        self.ops.stop(pending["predecessor"])
        return "continue"

    def _adopt(self, session_id: str, now: float, distribution: str, *, reason: str, predecessor: str | None) -> None:
        st = self.state
        st.orchestrator = session_id
        st.generation += 1
        st.distribution = distribution
        st.distribution_seen = st.distribution_first_at = st.distribution_changed_at = None
        st.token_notice = False
        st.send_failed_since = None
        st.last_wake_at = now
        if st.periodic_origin is None:
            st.periodic_origin = now
        st.orchestrators.append(
            {
                "generation": st.generation,
                "session_id": session_id,
                "started_at": now,
                "reason": reason,
                "predecessor": predecessor,
            }
        )
        self._save()

    def _record_failure(self, now: float) -> bool:
        st = self.state
        st.failures = [at for at in st.failures if now - at < FAILURE_WINDOW_SECONDS] + [now]
        self._save()
        return len(st.failures) >= FAILURE_LIMIT

    def _failed(self, now: float, detail: str) -> Outcome:
        atomic_write(self.directory / "stopped.json", json.dumps({"at": now, "detail": detail}, ensure_ascii=False))
        self.ops.notify("process-loopのスーパーバイザーが止まった")
        return "stop"

    def _read_request(self, name: str) -> dict[str, Any] | None:
        path = self.directory / name
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except OSError, ValueError:
            request = None
        return request if isinstance(request, dict) else {}

    def orchestrator_sessions(self) -> set[str]:
        return {str(record["session_id"]) for record in self.state.orchestrators}

    def _ingest(self) -> None:
        """待機記録の新しい行とユーザーの伝言を項目として状態へ写す。写した後に受付のファイルを移す。

        待機記録はrootの木の全ての待機が案内した行を持つ。項目にするのはスーパーバイザー宛てのturn終了だけで、
        他の担当宛ての行はその担当が受け取り済みであり、進捗やAPI再試行の通知など終了でない行は起こす契機に含めない。
        読み位置は全行で進める。  pyfltr: allow-comment
        """
        st = self.state
        known = {item["id"] for item in st.pending}
        own = self.orchestrator_sessions()
        entries = sorted(
            (entry for entry in self.ops.journal() if isinstance(entry.get("seq"), int) and entry["seq"] > st.ingested),
            key=lambda entry: entry["seq"],
        )
        if entries and entries[0]["seq"] > st.ingested + 1 and st.ingested:
            st.pending.append({"id": f"lost-{entries[0]['seq']}", "lost": entries[0]["seq"] - 1 - st.ingested})
        for entry in entries:
            raw = entry.get("row")
            row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
            session = row.get("session_id")
            if session is not None and session == st.audit_session:
                if _turn_end(entry):
                    self._receive_audit(entry["seq"], row)
            elif (
                session not in own
                and session not in st.audit_discarded
                and entry.get("recipient") == st.supervisor_id
                and _turn_end(entry)
            ):
                st.pending.append(
                    {
                        "id": f"end-{entry['seq']}",
                        "session": session,
                        "status": row.get("status"),
                        "body": self._keep_body(entry["seq"], row.get("agent_message_path")),
                    }
                )
            st.ingested = entry["seq"]
        inbox = sorted((self.directory / "inbox").glob("*.json")) if (self.directory / "inbox").is_dir() else []
        for path in inbox:
            if f"msg-{path.stem}" not in known and f"release-{path.stem}" not in known:
                self._ingest_message(path)
        urgent_changed = self._ingest_urgent()
        if not entries and not inbox and not urgent_changed:
            return
        self._save()
        sent = self.directory / "inbox" / "sent"
        for path in inbox:
            sent.mkdir(parents=True, exist_ok=True)
            shutil.move(path, sent / path.name)

    def _ingest_message(self, path: pathlib.Path) -> None:
        """受付箱の1件を項目にする。取り消しと置き換えは、未配達の対象を配達せずに取り下げる。  pyfltr: allow-comment

        配達済みの対象の取り消しは定型の知らせの項目にし、続けて守る指示の契約の節は知らせが届いた時に直す。
        """
        st = self.state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            raw = None
        if not isinstance(raw, dict) or not isinstance(raw.get("text") or raw.get("release"), str):
            st.pending.append({"id": f"msg-{path.stem}", "text": f"（読めない伝言 {path.name}）"})
            return
        target = raw.get("release") or raw.get("replaces")
        withdrawn = next((item for item in st.pending if isinstance(target, str) and item["id"] == target), None)
        if withdrawn is not None:
            st.pending.remove(withdrawn)
        if "release" in raw:
            # 取り下げた置き換えが指していた配達済みの指示も、ユーザーは取り消している。  # pyfltr: allow-comment
            released = target if withdrawn is None else withdrawn.get("replaces")
            if released is not None:
                st.pending.append({"id": f"release-{path.stem}", "release": released})
            return
        item: dict[str, Any] = {"id": f"msg-{path.stem}", "text": str(raw["text"])}
        for key in ("note", "said_at"):
            if raw.get(key) is not None:
                item[key] = raw[key]
        if isinstance(target, str):
            # 未配達の対象は配達せずに取り下げたので、  # pyfltr: allow-comment
            # 新しい伝言はその対象が置き換えていた指示を引き継ぐ。  # pyfltr: allow-comment
            replaced = withdrawn.get("replaces") if withdrawn is not None else target
            if replaced is not None:
                item["replaces"] = replaced
            was_kept = (withdrawn or {}).get("keep") or any(row["id"] == target for row in st.kept)
            item["keep"] = bool(raw.get("keep") or was_kept)
        elif raw.get("keep"):
            item["keep"] = True
        st.pending.append(item)

    def _apply_kept(self, items: list[dict[str, Any]], now: float) -> None:
        """届いた伝言・知らせを、続けて守る指示の一覧へ反映する。  pyfltr: allow-comment"""
        st = self.state
        before = list(st.kept)
        for item in items:
            target = item.get("release") or item.get("replaces")
            index = next((i for i, row in enumerate(st.kept) if row["id"] == target), None)
            if index is not None:
                st.kept.pop(index)
            if item.get("keep") and "text" in item and all(row["id"] != item["id"] for row in st.kept):
                row = {"id": item["id"], "text": item["text"], "at": now}
                if item.get("said_at") is not None:
                    row["said_at"] = item["said_at"]
                st.kept.insert(len(st.kept) if index is None else index, row)
        if st.kept != before:
            self._write_contract()

    def _ingest_urgent(self) -> bool:
        """新しく急ぎになったWIを項目にする。急ぎでなくなった名前は忘れ、再び急ぎになれば別のIDで知らせ直す。

        IDは急ぎになった回ごとに連番を付ける。再配送は同じID、新しい急ぎの発生は別のIDになる。  pyfltr: allow-comment
        """
        st = self.state
        found = self.ops.urgent()
        if found is None:
            return False
        current = sorted(set(found))
        if current == st.urgent_seen:
            return False
        queued = {item.get("urgent") for item in st.pending}
        for name in current:
            if name in st.urgent_seen or name in queued:
                continue
            st.urgent_seq += 1
            st.pending.append({"id": f"urgent-{st.urgent_seq}", "urgent": name})
        st.urgent_seen = current
        return True

    def _housekeep(self, now: float) -> None:
        """起動後の最初の点検で旧方式の記録を消し、周期ごとに期限を過ぎた記録と世代を消す。  pyfltr: allow-comment

        配達前の項目が指す本文、交代の途中と今の世代の引き継ぎは期限を過ぎても残す。
        """
        loop = self.directory.parent
        if not self._legacy_done and self.state_dir is not None:
            self._legacy_done = True
            self._adopt_legacy_scheduler(self.state_dir / "process-loop" / "state.json")
            for path in retention.remove_legacy(self.state_dir, _report):
                print(f"旧方式のprocess-loopの記録を消した: {path}", flush=True)
        if self._swept_at is not None and now - self._swept_at < retention.SWEEP_INTERVAL_SECONDS:
            return
        self._swept_at = now
        removed = retention.sweep(loop, now, self._kept_files(), self.ops.registered_lanes(), _report)
        if removed:
            print(f"保持期間を過ぎたprocess-loopの記録を{len(removed)}件消した", flush=True)
        self._prune_orchestrators(now)

    def _adopt_legacy_scheduler(self, path: pathlib.Path) -> None:
        st = self.state
        if st.legacy_scheduler_id is not None:
            return
        try:
            value = json.loads(path.read_text(encoding="utf-8")).get("scheduler_id")
        except OSError, ValueError, AttributeError:
            return
        if isinstance(value, str) and value:
            st.legacy_scheduler_id = value
            self._save()

    def _kept_files(self) -> list[pathlib.Path]:
        st = self.state
        kept = [pathlib.Path(str(item["body"])) for item in st.pending if item.get("body")]
        for notice in (st.rotation_notice, st.pending_handoff):
            if notice and notice.get("note"):
                kept.append(pathlib.Path(notice["note"]))
        handoffs = self.directory / "handoffs"
        if st.orchestrator:
            kept.append(handoffs / f"{st.orchestrator}.md")
        if st.orchestrators and st.orchestrators[-1].get("predecessor"):
            kept.append(handoffs / f"{st.orchestrators[-1]['predecessor']}.md")
        return kept

    def _prune_orchestrators(self, now: float) -> None:
        """次の世代へ替わってから保持期間を過ぎた世代を`orchestrators`から除く。今の世代は残す。  pyfltr: allow-comment"""
        st = self.state
        rows = st.orchestrators
        drop = 0
        while drop < len(rows) - 1 and now - float(rows[drop + 1].get("started_at") or now) >= retention.RETENTION_SECONDS:
            drop += 1
        if not drop:
            return
        st.orchestrators = rows[drop:]
        st.orchestrators_pruned_until = float(st.orchestrators[0].get("started_at") or now)
        self._save()

    def _audit(self, now: float) -> None:
        """監査役を1時間ごとに独立した会話で起動し、turnの終了か打ち切りで破棄する。

        同時には1つだけ起動する。前回の監査の起動から間隔が過ぎても、その後にオーケストレーターを起こしていなければ省く
        （点検する新しい行動が無いため）。監査役はスーパーバイザーが起動し、結果はスーパーバイザーがオーケストレーターへ渡す。
        オーケストレーターに起動と受領を任せると、都合の悪い指摘を起動しないか、受け取っても処置せずに済ませられるためである。
        監査役の起動・停止の失敗はオーケストレーターの運転を止めないので、記録して次の点検へ回す。  pyfltr: allow-comment
        """
        st = self.state
        self._reap_audits(now)
        if st.audit_session is not None:
            assert st.audit_started_at is not None
            if st.audit_ended or now - st.audit_started_at >= AUDIT_TIMEOUT_SECONDS:
                if not st.audit_ended:
                    print(f"監査役{st.audit_session}が{AUDIT_TIMEOUT_SECONDS}秒で終わらないため破棄する", flush=True)
                self.ops.stop(st.audit_session)
                st.audit_session = None
                st.audit_ended = False
                self._save()
            return
        if not st.audit_launching:
            if st.orchestrator is None or st.usage_limit_until is not None or st.periodic_origin is None:
                return
            since = st.audit_started_at if st.audit_started_at is not None else st.periodic_origin
            if now - since < AUDIT_INTERVAL_SECONDS or st.last_wake_at < since:
                return
            st.audit_started_at = now
            st.audit_launching = True
            self._save()
        key = f"audit:{st.audit_attempt}"
        try:
            launch = self.ops.start(key, self._audit_arguments())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"監査役の起動（{key}）を受け付けさせられない: {error}。次の点検で同じ起動を照会し直す", flush=True)
            return
        if launch.state == "started" and launch.session_id:
            st.audit_session = launch.session_id
        elif launch.state == "pending" and now - (st.audit_started_at or now) < LAUNCH_TIMEOUT_SECONDS:
            return
        else:
            if launch.state != "failed":
                st.audit_abandoned[key] = now
            print(f"監査役を起動できない（{launch.state}）: {launch.detail}。次の間隔で起動し直す", flush=True)
        st.audit_attempt += 1
        st.audit_launching = False
        self._save()

    def _reap_audits(self, now: float) -> None:
        """見限った起動から後で現れた監査役を破棄する。監査役は常に1つにする。

        起動の記録が確定しないまま打ち切りの時間を過ぎた鍵は照会をやめる（その頃には監査役のturnも打ち切りの対象である）。
        pyfltr: allow-comment
        """
        st = self.state
        if not st.audit_abandoned:
            return
        kept: dict[str, float] = {}
        for key, since in st.audit_abandoned.items():
            try:
                launch = self.ops.start(key, self._audit_arguments())
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"見限った監査役の起動（{key}）を照会できない: {error}。次の点検で照会し直す", flush=True)
                kept[key] = since
                continue
            if launch.state == "started" and launch.session_id:
                print(f"見限った起動（{key}）の監査役{launch.session_id}が現れたため破棄する", flush=True)
                self.ops.stop(launch.session_id)
                st.audit_discarded = [*st.audit_discarded, launch.session_id][-10:]
            elif launch.state != "failed" and now - since < AUDIT_TIMEOUT_SECONDS:
                kept[key] = since
        st.audit_abandoned = kept
        self._save()

    def _audit_arguments(self) -> dict[str, Any]:
        directory = self.directory / AUDIT_DIRECTORY
        directory.mkdir(exist_ok=True)
        last = directory / AUDIT_LAST
        return {
            "cwd": str(directory),
            "mode": "task",
            "subagent_md_path": AUDIT_ROLE,
            "whole_contract_path": str(self._write_contract()),
            "label": AUDIT_LABEL,
            "extra_params": {
                "スーパーバイザーの記録": str(self.directory),
                "前回の監査結果": str(last) if last.is_file() else "なし",
            },
        }

    def _receive_audit(self, seq: int, row: Mapping[str, Any]) -> None:
        """監査役の返却を次の監査役へ残し、伝言があればオーケストレーターへ渡す項目にする。  pyfltr: allow-comment

        次の監査役が前回の指摘の処置を確かめられるよう、直近の返却だけを`audit/last.md`へ上書きで残す。
        """
        st = self.state
        st.audit_ended = True
        source = row.get("agent_message_path")
        try:
            text = pathlib.Path(str(source)).read_text(encoding="utf-8", errors="replace") if source else ""
        except OSError:
            text = ""
        if row.get("status") != "completed" or not text:
            print(
                f"監査役{st.audit_session}が結果を返さずに終わった（状態 {row.get('status')}）。"
                f"会話を破棄して次の間隔で起動し直す。原因はatk agents logs {st.audit_session}で確かめる",
                flush=True,
            )
            return
        atomic_write(self.directory / AUDIT_DIRECTORY / AUDIT_LAST, text)
        # 結果はオーケストレーターの会話に残し、process-loop画面の会話の表示に時系列で出す。  # pyfltr: allow-comment
        # 監査のための別の記録は溜めない。  # pyfltr: allow-comment
        # 伝言の無い結果は、それだけでは起こさずに次の起こしへ添える。  # pyfltr: allow-comment
        quiet = any(line.strip() == AUDIT_NOTHING for line in text.splitlines())
        st.pending.append({"id": f"audit-{seq}", "audit": text.strip(), "quiet": quiet})

    def _keep_body(self, seq: int, source: object) -> str | None:
        if not isinstance(source, str):
            return None
        target = self.directory / "events" / f"{seq}.md"
        if not target.exists():
            try:
                text = pathlib.Path(source).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return source
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, text)
        return str(target)

    def _wake(self, now: float, distribution: str, info: SessionInfo) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        items = list(st.pending)
        # 監査役の結果は返却の本文を含むので末尾に置く。  # pyfltr: allow-comment
        # 画面は最初の監査の行より前の行を他の項目として数える。  # pyfltr: allow-comment
        # 伝言の無い結果だけでは起こさない。  # pyfltr: allow-comment
        lines = [_item_line(item) for item in items if "audit" not in item]
        audits = [_item_line(item) for item in items if "audit" in item]
        loud = any("audit" in item and not item.get("quiet") for item in items)
        rotation = st.rotation_notice
        if rotation is not None:
            note = rotation.get("note") or "（無し）"
            lines.insert(
                0, f"- 交代: 前任 {rotation['predecessor']} から引き継いだ（理由: {rotation['reason']}）。引き継ぎ: {note}"
            )
        cutoff, slot = process_loop_release.release_cutoff(now)
        if st.last_wake_at < cutoff <= now:
            lines.append(f"- リリースの便（{_clock(slot)}）の締切（{_clock(cutoff)}）を過ぎた。")
        due = self._due_jobs(now)
        if lines or loud or any(standalone for _, _, standalone in due):
            lines += [_periodic_line(job, done) for job, done, _ in due]
        tokens_over = context_policy.boundary_due(info.tokens)
        load_seen = self._load_notice(lines) if lines or loud else None
        if (lines or loud) and tokens_over and not st.token_notice:
            lines.append(
                f"- コンテキスト使用量が{int(info.tokens or 0)}で目安{context_policy.BOUNDARY_TOKENS}を超えた。"
                "作業の区切りで引き継ぎを書き、atk wi process-loop handoff --file <ファイル>で交代を求める。"
            )
        if not lines and not loud and info.status is None:
            lines.append("- 確認: 解放された会話が送信で再開できるかを確かめるために起こした。新しい契機は無い。")
        if not lines and not loud:
            return "continue"
        lines += audits
        delivery = self.ops.send(st.orchestrator, f"[スーパーバイザーから {_clock(now)}]\n" + "\n".join(lines))
        if delivery == UNRESUMABLE:
            return self._begin_handoff(now, distribution, "オーケストレーターが止まった（送信で再開できない）", failure=True)
        if delivery in UNDELIVERABLE:
            return self._begin_handoff(now, distribution, f"オーケストレーターへ伝言を届けられない（{delivery}）", failure=True)
        if delivery == SEND_FAILED:
            if st.send_failed_since is None:
                st.send_failed_since = now
                self._save()
            if now - st.send_failed_since < SEND_FAILURE_LIMIT_SECONDS:
                return "continue"
            minutes = SEND_FAILURE_LIMIT_SECONDS // 60
            return self._begin_handoff(
                now, distribution, f"オーケストレーターへの送信が{minutes}分失敗し続けた（再開できない）", failure=True
            )
        if delivery not in DELIVERED:
            return "continue"
        st.send_failed_since = None
        delivered = {item["id"] for item in items}
        st.pending = [item for item in st.pending if item["id"] not in delivered]
        self._apply_kept(items, now)
        st.last_wake_at = now
        st.periodic_sent.update({job.key: now for job, _, _ in due})
        if rotation is not None:
            st.rotation_notice = None
        if load_seen is not None:
            st.load_seen = load_seen
        st.token_notice = st.token_notice or tokens_over
        self._save()
        return "continue"

    def _due_jobs(self, now: float) -> list[tuple[periodic.Job, float | None, bool]]:
        """期日を過ぎた定期の仕事と、前回の実施時刻、単独でも起こすか。

        期日はオーケストレーターが記録した前回の実施から数え、一度も記録も配送もしていない仕事は最初のオーケストレーターの起動から数える。
        他の契機の伝言には期日の仕事を毎回含める。
        記録が無いまま届け済みの仕事は、単独では間隔ごとに1回だけ起こし直す（オーケストレーターが記録しないまま起こし続けないため）。
        pyfltr: allow-comment
        """
        st = self.state
        done = periodic.read(self.directory)
        first = st.periodic_origin if st.periodic_origin is not None else now
        due = []
        for job in periodic.JOBS:
            last = done.get(job.key)
            sent = st.periodic_sent.get(job.key)
            # 記録が無く届け済みの仕事は、期日を過ぎたまま未実施なので毎回含める。  # pyfltr: allow-comment
            since = last if last is not None else (first if sent is None else None)
            if since is not None and now - since < job.interval:
                continue
            standalone = sent is None or (last is not None and sent <= last) or now - sent >= job.interval
            due.append((job, last, standalone))
        return due

    def _load_notice(self, lines: list[str]) -> dict[str, int] | None:
        """agents_serverが過大と判定した負荷区間を、他の契機で起こす伝言に1回だけ添える。

        判定は`service_load.Window`が持ち、スーパーバイザーは判定しない。負荷の告知だけでは起こさず、
        過大でない区間（正常、過大でない0イベント）、未計測の区間、世代交代は伝言に載せない。0イベントでも過大なら載せる。
        読むのは起こす時だけで、定期の読み取りを増やさない。
        配送が確定した時に返した読み位置を保存し、知らせなかった区間も含めて同じ区間を二度読まない。  pyfltr: allow-comment
        """
        sample = self.ops.read_service_load()
        if sample is None or not sample.windows:
            return None
        key = f"{sample.generation}:{sample.process}"
        fresh = [row for row in sample.windows if row.sequence > self.state.load_seen.get(key, 0)]
        if not fresh:
            return None
        excessive = [row for row in fresh if row.exceeded_metrics()]
        if excessive:
            lines.append(
                f"- agents_serverの負荷が担当数・イベント数に見合わない区間が{len(excessive)}件あった。"
                f"最新: {progress_service_load.format_window(excessive[-1])}。作業と公開は止めない。原因を調べるならAWIにする。"
                f"詳細: atk run-script progress-check-detail -- --category service_load --generation {sample.generation}"
                f" --process {sample.process} --first {excessive[0].sequence} --last {excessive[-1].sequence}"
            )
        return {key: fresh[-1].sequence}


def _periodic_line(job: periodic.Job, done: float | None) -> str:
    previous = _clock(done) if done is not None else "記録なし"
    return (
        f"- 定期: {job.title}の期日（前回 {previous}）。{job.action}。"
        f"済んだらatk wi process-loop periodic-done {job.key}で記録する。"
    )


def _turn_end(entry: Mapping[str, Any]) -> bool:
    """turn終了を案内した行か。進捗の通知・API再試行など終了でない行と、行の無い旧版のrunの印は除く。

    現行の終了は`end:`の鍵を持つ（同じ配送の通知の鍵が並ぶことがある）。旧版の待機から写した行は
    `legacy-run:<run>:<session>`の鍵を持ち、終了の行だけが終了状態を持つ。  pyfltr: allow-comment
    """
    keys = [key for key in entry.get("keys") or () if isinstance(key, str)]
    if any(key.startswith("end:") for key in keys):
        return True
    raw = entry.get("row")
    row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    legacy = any(key.startswith("legacy-run:") and key.endswith(f":{row.get('session_id')}") for key in keys)
    return legacy and row.get("status") in session_registry_state.TERMINAL_STATUSES


def _item_line(item: Mapping[str, Any]) -> str:
    head = f"- [{item['id']}]"
    if "lost" in item:
        return (
            f"{head} 待機記録が古い行を畳んだため、"
            f"スーパーバイザー宛ての担当のturn終了を含みうる行{item['lost']}件を読めなかった。"
            "atk wi process-loop exec -- agents list --include-terminatedで担当の状態を確かめる。"
        )
    if "urgent" in item:
        return f"{head} 急ぎ（urgent）のWI {item['urgent']} が着手前に加わった。選定と稼働中の担当への割り込みを判断する。"
    if "release" in item:
        return f"{head} ユーザーが伝言[{item['release']}]を取り消した。その伝言に基づいて担当へ伝えた指示も取り消す。"
    if "text" in item:
        said = f"、{_clock(float(item['said_at']))}の発話" if isinstance(item.get("said_at"), (int, float)) else ""
        line = f"{head} ユーザーの指示（/intervene経由{said}）: {item['text']}"
        if item.get("replaces"):
            line += f"\n  - [{item['id']}]は[{item['replaces']}]を置き換える。前の伝言に基づいて担当へ伝えた指示も直す。"
        if item.get("keep"):
            line += f"\n  - 続けて守る指示。契約の「{KEPT_HEADING[3:]}」に残り、取り消しまで交代の後も有効である。"
        if item.get("note"):
            line += f"\n  - 送り手の注記（ユーザーの指示ではない）: {item['note']}"
        return line
    if "audit" in item:
        return f"{head} {AUDIT_LINE_QUIET if item.get('quiet') else AUDIT_LINE_FINDINGS}\n{item['audit']}"
    body = item.get("body") or "（本文なし）"
    return f"{head} 担当 {item.get('session')} のturnが終わった。状態 {item.get('status')}。本文 {body}"


def _kept_line(row: Mapping[str, Any]) -> str:
    said = f"、{_clock(float(row['said_at']))}の発話" if isinstance(row.get("said_at"), (int, float)) else ""
    text = str(row["text"]).replace("\n", "\n  ")
    return f"- [{row['id']}]（{_clock(float(row['at']))}に受付{said}）{text}"


def _report(message: str) -> None:
    print(message, flush=True)


def _clock(at: float) -> str:
    return display_time.format_display_time(at)
