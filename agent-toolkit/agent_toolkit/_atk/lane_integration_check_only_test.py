from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest
import yaml

from agent_toolkit._atk import lane_integration_steps
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke

_WI = "20261023-000000-001.md"


def _prepare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, pathlib.Path]:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    return repo, record, pathlib.Path(record["worktree"]), _write_empty_finalization_manifest(tmp_path)


def _write_wis(manifest: pathlib.Path, rows: list[dict[str, Any]]) -> None:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["wis"] = rows
    manifest.write_text(json.dumps(data), encoding="utf-8")


def _commit(worktree: pathlib.Path, message: str) -> str:
    (worktree / "feature").write_text(message + "\n", encoding="utf-8")
    return git_repository.commit_all(worktree, message)


def _check(
    capsys: pytest.CaptureFixture[str], record: dict[str, Any], repo: pathlib.Path, manifest: pathlib.Path, head: str
) -> tuple[int, dict[str, Any], str]:
    return _invoke(capsys, *_integration_args(record, repo, manifest, head), "--check-only")


def _unchanged(repo: pathlib.Path, record: dict[str, Any], before: tuple[str, str]) -> None:
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(saved.get("integration"))) == before


@pytest.mark.parametrize(
    ("rows", "trailer", "expected"),
    [
        pytest.param([], True, "manifestのWI集合が選定の今回のレーン集合と一致しない", id="wi-set-mismatch"),
        pytest.param(
            [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI]]}], False, "WI: trailerが無い", id="missing-trailer"
        ),
        *(
            pytest.param(
                [{"name": _WI, "commands": [argv]}],
                True,
                f"{_WI}の`atk wi {argv[argv.index('wi') + 1]}`が引数の誤りで拒否される: {reason}",
                id=case,
            )
            for case, argv, reason in [
                ("no-target", ["atk", "wi", "adopt"], "対象のFILENAME、または--allを指定してください。"),
                ("yes-without-all", ["atk", "wi", "reject", _WI, "--yes"], "--yesは--allとともに指定してください。"),
                (
                    "skip-pull-without-all",
                    ["python", "-m", "agent_toolkit.atk", "wi", "adopt", _WI, "--skip-pull"],
                    "--skip-pullは--allとともに指定してください。",
                ),
                (
                    "filter-without-all",
                    ["atk", "wi", "reject", _WI, "--type", "awi"],
                    "--type・--status・--answered・--sourceは--allとともに指定してください。",
                ),
                ("unknown-option", ["atk", "wi", "adopt", _WI, "--bogus"], "解釈できない引数: --bogus"),
                (
                    "invalid-choice",
                    ["atk", "wi", "adopt", _WI, "--type", "zzz"],
                    "argument --type: invalid choice: 'zzz'",
                ),
            ]
        ),
    ],
)
def test_check_only_rejects_like_integrate_without_changing_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[dict[str, Any]],
    trailer: bool,
    expected: str,
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    _write_wis(manifest, rows)
    head = _commit(worktree, f"実装\n\nWI: {_WI}" if trailer else "対応付けの無い実装")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))

    rc, _, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 2 and expected in stderr
    _unchanged(repo, record, before)
    rc, _, integrate_stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 2 and expected in integrate_stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before[0]


def test_check_only_passes_and_integrate_accepts_same_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI]]}])
    (worktree / "pyproject.toml").write_text(
        '[tool.agent-toolkit.lane-integration]\nverification = ["python", "check.py"]\n', encoding="utf-8"
    )
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    target = git_repository.git_output(repo, "rev-parse", "HEAD")
    before = (target, json.dumps(record.get("integration")))

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0, stderr
    assert result["passed"] and result["adoptions"] == [_WI] and result["target_contained"]
    assert result["project_verification"] == [["python", "check.py", target]]
    _unchanged(repo, record, before)

    run = lane_integration_steps.integration_command

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    monkeypatch.setattr(lane_integration_steps, "project_verification", lambda *_: [])
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 0 and result["phase"] == "finalized", stderr


