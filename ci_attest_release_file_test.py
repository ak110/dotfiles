import hashlib
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from _test_helpers import REPO_ROOT, load_workflow, workflow_jobs, workflow_mapping, workflow_steps

_ACTION = "./.github/actions/attest-release-file"
_SIGNER = "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6"
_LAUNCHER_PUBLICATION = (
    "github.event_name == 'push' && "
    "(startsWith(github.ref, 'refs/heads/release/') || "
    "(github.ref == 'refs/heads/develop' && needs.common-ci-owner.outputs.launcher_release == 'true'))"
)
_OK = "success() && !cancelled()"
_CONDITIONS = {
    _OK: None,
    _OK + " && steps.attest.outcome == 'failure'": ("attest", "failure"),
    _OK + " && steps.retry-delay.outcome == 'success'": ("retry-delay", "success"),
}


def _allows(step: dict[str, object], status: str, outcomes: dict[str, str], *, publication: bool = True) -> bool:
    condition = step.get("if")
    if condition == _LAUNCHER_PUBLICATION:
        return status == "success" and publication
    if condition is None:
        return status == "success"
    required = _CONDITIONS[str(condition)]
    return status == "success" and (required is None or outcomes.get(required[0]) == required[1])


def _bash(step: dict[str, object], folder: Path, **environment: str) -> str:
    assert step["shell"] == "bash"
    result = subprocess.run(
        ["bash", "-c", str(step["run"])],
        cwd=folder,
        env={**os.environ, **environment},
        capture_output=True,
        check=False,
        timeout=10,
    )
    return "success" if result.returncode == 0 else "failure"


def _run_attestation(
    steps: list[dict[str, object]], folder: Path, asset: Path, source_sha: str, injected: dict[str, str]
) -> tuple[str, list[tuple[str, str, str, str, str]]]:
    status = "success"
    results: dict[str, str] = {}
    attempts: list[tuple[str, str, str, str, str]] = []
    for step in steps:
        name = str(step["id"])
        if not _allows(step, status, results):
            results[name] = "skipped"
            continue
        if step.get("uses") == _SIGNER:
            path = workflow_mapping(step["with"])["subject-path"]
            assert path == "${{ inputs.subject-path }}"
            outcome = injected.get(name, "success")
            if outcome != "skipped":
                attempts.append(
                    (name, str(step["uses"]), source_sha, asset.name, hashlib.sha256(asset.read_bytes()).hexdigest())
                )
        elif name == "subject":
            assert step["env"] == {"SUBJECT_PATH": "${{ inputs.subject-path }}"}
            outcome = _bash(step, folder, SUBJECT_PATH=asset.name)
        elif name == "retry-delay":
            assert step["run"] == "sleep 5"
            outcome = injected.get(name, "success")
        else:
            assert name == "verify"
            assert step["env"] == {
                "ATTEST_OUTCOME": "${{ steps.attest.outcome }}",
                "RETRY_OUTCOME": "${{ steps.attest-retry.outcome }}",
            }
            outcome = _bash(
                step,
                folder,
                ATTEST_OUTCOME=results.get("attest", "skipped"),
                RETRY_OUTCOME=results.get("attest-retry", "skipped"),
            )
        results[name] = outcome
        if outcome == "cancelled" or (outcome == "failure" and step.get("continue-on-error") != "true"):
            status = outcome
    return status, attempts


@pytest.mark.parametrize("job_name", ["atk-launcher-build", "statusline-build"])
@pytest.mark.parametrize("runner", ["ubuntu-latest", "windows-latest"])
@pytest.mark.parametrize(
    ("case", "calls", "final_status", "published"),
    [
        ("first-succeeds", 1, "success", True),
        ("recover", 2, "success", True),
        ("both-fail", 2, "failure", False),
        ("retry-skipped", 1, "failure", False),
        ("missing", 0, "failure", False),
        ("empty", 0, "failure", False),
        ("build-failed", 0, "failure", False),
        ("ineligible", 0, "success", False),
        ("first-cancelled", 1, "cancelled", False),
        ("delay-cancelled", 1, "cancelled", False),
        ("delay-failed", 1, "failure", False),
        ("retry-cancelled", 2, "cancelled", False),
    ],
)
def test_release_file_upload_requires_a_successful_attestation(
    tmp_path: Path, job_name: str, runner: str, case: str, calls: int, final_status: str, *, published: bool
) -> None:
    job = workflow_mapping(workflow_jobs(load_workflow())[job_name])
    steps = workflow_steps(job)
    matrix = workflow_mapping(workflow_mapping(job["strategy"])["matrix"])["include"]
    assert isinstance(matrix, list)
    config = next(row for row in map(workflow_mapping, matrix) if row["os"] == runner)
    launcher = job_name == "atk-launcher-build"
    if launcher:
        asset_name = f"atk-launcher-{config['target']}" + (".exe" if runner == "windows-latest" else "")
        assert job["if"] == f"needs.common-ci-owner.outputs.rust == 'true' || ({_LAUNCHER_PUBLICATION})"
    else:
        asset_name = str(config["asset"])
        assert job["if"] == "needs.common-ci-owner.outputs.statusline_release == 'true'"
    caller = next(step for step in steps if step.get("uses") == _ACTION)
    upload = steps[-1]
    expected = _LAUNCHER_PUBLICATION if launcher else None
    path_expression = "${{ env.ASSET }}" if launcher else "${{ matrix.asset }}"
    assert steps[-2] == caller and str(upload["uses"]).startswith("actions/upload-artifact@")
    assert steps[0]["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    assert job["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
        "artifact-metadata": "write",
    }
    assert caller.get("if") == upload.get("if") == expected
    assert caller.get("continue-on-error") is None and upload.get("continue-on-error") is None
    assert workflow_mapping(caller["with"])["subject-path"] == workflow_mapping(upload["with"])["path"] == path_expression
    action_path = REPO_ROOT / _ACTION / "action.yml"
    action = yaml.load(action_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert action["runs"]["using"] == "composite"
    inner = workflow_steps(action["runs"])
    assert [step["id"] for step in inner] == ["subject", "attest", "retry-delay", "attest-retry", "verify"]
    assert [step["id"] for step in inner if "continue-on-error" in step] == ["attest"]

    source_sha = "a" * 40
    asset = tmp_path / asset_name
    payload = b"fixed release file"
    digest = hashlib.sha256(payload).hexdigest()
    if case != "missing":
        asset.write_bytes(b"" if case == "empty" else payload)
    injected = {
        "recover": {"attest": "failure"},
        "both-fail": {"attest": "failure", "attest-retry": "failure"},
        "retry-skipped": {"attest": "failure", "attest-retry": "skipped"},
        "first-cancelled": {"attest": "cancelled"},
        "delay-cancelled": {"attest": "failure", "retry-delay": "cancelled"},
        "delay-failed": {"attest": "failure", "retry-delay": "failure"},
        "retry-cancelled": {"attest": "failure", "attest-retry": "cancelled"},
    }.get(case, {})
    status = "failure" if case == "build-failed" else "success"
    attempts = []
    eligible = case != "ineligible"
    job_ran = eligible or launcher
    if job_ran and _allows(caller, status, {}, publication=eligible):
        status, attempts = _run_attestation(inner, tmp_path, asset, source_sha, injected)
    assert len(attempts) == calls
    assert all(row[1:] == (_SIGNER, source_sha, asset_name, digest) for row in attempts)
    assert status == final_status
    assert (job_ran and _allows(upload, status, {}, publication=eligible)) is published
    if published:
        assert asset.read_bytes() == payload
