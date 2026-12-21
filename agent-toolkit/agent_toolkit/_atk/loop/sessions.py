"""担当とオーケストレーターのturnの終了をagents_serverの待機記録へ案内させる`atk agents wait`の子。  pyfltr: allow-comment

スーパーバイザーはオーケストレーターがいる間`atk agents wait`を子として動かし続け、
案内された終了を待機記録から読む（読み位置はスーパーバイザーの`state.json`）。
agents_serverの状態はオーケストレーターを起こすきっかけで、完了の根拠にはしない（完了はレーンの報告とGitの事実で判定する）。
"""

from __future__ import annotations

import contextlib
import pathlib
import subprocess
import time

from agent_toolkit._atk.loop import children
from agent_toolkit._common import process_tree
from agent_toolkit._common.diagnostic_redaction import redact_secrets

_RETRY_SECONDS = 30.0
_WAIT = ("agents", "wait")
UNKNOWN = "unknown session"
ABSENT = 10
"""`atk agents wait`が待機対象を0件と判定した時の終了コード（`WaitExit.ABSENT`）。  pyfltr: allow-comment"""
_ABSENT_MARK = "待機対象の登録が0件"


class Waiter:
    """担当がいる間だけ`atk agents wait`を動かす。終了したら待機記録に新しい行がありうる。  pyfltr: allow-comment

    `status_host`を渡すと、agents_serverの状態の書込主体を`<status_host>.json`にして待つ（既定は`root.json`）。
    `retry_absent`が偽なら、0件の終了（`ABSENT`）に再起動の待ちを掛けない。起動するかを呼び出し側が材料の変化で決める時に使う。
    """

    def __init__(self, log: pathlib.Path, *, status_host: str | None = None, retry_absent: bool = True) -> None:
        self.log = log
        self.status_host = status_host
        self.retry_absent = retry_absent
        self.process: subprocess.Popen[bytes] | None = None
        self.not_before = 0.0
        self._reported_absent: str | None = None

    def busy(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def exit_code(self) -> int | None:
        """終わったがまだ回収していない子の終了コード。子が無いか動いていればNone。  pyfltr: allow-comment"""
        return None if self.process is None else self.process.poll()

    def poll(self, session_id: str, wanted: bool) -> bool:
        if self.process is not None and self.process.poll() is None:
            return False
        finished = self.process is not None
        if finished and self.process is not None:
            if self.process.returncode not in (0, 3) and (self.retry_absent or self.process.returncode != ABSENT):
                self.not_before = time.time() + _RETRY_SECONDS
            if self.process.returncode == ABSENT:
                self._report_absent()
            elif self.process.returncode < 0:
                self._report_crash(self.process.returncode)
        self.process = None
        if wanted and time.time() >= self.not_before:
            self._start(session_id)
        return finished

    def _start(self, session_id: str) -> None:
        try:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            stream = self.log.open("wb")
        except OSError as error:
            self._retry_after_launch_failure("待機用ログを用意", error)
            return
        with stream:
            argv = children.argv(_WAIT)
            env = children.environment(session_id, status_host=self.status_host)
            try:
                self.process = subprocess.Popen(
                    argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
            except OSError as error:
                self._retry_after_launch_failure("子を起動", error)

    def _retry_after_launch_failure(self, operation: str, error: OSError) -> None:
        self.not_before = time.time() + _RETRY_SECONDS
        detail = " ".join(redact_secrets(error.strerror or str(error)).splitlines())
        code = f"[Errno {error.errno}] " if error.errno is not None else ""
        print(f"ERROR process-loop: atk agents waitの{operation}できなかった: {code}{detail}", flush=True)

    def _report_absent(self) -> None:
        """0件と判定した理由と判定値をjournald（標準出力）へ1行で残す。前回と同じ行なら出さない。  pyfltr: allow-comment

        `wait.log`は子を起動するたびに上書きされるため、判定した時の状態を後から確かめられるよう別に残す。
        """
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        line = next((row.strip() for row in text.splitlines() if _ABSENT_MARK in row), None)
        if line is None or line == self._reported_absent:
            return
        self._reported_absent = line
        print(
            f"atk agents waitの子が待機対象を0件と判定した（書込主体の指定 {self.status_host or 'なし'}）: {line}", flush=True
        )

    def _report_crash(self, returncode: int) -> None:
        with contextlib.suppress(OSError):
            children.report_crash(_WAIT, returncode, self.log.read_text(encoding="utf-8", errors="replace"))

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            process_tree.stop_owned_process(self.process, context="atk agents waitの子")