def test_check_only_and_integrate_accept_transition_with_finalization_references(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    note = tmp_path / "note.md"
    note.write_text("統合 {{integrated_head_short}}、{{completed_at}}、{{lane_seconds}}秒\n", encoding="utf-8")
    adopt = ["atk", "wi", "adopt", _WI, "--commit", "{{integrated_head_short}}", f"--note-file={{{{expand-file:{note}}}}}"]
    _write_wis(manifest, [{"name": _WI, "commands": [adopt]}])
    head = _commit(worktree, f"実装\n\nWI: {_WI}")

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0 and result["passed"], stderr
    run = lane_integration_steps.integration_command
    finalized: list[list[str]] = []

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            finalized.append(args[3])
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    monkeypatch.setattr(lane_integration_steps, "project_verification", lambda *_: [])
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 0 and result["phase"] == "finalized", stderr
    assert finalized and not any("{{" in value for value in finalized[0])


@pytest.mark.parametrize("joined", [True, False], ids=["note-equals", "note-separate"])
def test_note_with_expanded_file_reference_is_rejected_before_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], joined: bool
) -> None:
    """`--note`へ`{{expand-file:…}}`を置くと、展開先のパスがメモになるため統合前に拒否する。  pyfltr: allow-comment"""
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    note = tmp_path / "note.md"
    note.write_text("採用の根拠\n", encoding="utf-8")
    reference = f"{{{{expand-file:{note}}}}}"
    option = [f"--note={reference}"] if joined else ["--note", reference]
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI, *option]]}])
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))
    expected = f"{_WI}の`atk wi adopt`が--noteに{{{{expand-file:…}}}}を渡している"

    rc, _, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 2 and expected in stderr and "--note-file={{expand-file:<絶対パス>}}" in stderr, stderr
    _unchanged(repo, record, before)
    rc, _, integrate_stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 2 and expected in integrate_stderr
    _unchanged(repo, record, before)


def test_check_only_reports_target_not_contained(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    # pyfltr: allow-comment `commands: []`の行のtrailerは延期の再開記録を求めるため、統合先の包含だけを見る試験では付けない。
    head = _commit(worktree, "実装")
    (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の前進")

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0, stderr
    assert not result["target_contained"] and result["project_verification"] == []


@pytest.mark.parametrize(
    ("verification", "advanced", "warned"),
    [([], True, True), ([[sys.executable, "-c", ""]], True, False), ([], False, False)],
    ids=["empty", "specified", "target-contained"],
)
def test_check_only_tells_the_rejection_that_only_run_verification_adds(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verification: list[list[str]],
    advanced: bool,
    warned: bool,
) -> None:
    """単独の事前検査は合格のまま、`--run-verification`を付けた時だけ拒否される入力を知らせる。  pyfltr: allow-comment

    2026-12-22、事前検査を`--check-only`だけで通した担当が、本実行の`--run-verification`で拒否されてやり直した。
    """
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "verification": verification}), encoding="utf-8")
    head = _commit(worktree, "実装")
    if advanced:
        (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
        git_repository.commit_all(repo, "統合先の前進")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(_saved_integration(record)))
    expected = "merge後の検証argvがmanifestに無い"

    rc, result, stderr = _check(capsys, record, repo, manifest, head)
    assert rc == 0 and result["passed"], stderr
    assert ("run_verification_rejection" in result) == warned
    assert (expected in result["next_action"]) == warned
    _unchanged_saved(repo, record, before)

    rc, result, stderr = _check_with(capsys, record, repo, manifest, head, "--run-verification")
    assert (rc == 2 and expected in stderr) if warned else (rc == 0 and result["passed"]), stderr
    _unchanged_saved(repo, record, before)


def test_note_file_with_unfilled_reference_is_rejected_before_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    note = tmp_path / "note.md"
    note.write_text("統合 {{integrated_head_short}}\n", encoding="utf-8")
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI, f"--note-file={note}"]]}])
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))
    expected = f"{_WI}の`atk wi adopt`がメモの内容で拒否される"

    rc, _, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 2 and expected in stderr and "1行目の{{integrated_head_short}}" in stderr, stderr
    _unchanged(repo, record, before)
    rc, _, integrate_stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 2 and expected in integrate_stderr
    _unchanged(repo, record, before)


def test_note_file_with_quoted_reference_passes_check_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    note = tmp_path / "note.md"
    note.write_text("`{{integrated_head_short}}`の置き換えを直した。integrated_head_shortは確定値になる。\n", encoding="utf-8")
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI, "--note-file", str(note)]]}])
    head = _commit(worktree, f"実装\n\nWI: {_WI}")

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0 and result["passed"], stderr


