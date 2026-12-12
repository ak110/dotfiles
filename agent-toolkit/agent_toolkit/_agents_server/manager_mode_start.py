from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from agent_toolkit._agents_server import manager_wait, tool_names
from agent_toolkit._agents_server.input_validation import validate_shell_request
from agent_toolkit._agents_server.launch_requests import shell_default_label
from agent_toolkit._agents_server.session_errors import confirm_before_creation
from agent_toolkit._agents_server.tool_descriptions import shell_prompt

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager_start import ManagerStart


class ManagerModeStart(manager_wait.ManagerWait):  # pylint: disable=too-many-ancestors  # 責務別のmixinへ分割したため。
    async def start_explore(
        self,
        prompt: str,
        cwd: str,
        *,
        label: str | None = None,
        model_type: str | None = None,
    ) -> dict[str, Any]:
        resolved_type = model_type or tool_names.START_MODE_MODEL_TYPES["explore"]
        return await cast("ManagerStart", self).start(
            resolved_type,
            prompt,
            cwd,
            launch_kind="explore",
            label=label,
        )

    async def start_shell(
        self,
        command: str,
        cwd: str,
        summary_policy: str,
        *,
        label: str | None = None,
        model_type: str | None = None,
    ) -> dict[str, Any]:
        with confirm_before_creation("start_inputs"):
            validate_shell_request(command, summary_policy)
            resolved_type = model_type or tool_names.START_MODE_MODEL_TYPES["shell"]
            prompt = shell_prompt(command, summary_policy)
            launch_label = label if label is not None else shell_default_label(command)
        return await cast("ManagerStart", self).start(
            resolved_type,
            prompt,
            cwd,
            launch_kind="shell",
            label=launch_label,
        )

    async def start_write(
        self,
        prompt: str,
        cwd: str,
        *,
        label: str | None = None,
        model_type: str | None = None,
    ) -> dict[str, Any]:
        resolved_type = model_type or tool_names.START_MODE_MODEL_TYPES["write"]
        return await cast("ManagerStart", self).start(
            resolved_type,
            prompt,
            cwd,
            launch_kind="write",
            label=label,
        )
