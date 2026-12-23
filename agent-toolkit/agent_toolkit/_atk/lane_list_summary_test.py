"""atk lane list --summaryとatk lane delete --list --summaryの要約出力を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings, lane_records, lane_run
from agent_toolkit._atk.loop import children, periodic_commands
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes, hold_leases, partially_integrated

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WI_1 = "20261023-000000-001.md"
_WI_2 = "20261023-000000-002.md"
_WI_3 = "20261023-000000-003.md"
_WI_4 = "20261023-000000-004.md"


def _run_lane(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    try:
        atk.main(["lane", *argv])
        code = 0
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _init_repo(path: pathlib.Path) -> pathlib.Path:
    repo = git_repository.init_repository(path, initial_branch="main")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    git_repository.commit_all(repo, "init")
    return repo


def _setup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    repo1 = _init_repo(tmp_path / "repo1")
    repo2 = _init_repo(tmp_path / "repo2")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    (notes / "README.md").write_text("notes\n", encoding="utf-8")
    git_repository.commit_all(notes, "init")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_SESSION_ID", "summary-test-session")
    hold_leases(monkeypatch, {})
    allow_lanes(monkeypatch, 6)
    return repo1, repo2


@pytest.mark.cpu_limit(4.0, reason="実Gitで5種類の割当状態の要約判定と読み取り専用性を確かめる。")
def test_summary_classifies_all_states_without_mutation_and_matches_delete(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo1, repo2 = _setup(tmp_path, monkeypatch)

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo1), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI_1
    )
    assert code == 0, err
    rec_retained = json.loads(out)

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo1), "--base-branch", "main", "--lane", "lane-02", "--wi", _WI_2, "--wi", _WI_3
    )
    assert code == 0, err
    rec_rec_wait = json.loads(out)
    partially_integrated(rec_rec_wait, (_WI_2, _WI_3), new_head=rec_rec_wait["initial_head"])
    code, _, err = _run_lane(capsys, "recover", "--lane", "lane-02", "--repo", str(repo1))
    assert code == 0, err

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo1), "--base-branch", "main", "--lane", "lane-03", "--wi", _WI_4
    )
    assert code == 0, err
    rec_rec_abs = json.loads(out)
    partially_integrated(rec_rec_abs, (_WI_4, "20261023-000000-005.md"), new_head=rec_rec_abs["initial_head"])
    code, _, err = _run_lane(capsys, "recover", "--lane", "lane-03", "--repo", str(repo1))
    assert code == 0, err
    git_repository.run_git(repo1, "branch", "-D", rec_rec_abs["branch"])

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo1), "--base-branch", "main", "--lane", "lane-04", "--wi", "20261023-000000-006.md"
    )
    assert code == 0, err
    rec_removable = json.loads(out)
    path_rem = pathlib.Path(rec_removable["record_path"])
    saved_rem = json.loads(path_rem.read_text(encoding="utf-8"))
    saved_rem["processed_wis"] = ["20261023-000000-006.md"]
    saved_rem["integration"] = {"phase": "finalized", "new_head": rec_removable["initial_head"]}
    lane_records.save(path_rem, saved_rem)

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo1), "--base-branch", "main", "--lane", "lane-05", "--wi", "20261023-000000-007.md"
    )
    assert code == 0, err
    rec_locked = json.loads(out)
    locked_path = pathlib.Path(rec_locked["record_path"])

    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo2), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI_1
    )
    assert code == 0, err

    before_bytes = {str(p): p.read_bytes() for p in pathlib.Path(rec_retained["record_path"]).parent.glob("lane-*.json")}
    before_branches = sorted(lane_records.branches(repo1))
    before_trees = dict(lane_records.worktrees(repo1))

    with lane_records.lane_locked(locked_path):
        for argv in (
            ("list", "--summary"),
            ("delete", "--list", "--summary"),
        ):
            code, out, _err = _run_lane(capsys, *argv)
            assert code == 0
            rows = [json.loads(line) for line in out.splitlines() if line.strip()]
            by_key = {(row["repo"], row["lane"]): row for row in rows}
            assert by_key[(str(repo1), "lane-01")]["delete_action"] == "retained"
            assert by_key[(str(repo1), "lane-01")]["reason"]
            assert by_key[(str(repo1), "lane-01")]["record_path"] == rec_retained["record_path"]
            assert by_key[(str(repo1), "lane-02")]["delete_action"] == "recovered_waiting"
            assert by_key[(str(repo1), "lane-02")]["recovered"] is True
            assert by_key[(str(repo1), "lane-02")]["reason"]
            assert by_key[(str(repo1), "lane-03")]["delete_action"] == "recovered_absent"
            assert by_key[(str(repo1), "lane-03")]["recovered"] is True
            assert by_key[(str(repo1), "lane-04")]["delete_action"] == "removable"
            assert by_key[(str(repo1), "lane-04")]["integration_phase"] == "finalized"
            assert by_key[(str(repo1), "lane-05")]["delete_action"] == "retained"
            assert "実行中" not in by_key[(str(repo1), "lane-05")]["reason"]
            assert (str(repo2), "lane-01") in by_key

    after_bytes = {str(p): p.read_bytes() for p in pathlib.Path(rec_retained["record_path"]).parent.glob("lane-*.json")}
    assert after_bytes == before_bytes
    assert sorted(lane_records.branches(repo1)) == before_branches
    assert dict(lane_records.worktrees(repo1)) == before_trees

    code, out, err = _run_lane(capsys, "list", "--summary", "--repo", str(repo1))
    assert code == 0, err
    rows_repo1 = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert all(row["repo"] == str(repo1) for row in rows_repo1)
    assert not any(row["repo"] == str(repo2) for row in rows_repo1)

    summary_by_lane = {row["lane"]: row for row in rows_repo1}

    code, del1_out, _ = _run_lane(capsys, "delete", "--lane", "lane-01", "--repo", str(repo1))
    assert code == 1
    assert json.loads(del1_out)["retained"][0]["reason"] == summary_by_lane["lane-01"]["reason"]

    code, del2_out, _ = _run_lane(capsys, "delete", "--lane", "lane-02", "--repo", str(repo1))
    assert code == 0
    assert json.loads(del2_out)["recovered"][0]["reason"] == summary_by_lane["lane-02"]["reason"]

    code, plain_out, err = _run_lane(capsys, "list", "--repo", str(repo1))
    assert code == 0, err
    plain = json.loads(plain_out)
    assert "records" in plain and "orphan_candidates" in plain
    assert any(item["record"]["repo"] == str(repo2) for item in plain["records"])

    broken_path = pathlib.Path(rec_retained["record_path"]).with_name("lane-99.json")
    broken_path.write_text("{invalid json", encoding="utf-8")
    code, out, _ = _run_lane(capsys, "list", "--summary")
    assert code == 1
    broken_rows = [json.loads(line) for line in out.splitlines() if line.strip()]
    broken_entry = next(row for row in broken_rows if row["lane"] == "lane-99")
    assert broken_entry["delete_action"] == "indeterminate" and broken_entry["next_action"]


@pytest.mark.cpu_limit(2.0, reason="上限超過と番号使用中の案内が--summaryを含むことを確かめる。")
def test_lane_create_guidance_points_to_summary(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo1, _repo2 = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    code, _, err = _run_lane(
        capsys,
        "create",
        "--repo",
        str(repo1),
        "--base-branch",
        "main",
        "--lane",
        "lane-20261023-000000-001",
        "--wi",
        _WI_1,
    )
    assert code == 0, err

    code, _, err = _run_lane(
        capsys,
        "create",
        "--repo",
        str(repo1),
        "--base-branch",
        "main",
        "--lane",
        "lane-20261023-000000-002",
        "--wi",
        _WI_2,
    )
    assert code == 2 and "atk lane delete --list --summary" in err

    code, _, err = _run_lane(
        capsys,
        "create",
        "--repo",
        str(repo1),
        "--base-branch",
        "main",
        "--lane",
        "lane-01",
        "--worktree",
        str(tmp_path / "custom-wt"),
        "--wi",
        _WI_2,
    )
    assert code == 2 and "atk lane delete --list --summary" in err


@pytest.mark.parametrize("worker", ["session", "lane-run"])
def test_publication_hands_over_a_processing_lane_only_while_no_worker_runs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], worker: str
) -> None:
    """WIが処理中のまま保持するレーンを、担当の稼働中は渡さず、終わった後は実際の一覧の出力から渡す。  pyfltr: allow-comment"""
    repo, _other = _setup(tmp_path, monkeypatch)
    code, out, err = _run_lane(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI_1
    )
    assert code == 0, err
    record = json.loads(out)
    hold_leases(monkeypatch, {_WI_1: "summary-test-session"})
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {})
    context = periodic_commands.Context(tmp_path / "process-loop" / "supervisor", "sup", 0.0, 1.0, tmp_path / "notes")

    def publication() -> tuple[bool, bool]:
        code, lanes, _err = _run_lane(capsys, "delete", "--list", "--summary")
        (row,) = [json.loads(line) for line in lanes.splitlines() if line.strip()]
        assert row["delegate_sessions"] == ["summary-test-session"]
        assert row["delete_action"] == "retained" and _WI_1 in row["reason"]

        def reply(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            output = lanes if args[0] == "lane" else '{"sessions": []}'
            return subprocess.CompletedProcess(args, code if args[0] == "lane" else 0, output, "")

        monkeypatch.setattr(children, "atk", reply)
        return row["worker_running"], periodic_commands.execute("publication", context).handoff

    if worker == "session":
        owner = session_registry.owner_process()
        assert owner is not None
        session_registry.publish(
            "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=record["worktree"], processes=(owner,)
        )
        assert publication() == (True, False)
        session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=record["worktree"])
    else:
        record_path = pathlib.Path(record["record_path"])
        directory = lane_run._run_directory(record_path, json.loads(record_path.read_text(encoding="utf-8")))  # noqa: SLF001
        directory.mkdir(parents=True)
        with lane_run._exclusive(directory):  # noqa: SLF001
            assert publication() == (True, False)
    assert publication() == (False, True)


@pytest.mark.parametrize(
    ("wis", "processed", "denied", "collected"),
    [
        ([], [], False, True),
        ([_WI_1], [_WI_1], False, True),
        ([_WI_1, _WI_2], [_WI_1], False, False),
        ([], [], True, False),
    ],
)
def test_registration_of_a_vanished_repository_is_collected_only_without_open_wis(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wis: list[str],
    processed: list[str],
    denied: bool,
    collected: bool,
) -> None:
    """リポジトリごと消えた登録は外し、未処置のWIか不在を確かめられない場所があれば保持する。  pyfltr: allow-comment"""
    repo, _other = _setup(tmp_path, monkeypatch)
    monkeypatch.chdir(repo)
    gone = tmp_path / "gone"
    record_path = lane_records.lanes_root() / "vanished" / "lane-01.json"
    record_path.parent.mkdir(parents=True)
    record = {
        **{"lane": "lane-01", "display_lane": "lane-01", "base_branch": "main", "branch": "process-wi-main-lane-01"},
        **{"repo": str(gone), "common_dir": str(gone / ".git"), "worktree": str(gone / "lane-01")},
        **{"managed_temp": None, "selection_file": None, "wis": wis, "processed_wis": processed, "commands": {}},
        **{"procedure_timeout": 600, "initial_head": "0" * 40, "record_path": str(record_path), "ready": True},
        **{"teardown_done": False, "project_hook": False, "hook_name": "process-wi-lane-01"},
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")
    if denied:
        original = lane_records.path_absent

        def path_absent(path: pathlib.Path) -> bool:
            if path == gone / ".git":
                raise PermissionError(13, "Permission denied", str(path))
            return original(path)

        monkeypatch.setattr(lane_records, "path_absent", path_absent)

    code, out, _err = _run_lane(capsys, "delete", "--list", "--summary")
    (row,) = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert (row["delete_action"] == "removable") is collected
    assert (code == 0) is collected
    _run_lane(capsys, "delete", "--record", str(record_path))
    assert record_path.exists() is not collected


def test_a_broken_selection_file_keeps_the_other_lanes_usable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _setup(tmp_path, monkeypatch)
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/example/verify")
    registered = {str(repo): {"edit": "allow", "path": str(repo), "process_loop": True}}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(registered))
    records = {}
    for lane, wi in (("lane-01", _WI_1), ("lane-02", _WI_2)):
        code, out, err = _run_lane(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane, "--wi", wi)
        assert code == 0, err
        records[lane] = pathlib.Path(json.loads(out)["record_path"])
    broken = tmp_path / "selection.yaml"
    broken.write_text("選定: [ {WI: a\n  - x", encoding="utf-8")
    saved = json.loads(records["lane-01"].read_text(encoding="utf-8"))
    lane_records.save(records["lane-01"], {**saved, "selection_file": str(broken)})

    code, out, _ = _run_lane(capsys, "list", "--summary")
    rows = {row["lane"]: row for row in map(json.loads, out.splitlines())}
    assert code == 1 and rows["lane-01"]["delete_action"] == "indeterminate" and str(broken) in rows["lane-01"]["reason"]
    assert rows["lane-02"]["remaining_wis"] == [_WI_2]

    for command in (["status"], ["wi", "process-loop", "snapshot"]):
        with pytest.raises(SystemExit) as exit_info:
            atk.main(command)
        output = capsys.readouterr()
        assert exit_info.value.code == 0, output.err
        assert "使用中2/" in output.out and "照合できない1" in output.out

    assert lane_records.record_returns({_WI_2}, 1.0) == ["lane-02"]
    code, out, _ = _run_lane(capsys, "delete")
    kept = {pathlib.Path(row["record_path"]).stem: row["reason"] for row in json.loads(out)["retained"]}
    assert code == 1 and set(kept) == {"lane-01", "lane-02"} and str(broken) in kept["lane-01"]