def test_next_integration_after_finalized_rejects_missing_merge_verification_before_saving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """最終化済みの統合を持つレーンの次の統合も、mergeが要れば空の`verification`を事前検査と本実行の両方で拒否する。

    拒否は統合状態を保存する前に起き、manifestを直した同じコマンドは`--restart-review`なしで進む。

    pyfltr: allow-comment
    """
    repo, record, worktree, with_verification = _prepare(tmp_path, monkeypatch, capsys)
    without_verification = tmp_path / "without-verification.json"
    data = json.loads(with_verification.read_text(encoding="utf-8"))
    without_verification.write_text(json.dumps({key: value for key, value in data.items() if key != "verification"}))
    first = _commit(worktree, "1回目の成果")
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, without_verification, first))
    assert rc == 0 and result["phase"] == "finalized", stderr
    # 次の統合は当回の処置分だけを載せる。前回に処置済みのWIを重ねる入力は別の理由で拒否される。  pyfltr: allow-comment
    for manifest in (with_verification, without_verification):
        manifest.write_text(json.dumps({**json.loads(manifest.read_text(encoding="utf-8")), "processed_wis": []}))
    second = _commit(worktree, "2回目の成果")
    (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の前進")
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(_saved_integration(record)))
    expected = "merge後の検証argvがmanifestに無い"

    rc, _, stderr = _check_with(capsys, record, repo, without_verification, second, "--run-verification")
    assert rc == 2 and expected in stderr, stderr
    _unchanged_saved(repo, record, before)
    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, without_verification, second), "--run-verification")
    assert rc == 2 and expected in stderr, stderr
    _unchanged_saved(repo, record, before)

    rc, result, stderr = _check_with(capsys, record, repo, with_verification, second, "--run-verification")
    assert rc == 0 and result["passed"], stderr
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, with_verification, second), "--run-verification")
    assert rc == 0 and result["phase"] == "finalized", stderr


def _check_with(
    capsys: pytest.CaptureFixture[str],
    record: dict[str, Any],
    repo: pathlib.Path,
    manifest: pathlib.Path,
    head: str,
    *options: str,
) -> tuple[int, dict[str, Any], str]:
    return _invoke(capsys, *_integration_args(record, repo, manifest, head), "--check-only", *options)


def _saved_integration(record: dict[str, Any]) -> Any:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8")).get("integration")


def _unchanged_saved(repo: pathlib.Path, record: dict[str, Any], before: tuple[str, str]) -> None:
    assert (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(_saved_integration(record))) == before


def test_explicit_saved_plan_requires_local_commit(tmp_path, monkeypatch, capsys) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="WIを保存")
    plan = notes / "plans" / "2026" / "10" / "23-0000_計画.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# 計画\n", encoding="utf-8")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["plans"] = [{"name": plan.name, "commands": [], "saved": str(plan)}]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    head = _commit(worktree, "feat: 実装")
    before = git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration"))
    for args in ((), ("--check-only",)):
        rc, _, error = _invoke(capsys, *_integration_args(record, repo, manifest, head), *args)
        assert rc == 2 and "ローカルcommit" in error
        _unchanged(repo, record, before)
    git_repository.commit_all(notes, "計画を保存")
    assert _check(capsys, record, repo, manifest, head)[0] == 0


def test_local_saved_plan_accepts_clean_crlf_checkout(tmp_path, monkeypatch, capsys) -> None:
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="WIを保存")
    git_repository.run_git(notes, "config", "core.autocrlf", "true")
    relative = pathlib.Path("plans/2026/10/23-0000_計画.md")
    plan = notes / relative
    plan.parent.mkdir(parents=True)
    plan.write_bytes(b"# plan\r\n")
    git_repository.commit_all(notes, "計画を保存")
    assert git_repository.git_output(notes, "status", "--porcelain") == ""
    assert plan.read_bytes() == b"# plan\r\n"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["plans"] = [{"name": plan.name, "commands": [], "saved": str(plan)}]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    head = _commit(worktree, "feat: 実装")
    code, _, error = _check(capsys, record, repo, manifest, head)
    assert code == 0, error
    plan.write_bytes(b"# changed\r\n")
    code, _, error = _check(capsys, record, repo, manifest, head)
    assert code == 2 and "ローカルcommit" in error


