from __future__ import annotations

import json
import pathlib
import shutil
import sys

import pytest

from agent_toolkit._atk import lane_create, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke, allow_lanes, hold_leases

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WI_1 = "20261023-000000-001.md"
_WI_2 = "20261023-000000-002.md"
_WI_3 = "20261023-000000-003.md"
_STAMP = "Co-Authored-By: テスト用モデル <noreply@example.com>"


_REPO_ID = "github.com/example/sample"


def _setup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    git_repository.commit_all(repo, "init")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    for wi in (_WI_1, _WI_2, _WI_3):
        entry = notes / "2026" / "10" / wi
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(
            f"---\ntarget_repo: {_REPO_ID}\ntype: awi\nstate: {'processing' if wi == _WI_2 else 'adopted'}\n---\n\n# {wi}\n",
            encoding="utf-8",
        )
    git_repository.commit_all(notes, "add wis")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lane-test-session")
    hold_leases(monkeypatch, {})
    return repo


def _commands_file(tmp_path: pathlib.Path, external_dir: pathlib.Path) -> pathlib.Path:
    helper = tmp_path / "ext_delete.py"
    helper.write_text(
        "import pathlib, sys\ntarget = pathlib.Path(sys.argv[1]) / sys.argv[2]\nif target.exists():\n    target.unlink()\n",
        encoding="utf-8",
    )
    path = tmp_path / "lane-commands.json"
    path.write_text(
        json.dumps({"delete": [sys.executable, str(helper), str(external_dir), "{lane}"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _finalize(repo: pathlib.Path, record: dict, wi: str) -> str:
    worktree = pathlib.Path(record["worktree"])
    (worktree / f"{wi}.txt").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"fix: 成果\n\nWI: {wi}\n{_STAMP}")
    base_before = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["processed_wis"] = [wi]
    saved["integration"] = {
        "phase": "finalized",
        "old_head": base_before,
        "new_head": head,
        "integrated_head": head,
        "verified_base": base_before,
        "input": {
            "target": str(repo),
            "branch": "main",
            "reviewed_head": head,
            "no_merge": False,
            "manifest": {"plans": [], "wis": [{"name": wi, "commands": [["atk", "wi", "adopt", wi]]}], "processed_wis": [wi]},
        },
    }
    lane_records.save(path, saved)
    integration_dir = lane_records.integration_directory(saved)
    integration_dir.mkdir(parents=True, exist_ok=True)
    (integration_dir / "evidence.json").write_text('{"ok": true}\n', encoding="utf-8")
    return head


@pytest.mark.parametrize("with_delete_procedure", [False, True], ids=["plain", "external-delete"])
@pytest.mark.cpu_limit(3.0, reason="実Gitで部分取り込み済みレーンの中断・番号の再利用・残りの処置後の回収を確かめる。")
def test_recovered_lane_is_deleted_without_touching_lane_reusing_its_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], with_delete_procedure: bool
) -> None:
    repo = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    external = tmp_path / "external"
    external.mkdir()
    extra = ["--commands-file", str(_commands_file(tmp_path, external))] if with_delete_procedure else []

    def create(lane: str, *wis: str) -> dict:
        names = [arg for wi in wis for arg in ("--wi", wi)]
        code, record, stderr = _invoke(
            capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane, *names, *extra
        )
        assert code == 0, stderr
        (external / lane).write_text("外部の資源\n", encoding="utf-8")
        return record

    old_lane, new_lane = "lane-20261023-000000-001", "lane-20261023-000000-003"
    old = create(old_lane, _WI_1, _WI_2)
    _finalize(repo, old, _WI_1)
    code, recovered, stderr = _invoke(capsys, "delete", "--suspend", "--lane", old_lane)
    assert code == 0 and recovered["recovered"][0]["phase"] == "done", stderr
    assert (external / old_lane).exists() is not with_delete_procedure
    new = create(new_lane, _WI_3)
    assert (new["display_lane"], new["worktree"]) == (old["display_lane"], old["worktree"])
    work = pathlib.Path(new["worktree"]) / "wip.txt"
    work.write_text("未コミットの変更\n", encoding="utf-8")
    code, held, _stderr = _invoke(capsys, "delete", "--lane", old_lane)
    assert code == 0 and held["recovered"] and not held["removed"]

    path = pathlib.Path(old["record_path"])
    remaining = tmp_path / "notes" / "2026" / "10" / _WI_2
    remaining.write_text(remaining.read_text(encoding="utf-8").replace("processing", "adopted"), encoding="utf-8")
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", old_lane)
    assert code == 0 and deleted["removed"] == [old_lane], stderr
    assert not path.exists() and old["branch"] not in lane_records.branches(repo)
    assert pathlib.Path(new["record_path"]).is_file() and new["branch"] in lane_records.branches(repo)
    assert work.read_text(encoding="utf-8") == "未コミットの変更\n" and (external / new_lane).is_file()


@pytest.mark.cpu_limit(3.0, reason="実Gitで中断したレーンの番号を借りたレーンの作業ツリーを失い、元のレーンを再開する。")
def test_resuming_a_recovered_lane_keeps_the_lost_worktree_of_the_lane_reusing_its_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 2)
    target = ("create", "--repo", str(repo), "--base-branch", "main", "--lane")
    old_args = (*target, "lane-20261023-000000-001", "--wi", _WI_1, "--wi", _WI_2)
    code, old, stderr = _invoke(capsys, *old_args)
    assert code == 0, stderr
    _finalize(repo, old, _WI_1)
    assert _invoke(capsys, "delete", "--suspend", "--lane", old["lane"])[0] == 0
    code, new, stderr = _invoke(capsys, *target, "lane-20261023-000000-003", "--wi", _WI_3)
    assert code == 0 and new["worktree"] == old["worktree"], stderr
    shutil.rmtree(new["worktree"])

    _invoke(capsys, *old_args)

    assert lane_records.worktrees(repo)[new["worktree"]] == new["branch"]


