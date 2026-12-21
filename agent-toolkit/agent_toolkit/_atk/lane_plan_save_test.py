import hashlib
import json
import os
import pathlib
import sys

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import (
    lane_integration_input,
    lane_integration_steps,
    lane_plan_selection,
    lane_records,
    plans_save_evidence,
    plans_storage,
)
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository, subprocess_diagnostics, wi_entry_files
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection, _plan_operation
from agent_toolkit._testing.lane_support import _create, _invoke

_NAME = "23-1023_process-wi.md"
_RELATIVE = pathlib.Path("2026/10") / _NAME
_WI = "20261023-000000-001.md"
_OTHER_WI = "20261023-000000-002.md"


def _working_plan(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    root.mkdir(parents=True)
    main = root / _NAME
    main.write_text("# 計画\n", encoding="utf-8")
    review = main.with_suffix(".exec-review.tsv")
    review.write_text("付属記録\n", encoding="utf-8")
    main.with_suffix(".created.json").write_text('{"date":"2026-10-23"}', encoding="utf-8")
    return main, review


def _operate_plan(capsys: pytest.CaptureFixture[str], *argv: object) -> None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi-processing-lists", *map(str, argv)])
    observed = capsys.readouterr()
    assert ended.value.code == 0, observed.err


@pytest.mark.parametrize(
    "case",
    [
        "cleaned",
        "dated-relative-cleaned",
        "same",
        "rejected",
        "working-diff",
        "resave-review",
        "resave-checked-out",
        "commands-saved-index",
        "saved-diff",
        "missing-proof",
        "other-transition",
        "previous-clean",
        "previous-diff",
        "previous-no-evidence",
        "same-adopt-commit",
        "same-reject-commit",
    ],
)
def test_next_partial_integration_reuses_only_proven_finalization(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    record_path = pathlib.Path(record["record_path"])
    record.update(selection_file=None, wis=[_WI, _OTHER_WI])
    record_path.write_text(json.dumps(record), encoding="utf-8")
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    wi_entry_files.entry_path(notes, _WI, state="processing")
    wi_entry_files.write_awi(notes, _OTHER_WI, state="processing", target_repo="github.com/test/repo")
    git_repository.commit_all(notes, "private-notes初期状態")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    working = config / "plans"
    if case == "dated-relative-cleaned":
        working /= _RELATIVE.parent
    source, sidecar = _working_plan(working)
    plan_input = _RELATIVE.as_posix() if case == "dated-relative-cleaned" else str(source)
    original = source.read_bytes(), sidecar.read_bytes()
    worktree = pathlib.Path(record["worktree"])
    prefix = [sys.executable, "-m", "agent_toolkit.atk"]
    transition = "reject" if case in {"rejected", "same-reject-commit"} else "adopt"
    decision = "rejected" if transition == "reject" else "adopted"
    previous_transition = [*prefix, "wi", transition, _WI, "--target-repo", str(repo), "--note=検収"]
    manifest = tmp_path / "integration.json"
    body = {
        "plans": [{"name": _NAME, "commands": [[*prefix, "wi-processing-lists", "commit", plan_input]]}],
        "wis": [{"name": _WI, "commands": [previous_transition]}, {"name": _OTHER_WI, "commands": []}],
        "processed_wis": [_WI],
    }
    manifest.write_text(json.dumps(body), encoding="utf-8")
    (worktree / "first").touch()
    first = git_repository.commit_all(worktree, f"最初の成果\n\nWI: {_WI}")
    if case in {"same-adopt-commit", "same-reject-commit"}:
        previous_transition.append(f"--commit={first}")
        manifest.write_text(json.dumps(body), encoding="utf-8")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, first))
    assert (code, result.get("phase")) == (0, "finalized"), (stderr, result)
    assert not source.exists() and not sidecar.exists()
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", first)
    assert f"state: {decision}" in wi_entry_files.entry_path(notes, _WI, state=decision).read_text(encoding="utf-8")

    if case.startswith("previous-"):
        stored = json.loads(record_path.read_text(encoding="utf-8"))
        finalized = stored.pop("integration")
        stored["previous_integration"] = {
            "phase": finalized["phase"],
            "integrated_head": finalized["integrated_head"],
            "results": {
                key: {field: raw for field, raw in item.items() if field != "wi_transition"}
                for key, item in finalized["results"].items()
            },
        }
        record_path.write_text(json.dumps(stored), encoding="utf-8")
        body["wis"][0]["commands"] = []
    if case == "resave-checked-out":
        _operate_plan(capsys, "checkout", notes / "plans" / _RELATIVE)
        sidecar.write_bytes(b"confirmed review after checkout\n")
    if case in {"same", "working-diff", "resave-review", "previous-diff", "previous-no-evidence"}:
        source.write_bytes(original[0])
        sidecar.write_bytes(original[1] if case == "same" else b"other review\n")
    saved_review = (notes / "plans" / _RELATIVE).with_suffix(".exec-review.tsv")
    original_saved = None
    if case == "commands-saved-index":
        original_saved = saved_review.read_bytes()
        git_repository.run_git(notes, "update-index", "--assume-unchanged", "--", saved_review.relative_to(notes).as_posix())
        saved_review.write_bytes(b"changed saved review\n")
    if case == "saved-diff":
        (notes / "plans" / _RELATIVE).with_suffix(".exec-review.tsv").write_text("変更\n", encoding="utf-8")
        git_repository.commit_all(notes, "保存後に変更")
    if case in {"missing-proof", "previous-no-evidence"}:
        pathlib.Path(result["plan_saves"][f"plans:{_NAME}:0"]["evidence"]).unlink()
    if case == "other-transition":
        body["wis"][0]["commands"] = [[*prefix, "wi", "reject", _WI, "--target-repo", str(repo), "--note=別の採否"]]

    body["processed_wis"] = [_OTHER_WI]
    body["wis"][1]["commands"] = [[*prefix, "wi", "reject", _OTHER_WI, "--target-repo", str(repo), "--note=検収"]]
    manifest.write_text(json.dumps(body), encoding="utf-8")
    (worktree / "second").touch()
    second = git_repository.commit_all(worktree, f"次の成果\n\nWI: {_OTHER_WI}")
    if case in {"same-adopt-commit", "same-reject-commit"}:
        previous_transition[previous_transition.index("--note=検収")] = "--note=前回とは異なる理由"
        manifest.write_text(json.dumps(body), encoding="utf-8")
    args = _integration_args(record, repo, manifest, second)
    notes_head = git_repository.git_output(notes, "rev-parse", "HEAD")
    registration = record_path.read_bytes()
    code, check, stderr = _invoke(capsys, *args, "--check-only")
    assert record_path.read_bytes() == registration
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == first
    if case == "commands-saved-index":
        assert code == 2 and "保存先の作業ツリー" in stderr, stderr
        failed_code, _, failure = _invoke(capsys, *args)
        assert failed_code == 2 and "保存先の作業ツリー" in failure, failure
        assert record_path.read_bytes() == registration
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == first
        assert original_saved is not None
        saved_review.write_bytes(original_saved)
        extra = saved_review.with_name(pathlib.Path(_NAME).stem + ".extra.tsv")
        extra.touch()
        wrong, _, _ = _invoke(capsys, *args, "--check-only")
        assert wrong == 2
        extra.unlink()
        unrelated = saved_review.with_name("another-plan.exec-review.tsv")
        residue = saved_review.with_name(pathlib.Path(_NAME).stem + ".tmp")
        unrelated.write_bytes(b"other plan")
        residue.write_bytes(b"temporary")
        code, check, stderr = _invoke(capsys, *args, "--check-only")
        assert (code, check.get("passed")) == (0, True), stderr
        code, result, stderr = _invoke(capsys, *args)
        assert (code, result.get("phase")) == (0, "finalized"), stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == second
        assert saved_review.read_bytes() == original_saved
        assert unrelated.read_bytes() == b"other plan" and residue.read_bytes() == b"temporary"
        return
    if case in {"resave-review", "resave-checked-out"}:
        assert code == 2, stderr
        assert sidecar.name in stderr, stderr
        assert "wi-processing-lists commit" in stderr and "saved" in stderr, stderr
        failed_code, _, failure = _invoke(capsys, *args)
        assert failed_code == 2 and sidecar.name in failure, failure
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == first
        saved = notes / "plans" / _RELATIVE
        archived = tmp_path / "preserved"
        archived.mkdir()
        if case == "resave-review":
            assert "退避" in stderr and "wi-processing-lists checkout" in stderr, stderr
            source.rename(archived / source.name)
            sidecar.rename(archived / sidecar.name)
            _operate_plan(capsys, "checkout", saved)
            assert source.read_bytes() == (archived / source.name).read_bytes()
            assert sidecar.read_bytes() != (archived / sidecar.name).read_bytes()
            sidecar.write_bytes((archived / sidecar.name).read_bytes())
        else:
            assert "取得済み" in stderr and "その取得先" in stderr
            (archived / sidecar.name).write_bytes(sidecar.read_bytes())
        _operate_plan(capsys, "commit", source)
        assert not source.exists() and not sidecar.exists()
        saved_review = saved.with_suffix(".exec-review.tsv")
        assert saved_review.read_bytes() == (archived / sidecar.name).read_bytes()
        body["plans"] = [{"name": _NAME, "commands": [], "saved": str(saved)}]
        manifest.write_text(json.dumps(body), encoding="utf-8")
        checked = saved_review.read_bytes()
        saved_review.write_text("別の未保存の変更", encoding="utf-8")
        wrong, _, _ = _invoke(capsys, *args, "--check-only")
        assert wrong == 2
        saved_review.write_bytes(checked)
        relative_review = saved_review.relative_to(notes).as_posix()
        git_repository.run_git(notes, "update-index", "--assume-unchanged", "--", relative_review)
        saved_review.write_bytes(b"working index shortcut\n")
        wrong, _, _ = _invoke(capsys, *args, "--check-only")
        assert wrong == 2
        saved_review.write_bytes(checked)
        git_repository.run_git(notes, "update-index", "--no-assume-unchanged", "--", relative_review)
        extra = saved.with_suffix(".extra.tsv")
        extra.touch()
        wrong, _, _ = _invoke(capsys, *args, "--check-only")
        assert wrong == 2
        extra.unlink()
        code, check, stderr = _invoke(capsys, *args, "--check-only")
        assert (code, check.get("passed")) == (0, True), stderr
        code, result, stderr = _invoke(capsys, *args)
        assert (code, result.get("phase")) == (0, "finalized"), stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == second
        assert saved_review.read_bytes() == (archived / sidecar.name).read_bytes()
        return
    if case in {
        "cleaned",
        "dated-relative-cleaned",
        "same",
        "rejected",
        "previous-clean",
        "same-adopt-commit",
        "same-reject-commit",
    }:
        assert (code, check.get("passed"), check.get("adoptions")) == (0, True, []), stderr
        assert source.exists() is (case == "same")
        code, result, stderr = _invoke(capsys, *args)
        assert (code, result.get("phase")) == (0, "finalized"), (stderr, result)
        assert not source.exists() and not sidecar.exists()
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == second
        assert git_repository.git_output(notes, "rev-list", "--count", f"{notes_head}..HEAD") == "1"
        previous_wi = wi_entry_files.entry_path(notes, _WI, state=decision).relative_to(notes)
        git_repository.run_git(notes, "diff", "--exit-code", notes_head, "HEAD", "--", previous_wi.as_posix())
        assert "state: rejected" in wi_entry_files.entry_path(notes, _OTHER_WI, state="rejected").read_text(encoding="utf-8")
    else:
        expected = {
            "working-diff": "残っている作業ファイルが保存時と異なる",
            "saved-diff": "書き換えずに保存先のファイルを、残っていれば作業側のファイルも保存時の証拠と照合",
            "missing-proof": "保存の存否を確定できません",
            "other-transition": "前回の採否と異なる",
            "previous-diff": "残っている作業ファイルが保存時と異なる",
            "previous-no-evidence": "保存の存否を確定できません",
        }[case]
        assert code == 2 and expected in stderr, stderr
        code, _result, stderr = _invoke(capsys, *args)
        assert code == 2 and expected in stderr, stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == first
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_head
        assert record_path.read_bytes() == registration