@pytest.mark.parametrize("form", ["absolute", "filename", "dated"])
def test_plan_path_checked_before_git_and_valid_input_finalizes(tmp_path, monkeypatch, capsys, form: str) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="最終化前")
    root = tmp_path / "claude" / "plans"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root.parent))
    name = "23-0000_計画.md"
    plan = (root / "2026" / "10" if form == "dated" else root) / name
    invalid = root / "group" / "23-0001_複製.md"
    for path in (plan, invalid):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# 計画\n", encoding="utf-8")
        path.with_suffix(".exec-review.tsv").write_text("付属物\n", encoding="utf-8")
    (root / name).with_suffix(".created.json").write_text('{"date":"2026-10-23"}', encoding="utf-8")
    files = [plan, invalid, plan.with_suffix(".exec-review.tsv"), invalid.with_suffix(".exec-review.tsv"), selected]
    contents = [path.read_bytes() for path in files]
    tracking = wi_entry_files.entry_path(notes, _WI, state="processing")
    wi = tracking.read_bytes()
    manifest = tmp_path / "integration.json"
    head = _commit(pathlib.Path(record["worktree"]), f"実装\n\nWI: {_WI}")
    prefix = [sys.executable, "-m", "agent_toolkit.atk"]
    initial = str(invalid if form == "absolute" else invalid.relative_to(root))
    save = [*prefix, "plans", "commit"]
    if form == "dated":
        save.extend(["--skip-push", "--", initial])
    else:
        save.extend(["--skip-push", initial])
    adopt = [*prefix, "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"]
    data = {"plans": [{"name": name, "commands": [save]}], "wis": [{"name": _WI, "commands": [adopt]}]}
    manifest.write_text(json.dumps(data), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
    target_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    notes_before = git_repository.git_output(notes, "rev-parse", "HEAD")
    record_path = pathlib.Path(record["record_path"])
    record_before = record_path.read_bytes()
    check, _, check_error = _invoke(capsys, *args, "--check-only")
    execute, _, execute_error = _invoke(capsys, *args)
    assert (check, execute) == (2, 2)
    assert check_error == execute_error and f"plans:{name}:0" in execute_error
    assert repr(initial) in execute_error and "作業先直下" in execute_error
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_before
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_before
    assert [path.read_bytes() for path in files] == contents
    assert tracking.read_bytes() == wi and record_path.read_bytes() == record_before

    save[-1] = name if form == "filename" else str(plan)
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert _check(capsys, record, repo, manifest, head)[0] == 0
    code, result, stderr = _invoke(capsys, *args)
    assert (code, result.get("phase")) == (0, "finalized"), stderr
    saved = notes / "plans" / "2026" / "10" / name
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert git_repository.git_output(notes, "rev-parse", "HEAD") != notes_before
    assert saved.read_bytes() == contents[0]
    assert saved.with_suffix(".exec-review.tsv").read_bytes() == contents[2]
    assert not plan.exists()
    assert wi_entry_files.entry_path(notes, _WI, state="adopted").is_file()


_DEFERRED = "20261023-000000-002.md"
_OUTSIDE = "20261023-000000-003.md"


def _merge_group_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, outside: bool
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, str]:
    """通常adoptと延期adoptの組を1レーンに置き、outsideでは組の1件をレーン外に残す。  pyfltr: allow-comment"""
    repo, record, worktree, manifest = _prepare(tmp_path, monkeypatch, capsys)
    selected = tmp_path / "selection.yaml"
    notes = tmp_path / "notes"
    document = yaml.safe_load(selected.read_text(encoding="utf-8"))
    document["追加WI"] = [_DEFERRED]
    document["選定"].append(dict(document["選定"][0], WI=_DEFERRED))
    selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    original = wi_entry_files.entry_path(notes, _WI, state="processing").read_text(encoding="utf-8")
    grouped = original.replace("target_repo:", "merge_branch: handoff/group\ntarget_repo:", 1)
    for name in (_WI, _DEFERRED, *([_OUTSIDE] if outside else [])):
        wi_entry_files.entry_path(notes, name, state="processing").write_text(grouped, encoding="utf-8")
    _write_wis(manifest, [{"name": _WI, "commands": [["atk", "wi", "adopt", _WI]]}, {"name": _DEFERRED, "commands": []}])
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "processed_wis": [_WI, _DEFERRED]}), encoding="utf-8")
    head = _commit(worktree, f"実装\n\nWI: {_WI}")
    return repo, record, manifest, head


def test_mixed_deferred_and_adopted_merge_group_integrates_without_workaround(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, manifest, head = _merge_group_lane(tmp_path, monkeypatch, capsys, outside=False)
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))

    rc, result, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 0, stderr
    assert result["adoptions"] == [_WI]
    _unchanged(repo, record, before)
    run = lane_integration_steps.integration_command

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    monkeypatch.setattr(lane_integration_steps, "project_verification", lambda *_: [])
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 0 and result["phase"] == "finalized", stderr


