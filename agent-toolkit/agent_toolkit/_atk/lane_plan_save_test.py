import hashlib
import json
import os
import pathlib
import sys

import pytest

from agent_toolkit._atk import plans_save_evidence
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import _create, _invoke

_NAME = "23-1023_process-wi.md"
_RELATIVE = pathlib.Path("2026/10") / _NAME


def _working_plan(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    root.mkdir(parents=True)
    main = root / _NAME
    main.write_text("# 計画\n", encoding="utf-8")
    review = main.with_suffix(".exec-review.tsv")
    review.write_text("付属記録\n", encoding="utf-8")
    main.with_suffix(".created.json").write_text('{"date":"2026-10-23"}', encoding="utf-8")
    return main, review


@pytest.mark.parametrize(
    "remote_state", ["synced", "local", "different", "unreachable", "legacy", "synced_crlf", "interrupted", "edited"]
)
def test_lane_integrate_recovers_plan_save_without_rewriting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remote_state: str,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), commit_message="private-notes初期状態"
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    source, sidecar = _working_plan(config / "plans")
    if remote_state == "synced_crlf":
        git_repository.run_git(notes, "config", "core.autocrlf", "true")
        source.write_bytes(b"# plan\r\n")
        sidecar.write_bytes("付属記録\r\n".encode())
    interrupted = remote_state in {"interrupted", "edited"}
    if interrupted:
        injection = tmp_path / "failure"
        injection.mkdir()
        (injection / "sitecustomize.py").write_text(
            "import os\n"
            "if os.environ.get('AGENT_TOOLKIT_PLAN_SAVE_EVIDENCE'):\n"
            "    from agent_toolkit._atk import plans_storage\n"
            "    def interrupted(*args, **kwargs):\n"
            "        os._exit(71)\n"
            "    plans_storage.remove_finalized_working_bundle = interrupted\n",
            encoding="utf-8",
        )
        python_path = os.environ.get("PYTHONPATH")
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(injection), python_path])))
    original = source.read_bytes(), sidecar.read_bytes()
    sync_key = hashlib.sha256(os.fsencode(notes.resolve())).hexdigest()
    previous_sync = state_paths.state_dir() / "wi-sync" / f"{sync_key}.json"
    previous_sync.parent.mkdir(parents=True, exist_ok=True)
    previous_sync.write_text('{"state":"failed","reason":"試験の同期警告"}', encoding="utf-8")

    checked = tmp_path / "verified"
    verification = [
        sys.executable,
        "-c",
        "import pathlib,sys; pathlib.Path(sys.argv[1]).open('x').close()",
        str(checked),
    ]
    worktree = pathlib.Path(record["worktree"])
    (worktree / "change").touch()
    head = git_repository.commit_all(worktree, "レーンの成果")
    manifest = tmp_path / "integration.json"
    argv = [sys.executable, "-m", "agent_toolkit.atk", "wi-processing-lists", "commit", str(source), "--skip-push"]
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": _NAME, "commands": [argv]}],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [verification],
            }
        ),
        encoding="utf-8",
    )
    args = _integration_args(record, repo, manifest, head)

    code, result, stderr = _invoke(capsys, *args)

    save_key = f"plans:{_NAME}:0"
    assert (code, result["phase"], result["failed_step"]) == (2, "git-integrated", save_key), stderr
    assert result["results"][save_key]["child_exit_code"] == (71 if interrupted else 3), pathlib.Path(
        result["results"][save_key]["stderr_path"]
    ).read_bytes()
    assert checked.exists()
    assert source.exists() == sidecar.exists() == interrupted
    save_commit = git_repository.git_output(notes, "rev-parse", "HEAD")
    record_path = pathlib.Path(record["record_path"])
    marker = git_repository.git_output(repo, "rev-parse", "HEAD")
    saved_sidecar = (notes / "plans" / _RELATIVE).with_suffix(".exec-review.tsv")
    assert saved_sidecar.read_text(encoding="utf-8") == "付属記録\n"

    if remote_state == "different":
        saved_sidecar.write_text("異なる付属記録\n", encoding="utf-8")
        save_commit = git_repository.commit_all(notes, "付属記録だけを変更")
    if remote_state in {"synced", "different", "legacy", "synced_crlf", "interrupted", "edited"}:
        git_repository.run_git(notes, "push", "origin", "main")
    if remote_state == "edited":
        sidecar.write_text("中断後の別の作業\n", encoding="utf-8")
    if remote_state == "unreachable":
        git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "unreachable"))
    if remote_state == "legacy":
        stored = json.loads(record_path.read_text(encoding="utf-8"))
        attempts = stored["integration"].pop("plan_saves", {})
        if attempts:
            pathlib.Path(attempts[save_key]["evidence"]).unlink()
        record_path.write_text(json.dumps(stored), encoding="utf-8")

    code, result, stderr = _invoke(capsys, *args)

    if remote_state in {"synced", "synced_crlf", "interrupted"}:
        assert (code, result["phase"]) == (0, "finalized"), stderr
    else:
        assert (code, result["phase"], result["failed_step"]) == (2, "git-integrated", save_key), stderr
        assert {
            "local": "atk wi commitで同期",
            "different": "付属記録が異なります",
            "unreachable": "保存の存否を確定できません",
            "legacy": "保存の存否を確定できません",
            "edited": "残っている作業ファイルが保存時と異なる",
        }[remote_state] in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == marker
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == save_commit
    assert checked.exists()
    if remote_state == "edited":
        assert source.read_bytes() == original[0]
        assert sidecar.read_text(encoding="utf-8") == "中断後の別の作業\n"
    else:
        assert not source.exists() and not sidecar.exists() and not source.with_suffix(".created.json").exists()


def test_only_unchanged_working_bundle_can_retry_an_uncommitted_save(tmp_path: pathlib.Path) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), commit_message="初期状態"
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    source, sidecar = _working_plan(tmp_path / "work")
    receipt = tmp_path / "receipt.json"
    plans_save_evidence.record(receipt, notes, "plans", _RELATIVE, (source, sidecar), (source, sidecar))

    assert plans_save_evidence.status(receipt, source)[0] == "absent"

    sidecar.write_text("途中変更\n", encoding="utf-8")
    assert plans_save_evidence.status(receipt, source)[0] == "different"
    source.unlink()
    assert plans_save_evidence.status(receipt, source)[0] == "unknown"