@pytest.mark.parametrize(
    ("operation", "ref_format"),
    [("create", "files"), ("delete", "files"), ("delete-absent", "files"), ("delete-absent", "reftable"), ("suspend", "files")],
)
def test_missing_lane_keeps_commits_left_in_its_reflog(tmp_path, monkeypatch, capsys, operation, ref_format):
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", ref_format)
    repo = _setup(tmp_path, monkeypatch)
    args = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI_1)
    if operation == "suspend":
        args += ("--wi", _WI_2)
    code, record, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    if operation != "create":
        _finalize(repo, record, _WI_1)
        args = ("delete", "--lane", "lane-01")
        if operation == "suspend":
            args += ("--suspend",)
    git_repository.run_git(worktree, "checkout", "--detach")
    (worktree / "note").write_text("作業", encoding="utf-8")
    left = git_repository.commit_all(worktree, "作業")
    git_repository.run_git(worktree, "checkout", record["branch"])
    shutil.rmtree(worktree)
    if operation == "delete-absent":
        git_repository.run_git(repo, "update-ref", "-d", "refs/heads/" + record["branch"])

    code, result, stderr = _invoke(capsys, *args)
    assert code != 0 and left in str(result) + stderr
    assert lane_records.worktrees(repo)[str(worktree)] == record["branch"]
    assert git_repository.git_output(repo, "show", f"{left}:note") == "作業"
    git_repository.run_git(repo, "branch", "kept", left)
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0, (result, stderr)


def test_missing_lane_keeps_submodule_commits(tmp_path, monkeypatch, capsys):
    repo = _setup(tmp_path, monkeypatch)
    origin = git_repository.init_repository(tmp_path / "origin", files={"note": "初期"}, commit_message="初期")
    command = ("-c", "protocol.file.allow=always", "submodule")
    git_repository.run_git(repo, *command, "add", "--name", "custom", str(origin), "deps/sub")
    git_repository.commit_all(repo, "依存先")
    args = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", _WI_1)
    code, record, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, *command, "update", "--init")
    sub = worktree / "deps/sub"
    admin = pathlib.Path(git_repository.git_output(sub, "rev-parse", "--absolute-git-dir"))
    (sub / "note").write_text("作業", encoding="utf-8")
    left = git_repository.commit_all(sub, "作業")
    shutil.rmtree(worktree)

    code, _, stderr = _invoke(capsys, *args)
    assert code == 2 and left in stderr, stderr
    assert git_repository.git_output(admin, "--work-tree=.", "show", f"{left}:note") == "作業"
    git_repository.run_git(admin, "--work-tree=.", "push", "origin", "HEAD:refs/heads/kept")
    code, _, stderr = _invoke(capsys, *args)
    assert code == 0, stderr