def test_merge_group_member_outside_lane_is_rejected_by_check_only_and_integrate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, manifest, head = _merge_group_lane(tmp_path, monkeypatch, capsys, outside=True)
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))
    expected = f"同じmerge_branchの未終了のWIが不足（handoff/group: {_OUTSIDE}）"

    rc, _, stderr = _check(capsys, record, repo, manifest, head)

    assert rc == 2 and expected in stderr
    _unchanged(repo, record, before)
    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert rc == 2 and expected in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before[0]


def _without_manifest(record: dict[str, Any], repo: pathlib.Path, *head: str) -> tuple[str, ...]:
    target = ("--target-worktree", str(repo), "--target-branch", "main")
    return ("integrate", "--record", record["record_path"], *target, *head)


def test_omitted_manifest_adopts_the_allocation_and_resumes_with_the_saved_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree, _manifest = _prepare(tmp_path, monkeypatch, capsys)
    before = (git_repository.git_output(repo, "rev-parse", "HEAD"), json.dumps(record.get("integration")))
    _commit(worktree, "対応付けの無い実装")

    rc, _, stderr = _invoke(capsys, *_without_manifest(record, repo), "--check-only")

    assert rc == 2 and "WI: trailerが無い" in stderr
    git_repository.git_output(worktree, "commit", "--amend", "-m", f"実装\n\nWI: {_WI}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    rc, result, stderr = _invoke(capsys, *_without_manifest(record, repo), "--check-only")
    assert rc == 0 and result["adoptions"] == [_WI], stderr
    rc, _, stderr = _invoke(capsys, *_without_manifest(record, repo))
    assert rc == 2 and "--reviewed-head" in stderr
    rc, _, stderr = _invoke(capsys, *_without_manifest(record, repo, "--reviewed-head", head), "--amend-finalization")
    assert rc == 2 and "--manifest" in stderr
    _unchanged(repo, record, before)

    run = lane_integration_steps.integration_command
    finalized: list[list[str]] = []

    def finalization(*args: Any, **kwargs: Any) -> None:
        if not args[2].startswith("wis:"):
            run(*args, **kwargs)
            return
        finalized.append(args[3])
        if len(finalized) == 1:
            raise ValueError("最初の記録の失敗")

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    monkeypatch.setattr(lane_integration_steps, "project_verification", lambda *_: [])
    integrate = _without_manifest(record, repo, "--reviewed-head", head)
    rc, _, stderr = _invoke(capsys, *integrate)
    assert rc != 0 and "最初の記録の失敗" in stderr
    rc, result, stderr = _invoke(capsys, *integrate)
    assert rc == 0 and result["phase"] == "finalized", stderr
    assert finalized[0][:4] == ["atk", "wi", "adopt", _WI] and finalized[1] == finalized[0]
    assert f"--note=実行レビューを通した変更を{head[:7]}" in finalized[0][4]


@pytest.mark.parametrize("recorded", ["observation", "partial"])
def test_omitted_manifest_is_rejected_for_partly_integrated_wi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], recorded: str
) -> None:
    repo, record, worktree, _manifest = _prepare(tmp_path, monkeypatch, capsys)
    _commit(worktree, f"実装\n\nWI: {_WI}")
    entry = wi_entry_files.entry_path(tmp_path / "notes", _WI, state="processing")
    text = entry.read_text(encoding="utf-8")
    text = wi_entry_files.with_observation(text) if recorded == "observation" else f"{text}\n{partial_record.body('a' * 40)}"
    entry.write_text(text, encoding="utf-8")

    rc, _, stderr = _invoke(capsys, *_without_manifest(record, repo), "--check-only")

    assert rc == 2 and "反映後の観測か途中成果の記録を持つWIがある" in stderr


@pytest.mark.parametrize("phase", ["prepared", "merging", "verified"])
def test_omitted_manifest_keeps_the_unfinished_wi_of_the_interrupted_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    repo, record, worktree, _manifest = _prepare(tmp_path, monkeypatch, capsys)
    reviewed = _commit(worktree, f"途中成果\n\nWI: {_WI}")
    row = {"name": _WI, "commands": [], "partial_continue": True}
    saved = {"reviewed_head": reviewed, "manifest": {"plans": [], "wis": [row], "processed_wis": []}}
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["integration"] = {"phase": phase, "input": saved, "input_digest": "", "old_head": reviewed}
    path.write_text(json.dumps(stored), encoding="utf-8")
    (worktree / "resolved").write_text("競合の解消\n", encoding="utf-8")
    git_repository.commit_all(worktree, "競合を解消する")

    rc, result, stderr = _invoke(capsys, *_without_manifest(record, repo), "--restart-review", "--check-only")

    assert rc == 0 and result["adoptions"] == [], stderr
