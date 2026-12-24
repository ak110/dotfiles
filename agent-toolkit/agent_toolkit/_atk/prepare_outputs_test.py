from __future__ import annotations

import json
import os
import pathlib
import sys

import pytest

from agent_toolkit._atk import lane_records, worktree_usage
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create_in, _invoke, partially_integrated, settle


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize(
    ("operation", "case"),
    [
        ("delete", "clean"),
        ("delete", "mixed"),
        ("delete", "locked"),
        ("recover", "clean"),
        ("recover", "mixed"),
        ("recover", "changed"),
        ("recover", "legacy"),
        ("recover", "legacy-preexisting"),
        ("recover", "locked"),
        ("reuse", "clean"),
        ("reuse", "mixed"),
    ],
)
@pytest.mark.cpu_limit(3.0, reason="実Gitのprepare・無視対象・回収を同じ登録で突き合わせる。")
def test_lane_prepare_outputs_reclaims_or_lists_all_blockers(tmp_path, monkeypatch, capsys, operation, case):
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    (repo / ".gitignore").write_text("/.cache/\nnode_modules/\n/app/.svelte-kit/\n/ignored-output\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("基準", encoding="utf-8")
    git_repository.commit_all(repo, "無視規則と追跡ファイル")
    script = tmp_path / "prepare.py"
    script.write_text(
        "import os,pathlib,sys\n"
        "root=pathlib.Path(sys.argv[1])\n"
        "for name in ('.cache/lane-prepare/pnpm/seed', 'app/.svelte-kit/out', "
        "'node_modules/.pnpm/demo/payload', 'app/node_modules/.empty', 'ignored-output'):\n"
        " path=root/name\n"
        " path.parent.mkdir(parents=True,exist_ok=True)\n"
        " path.write_text('prepare',encoding='ascii')\n"
        "if os.name=='posix':\n"
        " (root/'node_modules/demo').symlink_to('.pnpm/demo',target_is_directory=True)\n"
        " (root/'app/node_modules/demo').symlink_to('../../node_modules/demo',target_is_directory=True)\n",
        encoding="utf-8",
    )
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps(
            {
                "prepare": [sys.executable, str(script), "{worktree}"],
                "prepare_outputs": [
                    ".cache/lane-prepare/pnpm",
                    "node_modules",
                    "app/.svelte-kit",
                    "app/node_modules",
                    "ignored-output",
                ],
            }
        ),
        encoding="utf-8",
    )
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, "--commands-file", str(commands))
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    roots = [".cache/lane-prepare/pnpm", "node_modules", "app/.svelte-kit", "app/node_modules", "ignored-output"]
    assert stored["prepare_outputs"] == {"roots": roots}
    assert "payload" not in record_path.read_text(encoding="utf-8")
    if operation == "recover":
        partially_integrated(record)
    if case.startswith("legacy"):
        stored = json.loads(record_path.read_text(encoding="utf-8"))
        entries = {root: ["directory", ""] for root in roots} | {"node_modules/.pnpm/demo/payload": ["file", "0" * 64]}
        if case == "legacy-preexisting":
            entries = {name: value for name, value in entries.items() if not name.startswith("node_modules")}
        stored["prepare_outputs"] = {"roots": roots, "entries": entries}
        record_path.write_text(json.dumps(stored), encoding="utf-8")
    if case in {"mixed", "changed"}:
        (worktree / "app/.svelte-kit/out").write_text("変更", encoding="utf-8")
        (worktree / "node_modules/new-dir").mkdir()
        (worktree / "node_modules/new-dir/added").write_text("後の検証の出力", encoding="utf-8")
    if case == "locked":
        git_repository.run_git(repo, "worktree", "lock", str(worktree))
    if case == "mixed":
        git_repository.run_git(worktree, "mv", "tracked.txt", "renamed file.txt")
        (worktree / "new.txt").write_text("未追跡", encoding="utf-8")
        (worktree / ".cache/evidence.txt").write_text("証拠", encoding="utf-8")
        gitdir = pathlib.Path(git_repository.git_output(worktree, "rev-parse", "--absolute-git-dir"))
        (gitdir / "MERGE_HEAD").write_text(record["initial_head"] + "\n", encoding="ascii")
    if operation == "reuse":
        code, replacement, stderr = _create_in(capsys, monkeypatch, "another-owner", repo)
        # 同じ割当識別子の作成は、別の会話からでも登録と作業ツリーを中身ごと引き継ぐ。  # pyfltr: allow-comment
        assert code == 0, stderr
        assert replacement["reused"]
        assert replacement["worktree"] == str(worktree)
        assert replacement["record_path"] == record["record_path"]
        assert (worktree / "ignored-output").read_text(encoding="ascii") == "prepare"
        return
    if operation == "delete":
        settle(record)
    code, result, stderr = _invoke(
        capsys,
        *(("delete", "--suspend") if operation == "recover" else (operation,)),
        "--session-id",
        "lane-test-session",
        "--lane",
        "lane-01",
    )
    if case == "locked":
        assert code == 1 and "ロック" in result["retained"][0]["reason"], stderr
        assert (worktree / "ignored-output").read_text(encoding="ascii") == "prepare"
    elif case == "mixed" and operation == "recover":
        assert code == 1, stderr
        reason = result["retained"][0]["reason"]
        for path in (
            "tracked.txt",
            "renamed file.txt",
            "new.txt",
            ".cache/evidence.txt",
            "MERGE_HEAD",
        ):
            assert path in reason
        assert "node_modules" not in reason
        assert (worktree / ".cache/evidence.txt").read_text(encoding="utf-8") == "証拠"
    elif case == "legacy-preexisting":
        assert code == 1, stderr
        assert "node_modules" in result["retained"][0]["reason"]
        assert ".svelte-kit" not in result["retained"][0]["reason"]
    else:
        assert code == 0, (result, stderr)
        assert not worktree.exists()
        if operation == "recover":
            assert result["recovered"][0]["phase"] == "done"
            assert git_repository.git_output(repo, "rev-parse", record["branch"]) == record["initial_head"]
        else:
            assert result["removed"] == ["lane-01"]


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("case", ["preexisting", "failed", "external-link", "failed-retry"])
@pytest.mark.cpu_limit(3.0, reason="実Gitでprepare前からある出力・失敗・境界外リンクを保護する。")
def test_lane_prepare_outputs_does_not_adopt_unproven_data(tmp_path, monkeypatch, capsys, case):
    if case == "external-link" and os.name != "posix":
        pytest.skip("権限に依存しないPOSIXリンクで確認する")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    (repo / ".gitignore").write_text("/.cache/\n", encoding="utf-8")
    git_repository.commit_all(repo, "無視規則")
    script = tmp_path / "prepare.py"
    script.write_text(
        "import pathlib, subprocess, sys\n"
        "mode, worktree, branch, external = sys.argv[1:]\n"
        "worktree = pathlib.Path(worktree)\n"
        "if mode == 'create': subprocess.run(['git','worktree','add','-b',branch,str(worktree),'main'],check=True)\n"
        "out=worktree/'.cache'/'output'\n"
        "out.mkdir(parents=True,exist_ok=True)\n"
        "if mode=='external-link': (out/'external').symlink_to(external)\n"
        "else: (out/'file').write_text('data',encoding='ascii')\n"
        "if mode=='failed': sys.exit(3)\n",
        encoding="utf-8",
    )
    external = tmp_path / "external"
    external.write_text("外側", encoding="utf-8")
    commands = tmp_path / "commands.json"

    def write_commands(mode: str) -> None:
        def argv(kind: str) -> list[str]:
            return [sys.executable, str(script), kind, "{worktree}", "{branch}", str(external)]

        payload = {"prepare": argv(mode), "prepare_outputs": [".cache/output"]}
        if case == "preexisting":
            payload["create"] = argv("create")
        commands.write_text(json.dumps(payload), encoding="utf-8")

    write_commands("failed" if case == "failed-retry" else case)
    arguments = ("--commands-file", str(commands))
    code, output, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, *arguments)
    if case in {"failed", "failed-retry"}:
        assert code == 2 and "prepare手順が終了3" in stderr
        (stored,) = lane_records.find_records("lane-01")
        output = json.loads(stored.read_text(encoding="utf-8"))
        assert "prepare_outputs" not in output
        if case == "failed-retry":
            write_commands("success")
            code, output, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, *arguments)
            assert code == 0, stderr
    else:
        assert code == 0, stderr
    if case in {"preexisting", "failed-retry"}:
        stored_output = json.loads(pathlib.Path(output["record_path"]).read_text(encoding="utf-8"))
        assert stored_output["prepare_outputs"] == {"roots": []}
    worktree = pathlib.Path(output["worktree"])
    if case == "failed":
        # 部分統合済みの割当として中断しても、失敗したprepareの出力は残す。  # pyfltr: allow-comment
        partially_integrated(output)
    else:
        settle(output)
    operation = "recover" if case == "failed" else "delete"
    code, result, stderr = _invoke(
        capsys,
        *(("delete", "--suspend") if operation == "recover" else (operation,)),
        "--session-id",
        "lane-test-session",
        "--lane",
        "lane-01",
    )
    if operation == "recover":
        assert code == 1, stderr
        assert ".cache/" in result["retained"][0]["reason"]
        assert (worktree / ".cache/output").exists()
    else:
        # 統合済みのレーンは、準備出力と確かめられない中身があっても回収し、リンク先は辿らない。  # pyfltr: allow-comment
        assert code == 0 and result["removed"] == ["lane-01"], stderr
        assert not worktree.exists()
    assert external.read_text(encoding="utf-8") == "外側"


