from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import process_loop_log
from agent_toolkit._common import process_tree, status_reader

STATUS_INTERVAL_SECONDS = 15
BLOCKED_SECONDS = 600
_METADATA_SOURCE = "agent-toolkit.process-loop"


def _lane_count(root: str) -> int | None:
    snapshot = status_reader.load_root(root)
    lanes = lane_records.list_resources()
    if snapshot.failures or lanes["errors"]:
        return None
    worktrees = {entry["record"].get("worktree") for entry in lanes["records"] if entry["record"].get("ready")}
    return len(
        {
            entry.get("cwd")
            for entry in snapshot.sessions.values()
            if entry.get("status") == "running" and entry.get("cwd") in worktrees
        }
    )


class HerdrWatch:
    def __init__(self, executable: str, pane: str, env: dict[str, str]) -> None:
        self.executable = executable
        self.pane = pane
        self.env = env
        self.blocked_since: float | None = None
        self.state_change_seq: int | None = None
        self.notified = False
        self.server_checked = False
        self.metadata_ready = False
        self.failed = False

    @classmethod
    def detect(cls, env: dict[str, str]) -> HerdrWatch | None:
        if env.get("HERDR_ENV") != "1" or not (pane := env.get("HERDR_PANE_ID")) or pane.startswith("-"):
            return None
        executable = shutil.which("herdr", path=env.get("PATH"))
        return cls(executable, pane, dict(env)) if executable is not None else None

    def _call(self, *args: str) -> dict[str, Any]:
        result = process_tree.run_with_timeout(
            [self.executable, *args],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=2,
            check=False,
        )
        if args[:2] == ("pane", "report-metadata") and result.returncode == 0:
            return {}
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Herdrの応答が辞書ではない")
        if result.returncode != 0:
            if args[:2] == ("agent", "get") and payload.get("error", {}).get("code") == "agent_not_found":
                return {}
            raise ValueError("Herdrが操作を完了できない")
        return payload

    def observe(self, now: float, root: str, *, refresh_metadata: bool) -> None:
        if self.failed:
            return
        try:
            if not self.server_checked:
                if self._call("status", "--json").get("server", {}).get("running") is not True:
                    raise ValueError("Herdrサーバーは稼働していない")
                self.server_checked = True
            if refresh_metadata or not self.metadata_ready:
                count = _lane_count(root)
                self._call(
                    "pane",
                    "report-metadata",
                    self.pane,
                    "--source",
                    _METADATA_SOURCE,
                    "--token",
                    "atk_process=巡回",
                    "--token",
                    f"atk_lanes={count if count is not None else '未確認'}",
                    "--ttl-ms",
                    "120000",
                )
                self.metadata_ready = True
            agent = self._call("agent", "get", self.pane).get("result", {}).get("agent", {})
            seq = agent.get("state_change_seq")
            if type(seq) is not int:
                seq = None
            if agent.get("agent_status") != "blocked":
                self.blocked_since = None
                self.notified = False
            elif self.blocked_since is None or seq != self.state_change_seq:
                self.blocked_since = now
                self.notified = False
            elif now - self.blocked_since >= BLOCKED_SECONDS and not self.notified:
                self._call(
                    "notification",
                    "show",
                    "巡回の統括が入力を待っています",
                    "--body",
                    f"ペイン {self.pane} を開いて承認または質問の画面を確認してください。",
                )
                self.notified = True
            self.state_change_seq = seq
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
            self.failed = True
            process_loop_log.append("herdr_observation_failed", session_id=root, error=type(error).__name__)