def test_retry_reports_failed_plan_command_before_evidence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    git_repository.commit_all(notes, "private-notes初期状態")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    source = config / "plans" / _NAME
    worktree = pathlib.Path(record["worktree"])
    manifest = tmp_path / "integration.json"
    argv = [sys.executable, "-m", "agent_toolkit.atk", "wi-processing-lists", "commit", str(source), "--skip-push"]
    manifest.write_text(
        json.dumps({"plans": [{"name": _NAME, "commands": [argv]}], "wis": [{"name": _WI, "commands": []}]}),
        encoding="utf-8",
    )
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    args = _integration_args(record, repo, manifest, head)
    code, result, stderr = _invoke(capsys, *args)
    key = f"plans:{_NAME}:0"
    assert (code, result.get("phase"), result.get("failed_step")) == (2, "git-integrated", key), stderr
    log = pathlib.Path(result["results"][key]["stderr_path"])
    assert "指定した作業中の計画バンドルが見つかりません" in log.read_text(encoding="utf-8")
    restored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert not pathlib.Path(restored["integration"]["plan_saves"][key]["evidence"]).exists()

    code, result, stderr = _invoke(capsys, *args)
    assert (code, result.get("phase"), result.get("failed_step")) == (2, "git-integrated", key), stderr
    assert "前回の保存コマンドが終了" in stderr and str(log) in stderr
    assert "commands: []とsaved:" in stderr
    assert "FileNotFoundError" not in stderr


