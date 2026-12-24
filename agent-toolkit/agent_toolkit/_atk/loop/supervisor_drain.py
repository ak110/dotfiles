"""終了待ちの間のスーパーバイザーの点検: 記録の観測、残る仕事の確認、停止。  pyfltr: allow-comment

終了待ちの間は新しい仕事を始めず、この場所の担当・受け渡し・pushの途中のものがなくなった時に、
オーケストレーターを区切りで止めて自分も終わる。残る仕事を照会できない間は止まらない。
"""

from __future__ import annotations

from agent_toolkit._atk.loop.supervisor_handoff import Handoffs
from agent_toolkit._atk.loop.supervisor_records import (
    DELIVERY_DEADLINE_SECONDS,
    LATE_LAUNCH_SECONDS,
    DrainState,
    deliverable,
)
from agent_toolkit._atk.loop_state import drain

CHECK_SECONDS = 60.0
"""残る仕事を照会する間隔。止まる直前は、間隔によらず照会し直す。  pyfltr: allow-comment"""
REMIND_SECONDS = 3600.0
"""担当がいないまま同じ仕事が残る時に、オーケストレーターを起こし直す間隔。  pyfltr: allow-comment"""


class Drains(Handoffs):
    """終了待ちの観測と停止。`Supervisor`が継承する。  pyfltr: allow-comment"""

    def _observe_drain(self, now: float) -> None:
        """終了待ちの指定と解除を読み、変わった時にオーケストレーターへ1回だけ伝える。  pyfltr: allow-comment"""
        st = self.state
        record = drain.read(self.directory)
        if (None if record is None else record.at) == (None if st.drain is None else st.drain["at"]):
            return
        withdrawn = self._withdraw_drain_items()
        if record is None:
            st.drain = None
            if "start" not in withdrawn:
                st.pending.append({"id": f"drain-resumed-{int(now)}", "drain": "resumed"})
            print("終了待ちが解除された。通常の巡回に戻る", flush=True)
        else:
            st.drain = DrainState(
                at=record.at, checked_at=None, workers=None, working=[], judgments=[], own=[], idle_since=None, reminded_at=None
            )
            st.pending.append({"id": f"drain-{int(now)}", "drain": "start"})
            print("終了待ちに入る。新しい仕事を受け付けず、動いている仕事が終わったら止まる", flush=True)
        self._write_contract()
        self._save()

    def _withdraw_drain_items(self, kind: str | None = None) -> set[str]:
        """届いていない終了待ちの知らせを取り下げ、その種類を返す。  pyfltr: allow-comment"""
        st = self.state
        held = st.held_wake_items()
        dropped = [item for item in st.pending if "drain" in item and item["id"] not in held and kind in (None, item["drain"])]
        st.pending = [item for item in st.pending if item not in dropped]
        return {item["drain"] for item in dropped}

    def _check_drain(self, now: float, *, fresh: bool = False) -> None:
        """残る仕事を照会して記録し、オーケストレーターの判断だけが残る時は残りを挙げて起こす。  pyfltr: allow-comment"""
        st = self.state
        current = st.drain
        if current is None:
            return
        if not fresh and current["checked_at"] is not None and now - current["checked_at"] < CHECK_SECONDS:
            return
        remains = self.ops.drain_remains()
        judgments = list(remains.judgments)
        if remains.working or not judgments:
            current["idle_since"] = None
        elif current["idle_since"] is None or judgments != current["judgments"]:
            current["idle_since"] = now
            current["reminded_at"] = None
        current.update(checked_at=now, workers=remains.workers, working=list(remains.working), judgments=judgments)
        current["own"] = self._unsettled(now)
        reminded, idle = current["reminded_at"], current["idle_since"]
        if idle is not None and (
            now - idle >= DELIVERY_DEADLINE_SECONDS if reminded is None else now - reminded >= REMIND_SECONDS
        ):
            self._withdraw_drain_items("remains")
            st.pending.append({"id": f"drain-remains-{int(now)}", "drain": "remains", "remains": judgments, "queued_at": now})
            current["reminded_at"] = now
        self._save()

    def _unsettled(self, now: float) -> list[str]:
        """スーパーバイザー自身の途中の操作のうち、終わりを待つもの。  pyfltr: allow-comment"""
        st = self.state
        found = []
        requested = st.launch_payg is not None and st.launch_payg["attempt"] == st.launch_attempt
        young = [at for at in (*st.abandoned.values(), *st.audit_abandoned.values()) if now - at < LATE_LAUNCH_SECONDS]
        if st.launch_since is not None or requested or st.audit_launching or young:
            found.append("起動の結果の確定待ち")
        if st.audit_session is not None:
            found.append("監査役")
        if st.periodic_runs:
            found.append(f"実行中の定期の仕事: {'、'.join(sorted(st.periodic_runs))}")
        if (st.pending_handoff or {}).get("release") == "waiting":
            found.append("前任のオーケストレーターの解放待ち")
        return found

    def _drained(self, now: float, *, reachable: bool) -> bool:
        """残る仕事がなければ、オーケストレーターを止めて真を返す。

        `reachable`は、オーケストレーターがturnの区切りにいて伝言を受け取れることを示す。
        受け取れる間は届いた知らせを先に渡し、受け取れない時は次の起動まで記録に残す。  pyfltr: allow-comment
        """
        st = self.state
        current = st.drain
        if current is None or current["working"] or current["judgments"]:
            return False
        if self._drain_blocked(now, reachable=reachable):
            return False
        if current["checked_at"] != now:
            self._check_drain(now, fresh=True)
        if current["working"] or current["judgments"]:
            return False
        # 照会の間に届いた担当の終了は、次の点検で取り込む。  # pyfltr: allow-comment
        if any(isinstance(entry.get("seq"), int) and entry["seq"] > st.ingested for entry in self.ops.journal()):
            return False
        return self._finish_drain(now)

    def _drain_blocked(self, now: float, *, reachable: bool) -> bool:
        st = self.state
        assert st.drain is not None
        own = self._unsettled(now)
        if reachable:
            if any(deliverable(item) and "drain" not in item for item in st.pending):
                own.append("オーケストレーターへ届ける知らせ")
            elif st.wake_attempts:
                own.append("起こす伝言の受理の確認待ち")
        if own != st.drain["own"]:
            st.drain["own"] = own
            self._save()
        return bool(own)

    def _finish_drain(self, now: float) -> bool:
        """止まり始めの印、サービスの無効化、オーケストレーターの停止、記録の削除の順に行う。

        解除は印の前にだけ受け付ける。サービスを無効にできなければ、再起動後に動き出すため止まらない。
        途中で落ちた時は、サービスの中では終了待ちを続け、外では次の起動が記録を消す（`runner.py`）。  pyfltr: allow-comment
        """
        st = self.state
        assert st.drain is not None
        at = st.drain["at"]
        if not drain.mark_stopping(self.directory, at):
            return False
        if (failure := self.ops.disable_service()) is not None:
            drain.mark_stopping(self.directory, at, stopping=False)
            st.drain.update(checked_at=now, working=[f"サービスを無効にできない（{failure}）"])
            self._save()
            print(f"WARNING process-loop: 終了待ちで止まれない。サービスを無効にできない: {failure}", flush=True)
            return False
        if st.orchestrator is not None:
            self.ops.stop(st.orchestrator)
        self._withdraw_drain_items()
        st.drain = st.orchestrator = None
        st.pending_handoff = st.handoff_suspended = st.rotation_notice = None
        st.handoff_retry_at = st.usage_limit_until = st.launch_wait_until = st.failure_pause_until = None
        st.launch_wait_candidates = None
        st.failure_pause_cause = None
        st.wake_attempts = {}
        st.wake_release_required = False
        st.turn_items = []
        self._write_contract()
        self._save()
        drain.clear(self.directory)
        print("終了待ちの仕事が全て終わった。スーパーバイザーを止める", flush=True)
        return True
