from __future__ import annotations

import pathlib
import uuid
from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import glatasks_request, intake_status, neglect, periodic
from agent_toolkit._atk.loop.supervisor_records import CommandResult, CommandState, Expiring, Operations, PendingItem, State
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.usage_forecast import same_window

COMMAND_TIMEOUT_SECONDS = 1500.0
REVIEW_SECONDS = 24 * 3600.0


class Commands:
    directory: pathlib.Path
    ops: Operations
    state: State

    if TYPE_CHECKING:

        def _save(self) -> None: ...

    def _periodic_done(self) -> dict[str, float]:
        return periodic.read(self.directory)

    def _record_command(self, key: str, at: float) -> None:
        periodic.record_command(self.directory, key, at)

    def _advance_commands(self, now: float) -> None:
        """前の結果が届いていない仕事は、届くまで次を動かさない（同じ仕事の項目を溜めないため）。
        pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        for key in list(st.periodic_runs):
            self._collect_command(key, now)
        self._take_glatasks_request()
        waiting = {item["periodic"] for item in st.pending if "periodic" in item}
        done = self._periodic_done()
        due = [
            item.job.key
            for item in periodic.due_jobs(
                done,
                {},
                st.periodic_origin,
                (),
                now,
                publishing=self.ops.publishing_place,
                draining=st.drain is not None,
            )
            if item.job.command
        ]
        for key in due:
            if key not in st.periodic_runs and key not in waiting:
                self._start_command(key, now, done.get(key, st.periodic_origin or now), lost=False)

    def _take_glatasks_request(self) -> None:
        st, key = self.state, glatasks_request.JOB
        if key in st.periodic_runs or (request := glatasks_request.read(self.directory)) is None:
            return
        if st.drain is None:
            last = self._periodic_done().get(key, 0)
            held = st.held_wake_items()
            waiting = next((item for item in st.pending if item.get("periodic") == key and item["id"] not in held), None)
            if waiting is None or not (body := waiting.get("body")):
                waiting = self._queue_result(key, f"{key}-request-{uuid.uuid4().hex}", request.text)
            else:
                path = pathlib.Path(body)
                text = request.text
                if last >= request.at and path.exists():
                    previous = path.read_text(encoding="utf-8")
                    text = previous if previous.endswith(text) else f"{previous}\n\n{text}"
                atomic_write(path, text)
            if last < request.at:
                self._record_command(key, request.at)
            waiting["urgent"] = True
            self._save()
        glatasks_request.remove(self.directory)

    def _queue_result(self, key: str, run: str, text: str) -> PendingItem:
        body = self.directory / "events" / f"periodic-{run}.md"
        body.parent.mkdir(exist_ok=True)
        atomic_write(body, text)
        item: PendingItem = {"id": f"periodic-{run}", "periodic": key, "body": str(body)}
        self.state.pending.append(item)
        return item

    def _start_command(self, key: str, now: float, since: float, *, lost: bool) -> None:
        ident = f"{key}-{int(now)}"
        self.state.periodic_runs[key] = {"id": ident, "at": now, "since": since, "lost": lost}
        self._save()
        try:
            self.ops.start_command(ident, key, since)
        except OSError as error:
            self._finish_command(key, CommandResult(True, f"コマンドを起動できない: {redact_secrets(str(error))}"))

    def _collect_command(self, key: str, now: float) -> None:
        run = self.state.periodic_runs[key]
        result = self.ops.command_result(run["id"])
        if result is CommandState.LOST and self.state.drain is not None and periodic.is_new_work(key):
            del self.state.periodic_runs[key]
            self._save()
            return
        if result is CommandState.LOST:
            if not run["lost"]:
                self._start_command(key, now, run["since"], lost=True)
                return
            result = CommandResult(True, "コマンドが結果を残さずに2回続けて終わった。")
        elif result is CommandState.RUNNING:
            limit = periodic.timeout_of(key, COMMAND_TIMEOUT_SECONDS)
            if now - run["at"] < limit:
                return
            self.ops.stop_command(run["id"])
            result = CommandResult(True, f"コマンドが{int(limit // 60)}分で終わらず打ち切った。")
        assert isinstance(result, CommandResult)
        self._finish_command(key, result)

    def _hands_over(self, key: str, result: CommandResult, now: float) -> bool:
        """判断を済ませた同じ公開待ちを30分ごとに渡すと、1日48回の起こしが同じ判断を繰り返した（2026年12月24日）。
        pyfltr: allow-comment(判断の理由)
        """
        handed = self.state.periodic_handed
        if not result.handoff:
            handed.pop(key, None)
            return False
        if result.subject is None:
            return True
        previous = handed.get(key)
        if previous is not None and previous["subject"] == result.subject and now - previous["at"] < REVIEW_SECONDS:
            return False
        handed[key] = {"subject": result.subject, "at": now}
        return True

    def _offer_ready_intake(self, run: str, now: float) -> None:
        st = self.state
        if (ready := intake_status.ready_conditions(now)) is None:
            return
        added = set(ready).difference(st.intake_ready)
        st.intake_ready = ready
        if not added:
            return
        held = st.held_wake_items()
        st.pending = [item for item in st.pending if "intake_ready" not in item or item["id"] in held]
        st.pending.append({"id": f"intake-{run}", "intake_ready": len(ready)})

    def _offer_expiring(self, run: str, found: list[Expiring], now: float) -> None:
        """見込みは観測のたびに揺れて消えることがあるため、知らせた印は枠が解除されるまで残す。
        pyfltr: allow-comment(判断の理由)
        """
        told = {key: at for key, at in self.state.expiring_told.items() if at > now}
        added = []
        for row in found:
            key = f"{row['lane']} {row['engine']}"
            if key not in told or not same_window(told[key], row["resets_at"]):
                added.append(row)
                told[key] = row["resets_at"]
        self.state.expiring_told = told
        if added:
            self.state.pending.append({"id": f"expiring-{run}", "expiring": added})

    def _finish_command(self, key: str, result: CommandResult) -> None:
        st = self.state
        run = st.periodic_runs[key]
        if result.deferred:
            # 実施を記録すると、調べていない間に過ぎた期限が次の回の対象から外れる。 pyfltr: allow-comment(判断の理由)
            del st.periodic_runs[key]
            self._save()
            return
        self._record_command(key, run["at"])
        handed = self._hands_over(key, result, run["at"])
        if handed:
            item = self._queue_result(key, run["id"], result.text)
            if result.urgent:
                item["urgent"] = True
        if key == "queue":
            counts = result.queue_counts or {}
            actual, observed = counts.get("処理量"), counts.get("観測時刻")
            if actual is not None and observed is not None:
                st.last_throughput = {"count": actual, "at": observed}
            if handed:
                st.pending[-1].update(queue_counts=counts, previous=st.delivered_queue.get("queue"))
                if actual is None:
                    st.pending[-1]["last_throughput"] = st.last_throughput
            if result.neglect is not None:
                st.neglect = neglect.advance(st.neglect, result.neglect)
            self._offer_ready_intake(run["id"], run["at"])
            self._offer_expiring(run["id"], result.expiring or [], run["at"])
        del st.periodic_runs[key]
        self._save()
