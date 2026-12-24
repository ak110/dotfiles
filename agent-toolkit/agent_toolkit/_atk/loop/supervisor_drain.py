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
REMIND_SECONDS = 3600.0


class Drains(Handoffs):
    def _observe_drain(self, now: float) -> None:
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
        st = self.state
        held = st.held_wake_items()
        dropped = [item for item in st.pending if "drain" in item and item["id"] not in held and kind in (None, item["drain"])]
        st.pending = [item for item in st.pending if item not in dropped]
        return {item["drain"] for item in dropped}

    def _check_drain(self, now: float, *, fresh: bool = False) -> None:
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
                own.append("担当へ渡るのを待つ伝言")
        if own != st.drain["own"]:
            st.drain["own"] = own
            self._save()
        return bool(own)

    def _finish_drain(self, now: float) -> bool:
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
        st.turn_items = []
        self._write_contract()
        self._save()
        drain.clear(self.directory)
        print("終了待ちの仕事が全て終わった。スーパーバイザーを止める", flush=True)
        return True