@pytest.mark.parametrize(
    ("old_stderr_available", "form"),
    [
        pytest.param(True, "absolute", id="absolute"),
        pytest.param(True, "filename", id="filename"),
        pytest.param(True, "tilde", id="tilde"),
        pytest.param(True, "dated-relative", id="dated-relative"),
        pytest.param(False, "absolute", id="unknown"),
        pytest.param(False, "tilde", id="unknown-tilde"),
        pytest.param(False, "dated-relative", id="unknown-dated-relative"),
    ],
)
def test_amended_plan_saves_other_name_only_with_proven_rejection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    old_stderr_available: bool,
    form: str,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="最終化前")
    config = pathlib.Path.home() / "claude" if form == "tilde" else tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    original, original_review = _working_plan(config / "plans")
    invalid, invalid_review = _working_plan(config / "plans" / "subdir")
    renamed = original.with_name("23-1023_別名.md")
    directory = "plans"
    if form == "dated-relative":
        renamed = config / directory / "2026" / "10" / renamed.name
        renamed.parent.mkdir(parents=True)
    review = renamed.with_suffix(".exec-review.tsv")
    renamed.write_text("# 別名の計画\n", encoding="utf-8")
    review.write_text("別名の付属物\n", encoding="utf-8")
    renamed.with_suffix(".created.json").write_text('{"date":"2026-10-23"}', encoding="utf-8")
    expected = {path.name: path.read_bytes() for path in (renamed, review)}
    untouched = {path: path.read_bytes() for path in (original, original_review, invalid, invalid_review)}
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").touch()
    head = git_repository.commit_all(worktree, f"実装\n\nWI: {_WI}")
    prefix = [sys.executable, "-m", "agent_toolkit.atk"]
    old = [*prefix, "wi-processing-lists", "commit", str(invalid)]
    value = {
        "absolute": str(renamed),
        "filename": renamed.name,
        "tilde": f"~/claude/plans/{renamed.name}",
        "dated-relative": f"2026/10/{renamed.name}",
    }[form]
    new = [*prefix, "wi-processing-lists", "commit", value]
    adopt = [*prefix, "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"]
    body = {"plans": [{"name": _NAME, "commands": [old]}], "wis": [{"name": _WI, "commands": [adopt]}]}
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps(body), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
    key = f"plans:{_NAME}:0"
    # 旧版の事前検査だけを再現し、保存の子プロセスには現行と同じパス判定を通す。  # pyfltr: allow-comment
    with monkeypatch.context() as old_version:
        old_version.setattr(lane_integration_input, "check_initial_plan_paths", lambda *_args, **_kwargs: None)
        code, result, stderr = _invoke(capsys, *args)
    assert (code, result.get("phase"), result.get("failed_step")) == (2, "git-integrated", key), stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    failed_command = result["results"][key]
    assert failed_command["child_exit_code"] == 1
    assert "作業先直下" in pathlib.Path(failed_command["stderr_path"]).read_text(encoding="utf-8")
    if not old_stderr_available:
        pathlib.Path(failed_command["stderr_path"]).unlink()
    if form == "tilde":  # 計測の欄を持たない旧版の受領記録からも再開できる。  # pyfltr: allow-comment
        owner = pathlib.Path(record["record_path"])
        saved = json.loads(owner.read_text(encoding="utf-8"))
        for name in lane_records.RECEIPT_MEASUREMENTS:
            saved["integration"]["results"][key].pop(name, None)
        owner.write_text(json.dumps(saved), encoding="utf-8")

    body["plans"][0]["commands"] = [new]
    manifest.write_text(json.dumps(body), encoding="utf-8")
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    code, result, stderr = _invoke(capsys, *args, "--amend-finalization")
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert {path: path.read_bytes() for path in untouched} == untouched
    if not old_stderr_available:
        assert (code, result.get("phase"), result.get("failed_step")) == (2, "git-integrated", key), stderr
        assert "旧argvでの保存の存否を確定できない" in stderr
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
        assert wi_entry_files.entry_path(notes, _WI, state="processing").is_file()
        assert renamed.is_file() and review.is_file()
        return

    if code and (log := result.get("results", {}).get(key, {}).get("stderr_path")):
        pytest.fail(f"{stderr}\n{pathlib.Path(log).read_text(encoding='utf-8')}")
    assert (code, result.get("phase")) == (0, "finalized"), stderr
    state = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    attempt = state["plan_saves"][key]
    save = state["plan_save_checks"][key]
    assert attempt["argv"] == new and attempt["evidence"] == save["evidence"]
    assert attempt["previous_rejection"]["argv"] == old
    assert attempt["previous_rejection"]["result"]["record_path"] == failed_command["record_path"]
    assert not renamed.exists() and not review.exists()
    destination = pathlib.Path(save["destination"])
    assert destination == notes / directory / "2026" / "10" / renamed.name
    proof = json.loads(pathlib.Path(save["evidence"]).read_text(encoding="utf-8"))
    assert proof["commit"] and proof["relative"] == f"2026/10/{renamed.name}"
    for name, content in expected.items():
        assert (destination.parent / name).read_bytes() == content
        at_commit = git_repository.git_output(notes, "show", f"{proof['commit']}:{directory}/2026/10/{name}")
        assert at_commit == content.decode().rstrip("\r\n")
    assert wi_entry_files.entry_path(notes, _WI, state="adopted").is_file()
    after = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert int(git_repository.git_output(notes, "rev-list", "--count", f"{before}..{after}")) == 2

    code, result, stderr = _invoke(capsys, *args)
    assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == after