@pytest.mark.parametrize("failure", ["before-worktree", "after-worktree"])
@pytest.mark.cpu_limit(3.0, reason="実Gitで中断したレーンの再開を失敗させ、番号の貸し出しと再開をやり直す。")
def test_failed_resume_frees_the_slot_only_when_no_worktree_was_made(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    repo = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    target = ("create", "--integration-worktree", str(repo), "--lane")
    resume = (*target, "lane-20261023-000000-001", "--wi", _WI_1, "--wi", _WI_2)
    code, old, stderr = _invoke(capsys, *resume)
    assert code == 0, stderr
    _finalize(repo, old, _WI_1)
    assert _invoke(capsys, "delete", "--suspend", "--lane", old["lane"])[0] == 0
    path = pathlib.Path(old["record_path"])
    blocker = tmp_path / "blocker"
    if failure == "before-worktree":
        git_repository.run_git(repo, "worktree", "add", str(blocker), old["branch"])
    else:
        record = json.loads(path.read_text(encoding="utf-8"))
        script = f"import pathlib, sys; sys.exit(not pathlib.Path({str(blocker)!r}).exists())"
        record["commands"] = {"prepare": [sys.executable, "-c", script]}
        lane_records.save(path, record)
    suspended = json.loads(path.read_text(encoding="utf-8"))

    code, _result, stderr = _invoke(capsys, *resume)

    assert code == 2, stderr
    failed = json.loads(path.read_text(encoding="utf-8"))
    other = (*target, "lane-20261023-000000-003", "--wi", _WI_3)
    if failure == "before-worktree":
        assert failed == suspended
        code, lent, stderr = _invoke(capsys, *other)
        assert code == 0 and lent["display_lane"] == old["display_lane"], stderr
        allow_lanes(monkeypatch, 2)
        git_repository.run_git(repo, "worktree", "remove", str(blocker))
    else:
        assert failed["recovery"]["phase"] == "resuming" and pathlib.Path(failed["worktree"]).is_dir()
        code, _result, stderr = _invoke(capsys, *other)
        assert code == 2 and "空き番号が無い" in stderr
        blocker.touch()
    code, resumed, stderr = _invoke(capsys, *resume)
    assert code == 0 and resumed["ready"] and "recovery" not in resumed, stderr
    assert lane_records.worktrees(repo)[resumed["worktree"]] == old["branch"]


@pytest.mark.cpu_limit(3.0, reason="実Gitで作業ツリーを失ったレーンの再開中に、空いた番号を別のレーンが取る。")
def test_failed_resume_of_a_lost_worktree_never_takes_back_a_slot_in_use(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 2)
    target = ("create", "--integration-worktree", str(repo), "--lane")
    assert _invoke(capsys, *target, "lane-20261023-000000-001", "--wi", _WI_1)[0] == 0
    lost = (*target, "lane-20261023-000000-002", "--wi", _WI_2)
    code, old, stderr = _invoke(capsys, *lost)
    assert code == 0 and old["display_lane"] == "lane-02", stderr
    git_repository.run_git(repo, "worktree", "remove", old["worktree"])
    assert _invoke(capsys, "delete", "--lane", "lane-20261023-000000-001", "--discard")[0] == 0
    prepare = lane_create.prepare
    taken = []

    def fail_after_another_lane(record: dict, path: pathlib.Path) -> None:
        monkeypatch.setattr(lane_create, "prepare", prepare)
        taken.append(_invoke(capsys, *target, "lane-20261023-000000-003", "--wi", _WI_3))
        raise ValueError(f"作業ツリーを作る前の失敗: {record['lane']}")

    monkeypatch.setattr(lane_create, "prepare", fail_after_another_lane)
    assert _invoke(capsys, *lost)[0] == 2
    [(code, other, stderr)] = taken
    assert code == 0 and other["worktree"] == old["worktree"], stderr
    failed = json.loads(pathlib.Path(old["record_path"]).read_text(encoding="utf-8"))
    assert failed["worktree"] != other["worktree"]
    code, resumed, stderr = _invoke(capsys, *lost)
    assert code == 0 and resumed["worktree"] == failed["worktree"], stderr


@pytest.mark.parametrize("last", ["--discard", "--suspend"])
def test_resumed_worktree_runs_its_own_delete_procedure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], last: str
) -> None:
    repo = _setup(tmp_path, monkeypatch)
    allow_lanes(monkeypatch, 1)
    lane = "lane-20261023-000000-001"
    args = ("create", "--integration-worktree", str(repo), "--lane", lane, "--wi", _WI_1, "--wi", _WI_2)
    code, record, err = _invoke(capsys, *args, "--commands-file", str(_commands_file(tmp_path, tmp_path)))
    assert code == 0, err
    _finalize(repo, record, _WI_1)
    for index, option in enumerate(("--suspend", last)):
        marker = tmp_path / lane
        marker.touch()
        code, result, err = _invoke(capsys, "delete", "--lane", lane, option)
        assert code == 0 and not result["retained"], (result, err)
        assert not marker.exists()
        if index == 0:
            code, resumed, err = _invoke(capsys, *args)
            assert code == 0 and pathlib.Path(resumed["worktree"]).exists(), err
