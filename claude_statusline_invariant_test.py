"""statusline（`rust/claude-statusline/`）が他の領域と共有する契約の一致を検証する。

- agent-toolkitが読む古い状態ファイルの版・期限・キー・状態ディレクトリの構成が、
  Rust側のテストも読むfixture`rust/claude-statusline/testdata/agents_server_state.json`と一致する
- `release-statusline.yaml`が公開する配布物の名前が、`pytools/_internal/setup_statusline_binary.py`の取得する名前と一致する
pyfltr: allow-comment
"""

import json
import pathlib
import shlex

import pytest
import yaml
from agent_toolkit._agents_server import context_usage, shared_layout, shared_roots, state
from agent_toolkit._common import status_reader
from agent_toolkit._testing import legacy_status_files

from pytools._internal import setup_statusline_binary

_ROOT = pathlib.Path(__file__).resolve().parent
_STATE_CONTRACT = _ROOT / "rust" / "claude-statusline" / "testdata" / "agents_server_state.json"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yaml"
_RELEASE_WORKFLOW = _ROOT / ".github" / "workflows" / "release-statusline.yaml"


@pytest.mark.asyncio
async def test_status_file_matches_state_fixture(tmp_path: pathlib.Path) -> None:
    """古い状態ファイルの版・期限・キーが、statuslineと共有するfixtureと一致する。  pyfltr: allow-comment"""
    contract = json.loads(_STATE_CONTRACT.read_text(encoding="utf-8"))
    example = contract["example"]["sessions"][0]
    session = state.SessionState(example["session_id"], str(tmp_path))
    session.engine = example["engine"]
    session.model = example["model"]
    session.effort = example["effort"]
    session.fast_mode = example["fast_mode"]
    session.model_type = example["model_type"]
    session.label = example["label"]
    session.announced = True
    context_usage.record_context_usage(session, example["context_tokens"], example["context_window"])
    writer = legacy_status_files.StatusFile(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", "host-session"),
        state_root=tmp_path,
    )

    writer.flush()
    written = json.loads(writer.path.read_text(encoding="utf-8"))

    assert written["version"] == contract["version"]
    assert contract["heartbeat_expiry_seconds"] == status_reader.HEARTBEAT_EXPIRY_SECONDS
    assert sorted(written) == sorted(contract["state_file_keys"])
    assert sorted(written["sessions"][0]) == sorted(contract["session_keys"])


def test_state_directory_layout_matches_state_fixture() -> None:
    contract = json.loads(_STATE_CONTRACT.read_text(encoding="utf-8"))
    directory = shared_layout.status_directory("root-1")
    expected = [("root-1" if part == "<root_session_id>" else part) for part in contract["state_directory"]]

    assert list(directory.parts[-len(expected) :]) == expected


def test_release_asset_names_match_setup_statusline_binary() -> None:
    workflow = yaml.safe_load(_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    expected = {setup_statusline_binary.ASSET_NAME_POSIX, setup_statusline_binary.ASSET_NAME_WINDOWS}

    ci = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    built = {entry["asset"] for entry in ci["jobs"]["statusline-build"]["strategy"]["matrix"]["include"]}
    published = {
        token.removeprefix("assets/")
        for step in workflow["jobs"]["release"]["steps"]
        for line in str(step.get("run", "")).splitlines()
        for token in shlex.split(line.rstrip("\\"))
        if token.startswith("assets/")
    }

    assert built == expected
    assert published == expected


def test_statusline_release_consumes_attested_artifacts_from_triggering_ci() -> None:
    ci = yaml.safe_load(_CI_WORKFLOW.read_text(encoding="utf-8"))
    build = ci["jobs"]["statusline-build"]
    assert build["needs"] == "common-ci-owner"
    assert build["if"] == "needs.common-ci-owner.outputs.statusline_release == 'true'"
    assert build["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert build["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
        "artifact-metadata": "write",
    }
    attest, upload = build["steps"][-2:]
    assert attest["uses"] == "./.github/actions/attest-release-file"
    assert "if" not in attest and "continue-on-error" not in attest
    assert attest["with"]["subject-path"] == upload["with"]["path"] == "${{ matrix.asset }}"
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["name"] == "statusline-release-${{ matrix.asset }}"
    assert upload["with"]["overwrite"] is True

    workflow = yaml.safe_load(_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    release = workflow["jobs"]["release"]
    assert release["steps"][0]["with"]["ref"] == "${{ needs.gate.outputs.head_sha }}"
    download = next(step["with"] for step in release["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download["run-id"] == "${{ github.event.workflow_run.id }}"
    assert download["github-token"] == "${{ github.token }}"
    assert download["pattern"] == "statusline-release-*"
    assert download["merge-multiple"] is True
    assert release["permissions"] == {"actions": "read", "contents": "write"}
    # masterを追跡するホストは公開済みの配布物を名指しで取得するため、公開後に置き換えない。  pyfltr: allow-comment
    assert "--clobber" not in release["steps"][-1]["run"]
    assert workflow[True]["workflow_run"]["branches"] == ["release/**"]
