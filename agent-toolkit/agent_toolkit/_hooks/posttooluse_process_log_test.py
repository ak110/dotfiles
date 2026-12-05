# pylint: disable=protected-access
"""posttooluse_process_logの契約テスト。"""

import pathlib

from agent_toolkit._testing.posttooluse_support import _run


class TestAgentsServerProcessLoopLog:
    def _run_session(
        self,
        tmp_path: pathlib.Path,
        *,
        model_type: str,
        observe_tool: str = "kill",
        final_status: str = "completed",
        enable_env: bool = True,
        expected_session_id: str | None = None,
    ) -> str:
        xdg_state_home = tmp_path / "xdg-state"
        extra_env = {
            "XDG_STATE_HOME": str(xdg_state_home),
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1" if enable_env else "",
        }
        if expected_session_id is not None:
            extra_env["AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID"] = expected_session_id
        sid = "process-loop"
        remote_session_id = "thread-process-loop"
        _run(
            {
                "session_id": sid,
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__start_custom",
                "tool_input": {"prompt": "実装する", "model_type": model_type, "cwd": str(tmp_path)},
                "tool_response": {
                    "structuredContent": {
                        "session_id": remote_session_id,
                        "status": "running",
                    }
                },
            },
            state_dir=tmp_path,
            extra_env=extra_env,
        )
        _run(
            {
                "session_id": sid,
                "tool_name": f"mcp__plugin_agent-toolkit_agents_server__{observe_tool}",
                "tool_input": {"session_id": remote_session_id},
                "tool_response": {"structuredContent": {"session_id": remote_session_id, "status": final_status}},
            },
            state_dir=tmp_path,
            extra_env=extra_env,
        )
        log_path = xdg_state_home / "agent-toolkit" / "process-wi.log"
        return log_path.read_text(encoding="utf-8") if log_path.exists() else ""

    def test_terminal_status_logs_start_and_end(self, tmp_path: pathlib.Path) -> None:
        text = self._run_session(tmp_path, model_type="execute")
        assert "event=subagent_start" in text
        assert "event=subagent_end" in text
        assert text.count("type=execute") == 2

    def test_untracked_model_type_is_not_logged(self, tmp_path: pathlib.Path) -> None:
        assert self._run_session(tmp_path, model_type="chores_fast") == ""

    def test_running_status_does_not_log_end(self, tmp_path: pathlib.Path) -> None:
        text = self._run_session(tmp_path, model_type="execute", final_status="running")
        assert "event=subagent_start" in text
        assert "event=subagent_end" not in text

    def test_disabled_env_suppresses_logging(self, tmp_path: pathlib.Path) -> None:
        assert self._run_session(tmp_path, model_type="execute", enable_env=False) == ""

    def test_nested_session_id_suppresses_logging(self, tmp_path: pathlib.Path) -> None:
        assert self._run_session(tmp_path, model_type="execute", expected_session_id="parent") == ""

    def test_matching_session_id_logs(self, tmp_path: pathlib.Path) -> None:
        text = self._run_session(tmp_path, model_type="execute", expected_session_id="process-loop")
        assert "event=subagent_start" in text
        assert "event=subagent_end" in text
