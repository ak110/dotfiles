from typing import Any

import psutil
import pytest

from agent_toolkit._atk import run_skill_batch
from agent_toolkit._common import automated_prompt, process_identity
from agent_toolkit._testing.process_observation import ObservedProcess


@pytest.mark.parametrize("route", ["identity", "legacy-argv", "legacy-claude-argv", "goal-argv", "resume-argv"])
@pytest.mark.parametrize("observation", ["running", "zombie", "dead", "pid-reused", "access-denied"])
def test_batch_live_checks_process_state_on_both_routes(monkeypatch, tmp_path, route, observation):
    manifest: dict[str, Any] = {"manifest_path": str(tmp_path / "batch-1.json"), "run_id": "batch-1", "processes": []}
    argument = f'<atk-auto source="run-skill" kind="goal">\n目的\n</atk-auto>\nbatch manifest: {manifest["manifest_path"]}'
    if route == "legacy-claude-argv":
        argument = "/goal " + argument
    if route in {"goal-argv", "resume-argv"}:
        argument = automated_prompt.wrap(
            "目的を確認する",
            source=automated_prompt.SOURCE_RUN_SKILL,
            kind=automated_prompt.KIND_GOAL if route == "goal-argv" else automated_prompt.KIND_USAGE_LIMIT_RESUME,
            batch_run_id="batch-1",
        )
    process = ObservedProcess(state=observation, arguments=("codex", argument))
    current = ObservedProcess(pid=2147483001)
    monkeypatch.setattr(process_identity, "start_id", lambda process, **kwargs: f"test:{process.create_time()}")
    monkeypatch.setattr(psutil, "Process", lambda pid=None, **_kwargs: current if pid is None else process)
    if route != "identity":
        monkeypatch.setattr(psutil, "process_iter", lambda **_kwargs: iter([process]))
    else:
        monkeypatch.setattr(psutil, "process_iter", lambda **_kwargs: pytest.fail("全プロセスを列挙した"))
    if route == "identity":
        manifest["processes"] = [{"pid": process.pid, "create_time": 42.0, "start_id": "test:42.0"}]
    expected = observation == "running" or route == "identity" and observation == "access-denied"

    if route != "identity" and observation == "pid-reused":
        expected = True
    assert run_skill_batch.execution_live(manifest) is expected


@pytest.mark.parametrize("form", ["other-run", "shell-source", "extra-after-envelope", "legacy-shell-source"])
def test_unrecorded_batch_does_not_claim_unrelated_arguments(monkeypatch, tmp_path, form):
    manifest = {"manifest_path": str(tmp_path / "batch-1.json"), "run_id": "batch-1", "processes": []}
    prompt = automated_prompt.wrap(
        "目的を確認する",
        source=automated_prompt.SOURCE_RUN_SKILL,
        kind=automated_prompt.KIND_GOAL,
        batch_run_id="batch-10" if form == "other-run" else "batch-1",
    )
    if form == "shell-source":
        prompt = f"echo {prompt!r}"
    elif form == "extra-after-envelope":
        prompt += "\n別の本文"
    if form == "legacy-shell-source":
        prompt = f"cat <<'TEXT'\nbatch manifest: {manifest['manifest_path']}\nTEXT"
    observer = ObservedProcess(arguments=("bash", "-c", prompt))
    monkeypatch.setattr(psutil, "Process", lambda: ObservedProcess(pid=2147483001))
    monkeypatch.setattr(psutil, "process_iter", lambda: iter([observer]))
    assert not run_skill_batch.execution_live(manifest)