@pytest.mark.parametrize("output", ["../outside", "/absolute", "C:drive", "x/.Git/HEAD", "."])
@pytest.mark.cpu_limit(2.0, reason="実Gitの作成操作でworktree外とGitディレクトリを入力時に拒む。")
def test_lane_prepare_outputs_rejects_unsafe_root_before_running_prepare(tmp_path, monkeypatch, capsys, output):
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    marker = tmp_path / "prepare-ran"
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps(
            {
                "prepare": [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).touch()", str(marker)],
                "prepare_outputs": [output],
            }
        ),
        encoding="utf-8",
    )
    code, _value, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, "--commands-file", str(commands))
    assert code == 2 and "prepare_outputs" in stderr
    assert not marker.exists()
    assert git_repository.git_output(repo, "branch", "--format=%(refname:short)") == "main"


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.cpu_limit(3.0, reason="実Gitで宣言先の未追跡の出力を中断から保護する。")
def test_recover_keeps_an_output_git_does_not_ignore(tmp_path, monkeypatch, capsys):
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    script = "import pathlib,sys;pathlib.Path(sys.argv[1],'out').write_text('data',encoding='ascii')"
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"prepare": [sys.executable, "-c", script, "{worktree}"], "prepare_outputs": ["out"]}), encoding="utf-8"
    )
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, "--commands-file", str(commands))
    assert code == 0, stderr
    partially_integrated(record)

    code, result, stderr = _invoke(capsys, "delete", "--suspend", "--session-id", "lane-test-session", "--lane", "lane-01")

    assert code == 1, stderr
    assert "out" in result["retained"][0]["reason"]
    assert (pathlib.Path(record["worktree"]) / "out").read_text(encoding="ascii") == "data"