@pytest.mark.cpu_limit(3.0, reason="ローカルbare remoteに計画とWIを送る実統合を確かめる。")
def test_lane_integrate_finalizes_after_one_temporary_wi_push_rejection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    item = wi_entry_files.entry_path(notes, _WI, state="processing").relative_to(notes).as_posix()
    base = git_repository.commit_all(notes, "private-notes初期状態")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    source, _sidecar = _working_plan(config / "plans")
    rejections = reject_pushes(remote, "incorrect old value provided", only_if=(item, "state: adopted"))
    injection = tmp_path / "injection"
    injection.mkdir()
    waits = injection / "waits"
    (injection / "sitecustomize.py").write_text(
        "import types\n"
        "from agent_toolkit._atk import git_sync\n"
        "def _record(seconds):\n"
        f"    with open({str(waits)!r}, 'a', encoding='ascii') as file:\n"
        "        file.write(f'{seconds}\\n')\n"
        "git_sync.time = types.SimpleNamespace(sleep=_record)\n",
        encoding="utf-8",
    )
    python_path = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(injection), python_path])))
    worktree = pathlib.Path(record["worktree"])
    (worktree / "change").touch()
    head = git_repository.commit_all(worktree, f"レーンの成果\n\nWI: {_WI}")
    prefix = [sys.executable, "-m", "agent_toolkit.atk"]
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": _NAME, "commands": [[*prefix, "wi-processing-lists", "commit", str(source)]]}],
                "wis": [
                    {
                        "name": _WI,
                        # 採否は手元へ保存し、続くwi commitが送る。その送信が一時的な拒否から送り直す。  pyfltr: allow-comment
                        "commands": [
                            [*prefix, "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"],
                            [*prefix, "wi", "commit"],
                        ],
                    }
                ],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    assert (code, result.get("phase")) == (0, "finalized"), (stderr, result)
    assert rejections.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
    assert waits.read_text(encoding="ascii").split() == ["2.0"]
    parent = git_repository.git_output(remote, "rev-parse", "refs/heads/main^")
    assert git_repository.git_output(remote, "show", f"{parent}:plans/{_RELATIVE.as_posix()}") == "# 計画"
    assert "state: adopted" in git_repository.git_output(remote, "show", f"refs/heads/main:{item}")
    assert git_repository.git_output(remote, "rev-list", "--count", f"{base}..refs/heads/main") == "2"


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
    injection = tmp_path / "failure"
    injection.mkdir()
    # 中断はcommitの記録の直後に落とし、それ以外は保存を終えた後に非0で終わらせる。  # pyfltr: allow-comment
    failure = (
        "    from agent_toolkit._atk import plans_save_evidence\n"
        "    record_commit = plans_save_evidence.record_commit\n"
        "    def interrupted(*args, **kwargs):\n"
        "        record_commit(*args, **kwargs)\n"
        "        os._exit(71)\n"
        "    plans_save_evidence.record_commit = interrupted\n"
        if interrupted
        else "    from agent_toolkit._atk.wi import background_sync\n"
        "    finish_local_save = background_sync.finish_local_save\n"
        "    def failed(*args, **kwargs):\n"
        "        return finish_local_save(*args, **kwargs) or 3\n"
        "    background_sync.finish_local_save = failed\n"
    )
    (injection / "sitecustomize.py").write_text(
        "import os\nif os.environ.get('AGENT_TOOLKIT_PLAN_SAVE_EVIDENCE'):\n" + failure, encoding="utf-8"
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
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")

    code, result, stderr = _invoke(capsys, *args)

    save_key = f"plans:{_NAME}:0"
    assert (code, result["phase"], result["failed_step"]) == (2, "git-integrated", save_key), stderr
    assert result["results"][save_key]["child_exit_code"] == (71 if interrupted else 3), pathlib.Path(
        result["results"][save_key]["stderr_path"]
    ).read_bytes()
    assert checked.exists()
    assert source.exists() and sidecar.exists()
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
            "different": "計画または付属記録に差がある",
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
    elif code == 0:
        assert not source.exists() and not sidecar.exists() and not source.with_suffix(".created.json").exists()
    else:
        assert (source.read_bytes(), sidecar.read_bytes()) == original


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


@pytest.mark.parametrize(
    "scenario",
    [
        "ordinary",
        "transferred",
        "expired",
        "expired_after_save",
        "checked_out",
        "before_update",
        "before_cleanup",
        "after_partial_cleanup",
        "after_disposition",
    ],
)
@pytest.mark.cpu_limit(3.0, reason="実Gitの隔離環境で計画保存・選定の更新・中断からの再開を確かめる。")
def test_no_merge_retargets_saved_plan_before_working_cleanup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], scenario: str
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
    saved = notes / "plans" / _RELATIVE
    source.write_text(
        f"---\nlaunch_route: process-wi\ntarget_repo: {record['worktree']}\nrelated_wis:\n"
        f"  - {_WI}\n  - {_OTHER_WI}\n---\n\n# 計画\n",
        encoding="utf-8",
    )
    saved_inode = None
    if scenario == "checked_out":
        saved.parent.mkdir(parents=True)
        saved.write_bytes(source.read_bytes())
        saved.with_suffix(".exec-review.tsv").write_bytes(sidecar.read_bytes())
        source.unlink()
        sidecar.unlink()
        source.with_suffix(".created.json").unlink()
        git_repository.commit_all(notes, "取得する計画")
        git_repository.run_git(notes, "push", "origin", "main")
        saved_inode = saved.stat().st_ino
        checkout = subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-m", "agent_toolkit.atk", "plans", "checkout", str(saved)],
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert checkout.returncode == 0, checkout.stderr.decode("utf-8", errors="replace")
        assert os.fsencode(source) in checkout.stdout
        source.write_bytes(source.read_bytes() + b"\nupdated\n")
    os.utime(source, ns=(1_792_710_000_000_000_000, 1_792_710_000_000_000_000))
    source_stat = source.stat()
    original = source.read_bytes(), sidecar.read_bytes()
    doc = yaml.safe_load(selected.read_text(encoding="utf-8"))
    row = doc["選定"][0]
    if scenario == "transferred":
        row = {**row, "WI": _OTHER_WI, "レーン": "lane-02", "移管元レーン": ["lane-01"], "統合状態": "未統合"}
        doc["レーンの所要時間"].append({**doc["レーンの所要時間"][0], "レーン": "lane-02"})
        for item in [
            *({**doc["選定"][0], "WI": f"20261023-000001-{index:03}.md", "レーン": "lane-02"} for index in range(1, 10)),
            row,
        ]:
            wi = item["WI"]
            assert isinstance(wi, str)
            wi_entry_files.entry_path(notes, wi, state="processing").write_bytes(
                wi_entry_files.entry_path(notes, _WI, state="processing").read_bytes()
            )
            doc["選定"].append(item)
            doc["初回配分"]["候補WI"].append(wi)
            doc["初回配分"]["レーン割当"][wi] = item.get("移管元レーン", ["lane-02"])[0]
            doc["初回配分"]["不可分成分"].append({"WI": [wi], "結合条件": []})
    row["再開位置"] = f"`{source}` レビューを再開する"
    selected.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    worktree = pathlib.Path(record["worktree"])
    (worktree / "change").touch()
    head = git_repository.commit_all(worktree, f"検収済みの成果\n\nWI: {_WI}")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    (worktree / "next").touch()
    git_repository.commit_all(worktree, "次のWIの成果")
    manifest = tmp_path / "integration.json"
    disposition = tmp_path / "disposition"
    dispose_once = [
        sys.executable,
        "-c",
        "import pathlib,sys; pathlib.Path(sys.argv[1]).touch(exist_ok=False)",
        str(disposition),
    ]
    launcher = [sys.executable, "-m", "agent_toolkit.atk"]
    old_atk = tmp_path / "old" / "scripts" / "atk"
    if scenario in {"expired", "expired_after_save"}:
        launcher = [str(old_atk)]
    if scenario == "expired_after_save":
        old_atk.parent.mkdir(parents=True)
        old_atk.touch()
    manifest.write_text(
        json.dumps(
            {
                "plans": [
                    {
                        "name": _NAME,
                        "commands": [[*launcher, "plans", "commit", str(source), "--skip-push"]],
                    }
                ],
                "wis": [{"name": _WI, "commands": [dispose_once]}],
                "verification": [[sys.executable, "-c", "raise SystemExit(5)"]],
            }
        ),
        encoding="utf-8",
    )
    args = (*_integration_args(record, repo, manifest, head), "--no-merge")
    key = f"plans:{_NAME}:0"
    uninterrupted = {"ordinary", "transferred", "expired", "checked_out"}
    if scenario not in uninterrupted:

        def interrupt(*args: object, **kwargs: object) -> None:
            if scenario == "after_partial_cleanup":
                plans_storage.finalize_plan_file(sidecar, saved.with_suffix(".exec-review.tsv"), original[1])
            raise OSError("試験の中断")

        original_command = lane_integration_steps.integration_command

        def interrupt_mark(record, state, key, *args, **kwargs):
            if key == "selection-mark":
                raise lane_integration_steps.IntegrationStepError(
                    "選定への統合状態反映前の中断", state, record["record_path"], key
                )
            original_command(record, state, key, *args, **kwargs)

        with monkeypatch.context() as failed:
            if scenario in {"before_update", "expired_after_save"}:
                failed.setattr(lane_plan_selection, "atomic_write", interrupt)
            elif scenario == "after_disposition":
                failed.setattr(lane_integration_steps, "integration_command", interrupt_mark)
            else:
                failed.setattr(plans_storage, "remove_checked_out_working_bundle", interrupt)
                failed.setattr(plans_storage, "remove_finalized_working_bundle", interrupt)
            code, result, stderr = _invoke(capsys, *args)
        expected_step = "selection-mark" if scenario == "after_disposition" else key
        assert (code, result["phase"], result["failed_step"]) == (2, "git-integrated", expected_step), stderr
        assert saved.read_bytes() == original[0]
        assert disposition.exists() == (scenario == "after_disposition")
        if disposition.exists():
            assert not source.exists()
        else:
            assert source.read_bytes() == original[0]
        received = yaml.safe_load(selected.read_text(encoding="utf-8"))
        reference = source if scenario in {"before_update", "expired_after_save"} else saved
        assert received["選定"][0]["再開位置"] == f"`{reference}` レビューを再開する"
        save_record = result["results"][key]["record_path"]
        notes_commit = git_repository.git_output(notes, "rev-parse", "HEAD")
        if scenario == "expired_after_save":
            old_atk.unlink()
    else:
        save_record = notes_commit = None

    if scenario in uninterrupted:
        process = subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-m", "agent_toolkit.atk", "lane", *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        code, result, stderr = process.returncode, json.loads(process.stdout), process.stderr
    else:
        code, result, stderr = _invoke(capsys, *args)

    assert (code, result["phase"]) == (0, "finalized"), (
        stderr + pathlib.Path(result["results"]["selection-mark"]["stderr_path"]).read_text(encoding="utf-8")
        if result.get("failed_step") == "selection-mark"
        else stderr
    )
    assert disposition.exists()
    assert "selection-mark" in result["completed"] and "verification-0" not in result["completed"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert not source.exists() and not sidecar.exists()
    assert (saved.read_bytes(), saved.with_suffix(".exec-review.tsv").read_bytes()) == original
    if saved_inode is not None:
        assert saved.stat().st_ino == saved_inode
    else:
        assert (saved.stat().st_ino, saved.stat().st_mtime_ns) == (source_stat.st_ino, source_stat.st_mtime_ns)
    if save_record is not None:
        assert result["results"][key]["record_path"] == save_record
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_commit
    after = yaml.safe_load(selected.read_text(encoding="utf-8"))
    assert after["選定"][-1]["再開位置"] == f"`{saved}` レビューを再開する"
    if scenario == "transferred":
        assert after["選定"][1:] == [*doc["選定"][1:-1], {**row, "再開位置": f"`{saved}` レビューを再開する"}]
    _plan_operation(capsys, "pick-wi-check", str(selected), "--work-dir", str(repo))


@pytest.mark.parametrize("condition", ["multiple_lanes", "missing_related_wi"])
def test_retarget_rejects_invalid_references_without_changing_selection(tmp_path: pathlib.Path, condition: str) -> None:
    source = tmp_path / _NAME
    saved = tmp_path / _RELATIVE
    saved.parent.mkdir(parents=True)
    saved.write_text(
        f"---\nlaunch_route: process-wi\ntarget_repo: {tmp_path}\nrelated_wis:\n  - {_WI}\n  - {_OTHER_WI}\n---\n\n# 計画\n",
        encoding="utf-8",
    )
    selected = tmp_path / "selection.yaml"
    rows = [
        {"WI": _WI, "レーン": "lane-01", "再開位置": str(source)},
        {
            "WI": _OTHER_WI if condition == "multiple_lanes" else "20261023-000000-003.md",
            "レーン": "lane-02" if condition == "multiple_lanes" else "lane-01",
            "再開位置": str(saved),
        },
    ]
    selected.write_text(yaml.safe_dump({"選定": rows}, allow_unicode=True), encoding="utf-8")
    before = selected.read_bytes()
    diagnostic = "同じ再開計画を別レーン" if condition == "multiple_lanes" else "関連WIにない"
    with lane_plan_selection.locked_retarget(selected, source) as retarget, pytest.raises(ValueError, match=diagnostic):
        retarget(saved)
    assert selected.read_bytes() == before
