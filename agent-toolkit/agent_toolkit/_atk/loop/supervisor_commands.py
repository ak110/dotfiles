from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import glatasks_request, merge_wait, neglect, periodic
from agent_toolkit._atk.loop.supervisor_records import CommandResult, CommandState, Operations, PendingItem, State
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets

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
        st = self.state
        for key in list(st.periodic_runs):
            self._collect_command(key, now)
        self._take_glatasks_request()
        waiting = {item["periodic"] for item in st.pending if "periodic" in item}
        done = self._periodic_done()
        merge_due = (
            merge_wait.overdue(st.merge_wait, now) is not None
            and st.drain is None
            and not (self.directory / "stop.json").exists()
        )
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
        if merge_due and "queue" not in due:
            due.append("queue")
        for key in due:
            merge_check_only = key == "queue" and merge_due and key in waiting
            if key not in st.periodic_runs and (key not in waiting or merge_check_only):
                self._start_command(
                    key, now, done.get(key, st.periodic_origin or now), lost=False, merge_check_only=merge_check_only
                )

    def _take_glatasks_request(self) -> None:
        st, key = self.state, glatasks_request.JOB
        if key in st.periodic_runs or (request := glatasks_request.read(self.directory)) is None:
            return
        if st.drain is None:
            waiting = next((item for item in st.pending if item.get("periodic") == key), None)
            if waiting is None:
                self._record_command(key, request.at)
                waiting = self._queue_result(key, f"{key}-request-{int(request.at)}", request.text)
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

    def _start_command(self, key: str, now: float, since: float, *, lost: bool, merge_check_only: bool = False) -> None:
        ident = f"{key}-{int(now)}"
        self.state.periodic_runs[key] = {"id": ident, "at": now, "since": since, "lost": lost}
        if merge_check_only:
            self.state.periodic_runs[key]["merge_check_only"] = True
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
                self._start_command(key, now, run["since"], lost=True, merge_check_only=run.get("merge_check_only", False))
                return
            result = CommandResult(True, "コマンドが結果を残さずに2回続けて終わった。")
        elif result is CommandState.RUNNING:
            if now - run["at"] < COMMAND_TIMEOUT_SECONDS:
                return
            self.ops.stop_command(run["id"])
            result = CommandResult(True, f"コマンドが{int(COMMAND_TIMEOUT_SECONDS // 60)}分で終わらず打ち切った。")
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

    def _finish_command(self, key: str, result: CommandResult) -> None:
        st = self.state
        run = st.periodic_runs[key]
        merge_check_only = run.get("merge_check_only", False)
        if not merge_check_only:
            self._record_command(key, run["at"])
        handed = not merge_check_only and self._hands_over(key, result, run["at"])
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
            st.merge_wait = (
                merge_wait.failed(st.merge_wait)
                if result.merge_wait is None
                else merge_wait.advance(st.merge_wait, result.merge_wait)
            )
            if st.merge_wait is not None and (notice := merge_wait.notice(st.merge_wait)) is not None:
                ident = f"merge-wait-{run['id']}"
                body = self.directory / "events" / f"{ident}.md"
                body.parent.mkdir(exist_ok=True)
                atomic_write(body, notice)
                st.pending.append({"id": ident, "body": str(body), "urgent": True, "merge_wait": True})
                if result.queue_counts is not None:
                    st.pending[-1].update(queue_counts=result.queue_counts, previous=st.delivered_queue.get("merge_wait"))
        del st.periodic_runs[key]
        self._save()
