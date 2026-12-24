import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
import session_evidence_candidates_wi as candidates_wi
import session_evidence_execution as execution
import session_evidence_extract_commands as extract_commands
import session_evidence_stats as stats
import wi_stage_costs_records as stage_records
from agent_toolkit._common.session_record_data import _Record
from agent_toolkit._testing.session_evidence_support import claude_call
from agent_toolkit._testing.shell_forms import DATA, EXECUTED


def _processed_wis(command: str) -> set[str]:
    entry = claude_call("2026-12-24T00:00:00Z", "call", "Bash", {"command": command})
    record = _Record(1, json.dumps(entry), entry)
    return candidates_wi._processed_wi_filenames(cast(Any, [SimpleNamespace(records=[record])]))


_CHECKS: dict[str, tuple[str, Callable[[str], object]]] = {
    "processing": ("jq . /cache/atk-output-x/output.txt", execution.processes_output),
    "self": ("python3 /p/session_review_evidence.py --warn", extract_commands._runs_self_script),
    "processed-wi": ("atk wi adopt 20261030-120000-001.md", _processed_wis),
    "displayed-document": (
        "cat .claude/skills/a/SKILL.md",
        lambda command: stats._displayed_norm_documents("Bash", {"command": command}, command),
    ),
    "document-read": ("cat docs/a.md", lambda command: "docs/a.md" in stage_records._read_paths(command)),
}


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", EXECUTED)
def test_every_aggregation_finds_the_executed_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert check(form.replace("CHANGE", target))


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", DATA)
def test_no_aggregation_reads_text_as_a_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert not check(form.replace("CHANGE", target))
