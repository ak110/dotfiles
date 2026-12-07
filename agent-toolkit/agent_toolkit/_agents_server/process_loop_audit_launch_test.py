"""スーパーバイザーが監査役の起動に渡す引数が、agents_serverの`start`の検査を通ること。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

from agent_toolkit._agents_server import launch_requests
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import FakeOps


def test_audit_arguments_pass_the_start_checks_of_the_audit_role(tmp_path: pathlib.Path) -> None:
    supervisor = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))
    arguments = supervisor._audit_arguments()  # noqa: SLF001  # pylint: disable=protected-access
    inputs = {key: arguments[key] for key in ("subagent_md_path", "extra_params", "whole_contract_path")}
    launch_requests.validate_start_inputs(arguments["mode"], **inputs)
    launch_requests.validate_start_label(arguments["label"])
    model_type, prompt, _kind, _handoff = launch_requests.task_document_request(
        arguments["subagent_md_path"], arguments["extra_params"], whole_contract_path=arguments["whole_contract_path"]
    )
    assert model_type == "chores", "監査役は工程別設定のchoresの候補で起動する"
    assert "process-loop-audit.subagent.md" in prompt
    assert str(tmp_path / "supervisor") in prompt
