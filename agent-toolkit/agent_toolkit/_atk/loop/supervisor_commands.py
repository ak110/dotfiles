"""期日の定期の仕事のうち、コマンドで進めるものの起動・回収・実施の記録。  pyfltr: allow-comment

点検は子の起動と結果の読み取りだけを行い、終わりを待たない。
子はスーパーバイザーの起動し直し（`execv`）の後も動き続けるので、記録した実行から結果を受け取る。
"""

from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import merge_wait, periodic
from agent_toolkit._atk.loop.supervisor_records import CommandResult, CommandState, Operations, State
from agent_toolkit._common.atomic_file import atomic_write

COMMAND_TIMEOUT_SECONDS = 1500.0
"""コマンドの仕事1回の上限。次の期日（最短30分）より前に打ち切って失敗を届ける。  pyfltr: allow-comment"""


class Commands:
    """コマンドの仕事の進行。`Supervisor`が継承する。  pyfltr: allow-comment"""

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
        """終わったコマンドの結果を受け取り、期日の来た仕事のコマンドを起動する。  pyfltr: allow-comment

        前の結果が届いていない仕事は、届くまで次を動かさない（同じ仕事の項目を溜めないため）。
        """
        st = self.state
        for key in list(st.periodic_runs):
            self._collect_command(key, now)
        waiting = {item["periodic"] for item in st.pending if "periodic" in item}
        done = self._periodic_done()
        for due in periodic.due_jobs(done, {}, st.periodic_origin, (), now):
            key = due.job.key
            if due.job.command and key not in st.periodic_runs and key not in waiting:
                self._start_command(key, now, done.get(key, st.periodic_origin or now), lost=False)

    def _start_command(self, key: str, now: float, since: float, *, lost: bool) -> None:
        ident = f"{key}-{int(now)}"
        # 起動の直後に落ちても、起動し直した後に結果を受け取れるよう先に記録する。  # pyfltr: allow-comment
        self.state.periodic_runs[key] = {"id": ident, "at": now, "since": since, "lost": lost}
        self._save()
        try:
            self.ops.start_command(ident, key, since)
        except OSError as error:
            self._finish_command(key, CommandResult(True, f"コマンドを起動できない: {error}"))

    def _collect_command(self, key: str, now: float) -> None:
        run = self.state.periodic_runs[key]
        result = self.ops.command_result(run["id"])
        if result is CommandState.LOST:
            # 実行中のホストかサービスの停止で消えた分は1回だけやり直し、続けて消えたら失敗として渡す。  # pyfltr: allow-comment
            if not run["lost"]:
                self._start_command(key, now, run["since"], lost=True)
                return
            result = CommandResult(True, "コマンドが結果を残さずに2回続けて終わった。")
        elif result is CommandState.RUNNING:
            if now - run["at"] < COMMAND_TIMEOUT_SECONDS:
                return
            self.ops.stop_command(run["id"])
            result = CommandResult(True, f"コマンドが{int(COMMAND_TIMEOUT_SECONDS // 60)}分で終わらず打ち切った。")
        assert isinstance(result, CommandResult)
        self._finish_command(key, result)

    def _finish_command(self, key: str, result: CommandResult) -> None:
        """実施を記録してから、渡す結果を項目にする。途中で落ちても、同じ実行から同じ項目を作り直す。  pyfltr: allow-comment"""
        st = self.state
        run = st.periodic_runs[key]
        self._record_command(key, run["at"])
        if result.handoff:
            ident = f"periodic-{run['id']}"
            body = self.directory / "events" / f"{ident}.md"
            body.parent.mkdir(exist_ok=True)
            atomic_write(body, result.text)
            st.pending.append({"id": ident, "periodic": key, "body": str(body)} | ({"urgent": True} if result.urgent else {}))
        if key == "queue":
            st.merge_wait = (
                None
                if result.merge_wait is None
                else merge_wait.advance(st.merge_wait, result.merge_wait, max_gap=2 * periodic.INTERVAL_SECONDS)
            )
            if st.merge_wait is not None and (notice := merge_wait.notice(st.merge_wait)) is not None:
                ident = f"merge-wait-{run['id']}"
                body = self.directory / "events" / f"{ident}.md"
                body.parent.mkdir(exist_ok=True)
                atomic_write(body, notice)
                st.pending.append({"id": ident, "body": str(body), "urgent": True})
        del st.periodic_runs[key]
        self._save()
