from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import pathlib
import shlex
import shutil
import stat
import subprocess
import sys
import types
from collections.abc import Generator, Iterator
from typing import Any

import pytest

from agent_toolkit._atk import lane, managed_temp, worktree_usage
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, partially_integrated, settle

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda *_args: None)


@pytest.mark.parametrize("output", ["data", "build/data"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_runs_project_teardown_before_preparing_foreign_ignored_output(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output: str,
) -> None:
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"delete": [sys.executable, "-c", "import shutil,sys;shutil.rmtree(sys.argv[1])", "{worktree}/" + output]}),
        encoding="utf-8",
    )
    repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text(f"/{output}/\n", encoding="utf-8")
    git_repository.commit_all(worktree, "生成物を無視する")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    foreign = worktree / output / "mysql"
    foreign.mkdir(parents=True)
    (foreign / "payload").write_text("生成物", encoding="utf-8")
    original_scandir = os.scandir

    @contextlib.contextmanager
    def foreign_owner_entries(path: Any, **kwargs: Any) -> Generator[Iterator[Any]]:
        with original_scandir(path, **kwargs) as entries:
            if not isinstance(path, (str, os.PathLike)) or pathlib.Path(path) != foreign.parent:
                yield entries
                return

            def entry_with_owner(entry: os.DirEntry[str]) -> Any:
                if entry.name != foreign.name:
                    return entry
                observed = entry.stat(follow_symlinks=False)
                fields = list(observed)
                fields[4] = observed.st_uid + 1
                return types.SimpleNamespace(name=entry.name, stat=lambda **_kwargs: os.stat_result(fields))

            yield (entry_with_owner(entry) for entry in entries)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", foreign_owner_entries)
        code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not foreign.exists() and not pathlib.Path(record["record_path"]).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIXのディレクトリ権限を検証する")
@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_keeps_unreadable_work_of_integrated_lane_after_project_teardown(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tracked: bool,
) -> None:
    marker = tmp_path / "teardown-ran"
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"delete": [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).touch()", str(marker)]}),
        encoding="utf-8",
    )
    repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text("/data/\n", encoding="utf-8")
    folder = worktree / ("data" if tracked else "untracked") / "nested"
    folder.mkdir(parents=True)
    payload = folder / "result.txt"
    if tracked:
        payload.write_text("保存前", encoding="utf-8")
        git_repository.run_git(worktree, "add", "--force", "data/nested/result.txt")
    git_repository.commit_all(worktree, "保護対象とignoreを保存")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    payload.write_text("未保存の成果", encoding="utf-8")
    folder.chmod(0)
    try:
        code, result, stderr = _invoke(capsys, "delete")
        assert code == 1 and result["retained"] and not result["removed"], stderr
        assert pathlib.Path(record["record_path"]).exists()
    finally:
        folder.chmod(0o700)
    assert payload.read_text(encoding="utf-8") == "未保存の成果"


@pytest.mark.skipif(os.name != "posix", reason="POSIXの所有者保護を検証する")
@pytest.mark.parametrize("teardown", ["none", "failure", "leftover"])
@pytest.mark.usefixtures("idle_lane")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_delete_keeps_foreign_ignored_output_until_teardown_is_resolved(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    teardown: str,
) -> None:
    script = tmp_path / "delete.py"
    script.write_text("raise SystemExit(7)\n" if teardown == "failure" else "pass\n", encoding="utf-8")
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"delete": [sys.executable, str(script), "{worktree}/data"]}), encoding="utf-8")
    extra = ("--commands-file", str(commands)) if teardown != "none" else ()
    repo, record = _create(tmp_path, monkeypatch, capsys, *extra)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text("/data/\n", encoding="utf-8")
    git_repository.commit_all(worktree, "生成物を無視する")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    foreign = worktree / "data" / "mysql"
    foreign.mkdir(parents=True)
    (foreign / "payload").write_text("生成物", encoding="utf-8")
    original_owner_check = lane.temp_permissions._require_owner  # noqa: SLF001

    def require_owner(metadata: os.stat_result, path: pathlib.Path | str) -> None:
        if pathlib.Path(path) == foreign:
            raise managed_temp.ManagedTempError(
                "所有者が異なる: mysql (uid=999)", next_action="所有者uid=999で生成物を撤去する"
            )
        original_owner_check(metadata, path)

    monkeypatch.setattr(lane.temp_permissions, "_require_owner", require_owner)
    code, retained, stderr = _invoke(capsys, "delete")
    assert code == 1, stderr
    assert retained["retained"][0]["reason"]
    assert retained["retained"][0]["next_action"]
    assert foreign.exists() and pathlib.Path(record["record_path"]).exists()
    assert record["branch"] in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    if teardown == "failure":
        script.write_text("import shutil,sys\nshutil.rmtree(sys.argv[1])\n", encoding="utf-8")
    else:
        shutil.rmtree(worktree / "data")
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert not worktree.exists() and not pathlib.Path(record["record_path"]).exists()


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_recover_reaches_remove_hook_with_foreign_ignored_output(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="基準")
    destination = tmp_path / "hook-created"
    script = tmp_path / "hook.py"
    script.write_text(
        "import json,pathlib,shutil,subprocess,sys\n"
        "p=json.load(sys.stdin)\n"
        "if p['hook_event_name']=='WorktreeCreate':\n"
        " subprocess.run(['git','worktree','add','-b',p['name'],sys.argv[1]],check=True,stdout=sys.stderr)\n"
        " print(sys.argv[1])\n"
        "else:\n"
        " shutil.rmtree(pathlib.Path(sys.argv[1],'data'))\n"
        " subprocess.run(['git','worktree','remove',sys.argv[1]],check=True)\n",
        encoding="utf-8",
    )
    argv = [sys.executable, str(script), str(destination)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    event: [{"hooks": [{"type": "command", "command": command}]}]
                    for event in ("WorktreeCreate", "WorktreeRemove")
                }
            }
        ),
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("/data/\n", encoding="utf-8")
    git_repository.commit_all(repo, "撤去フックと無視対象を保存")
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo)
    assert code == 0, stderr
    foreign = destination / "data" / "mysql"
    foreign.mkdir(parents=True)
    (foreign / "payload").write_text("生成物", encoding="utf-8")
    partially_integrated(record)

    original_owner_check = lane.temp_permissions._require_owner  # noqa: SLF001

    def require_owner(metadata: os.stat_result, path: pathlib.Path | str) -> None:
        if pathlib.Path(path) == foreign:
            raise managed_temp.ManagedTempError("所有者が異なる: mysql (uid=999)")
        original_owner_check(metadata, path)

    monkeypatch.setattr(lane.temp_permissions, "_require_owner", require_owner)
    code, recovered, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01")
    assert code == 0, stderr
    assert not destination.exists()
    assert recovered["recovered"][0]["head"] == record["initial_head"]
    assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{record['branch']}") == record["initial_head"]
    assert pathlib.Path(record["record_path"]).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIXの所有者とmodeを検証する")
@pytest.mark.parametrize("operation", ["delete", "recover"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_lane_keeps_foreign_os_owner_and_reports_owner_action(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    locked = worktree / "foreign-owner"
    locked.mkdir()
    payload = locked / "payload"
    payload.write_text("保持する成果", encoding="utf-8")
    metadata = locked.lstat()
    foreign_uid = metadata.st_uid + 1
    locked.chmod(0)
    if operation == "recover":
        partially_integrated(record)
    original_scandir = os.scandir

    @contextlib.contextmanager
    def foreign_owner_entries(path: Any, **kwargs: Any) -> Generator[Iterator[Any]]:
        with original_scandir(path, **kwargs) as entries:

            def entry_with_owner(entry: os.DirEntry[str]) -> Any:
                observed = entry.stat(follow_symlinks=False)
                if (observed.st_dev, observed.st_ino) != (metadata.st_dev, metadata.st_ino):
                    return entry
                fields = list(observed)
                fields[4] = foreign_uid
                return types.SimpleNamespace(name=entry.name, stat=lambda **_kwargs: os.stat_result(fields))

            yield (entry_with_owner(entry) for entry in entries)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", foreign_owner_entries)
            code, result, stderr = _invoke(
                capsys,
                *(("delete", "--suspend") if operation == "recover" else (operation,)),
                "--session-id",
                "lane-test-session",
                "--lane",
                "lane-01",
            )
        assert code == 1, stderr
        retained = result["retained"][0]
        assert str(locked) in retained["reason"] and f"uid={foreign_uid}" in retained["reason"]
        assert str(locked) in retained["next_action"] and f"uid={foreign_uid}" in retained["next_action"]
        assert "所有者" in retained["next_action"]
        assert stat.S_IMODE(locked.stat().st_mode) == 0
        assert pathlib.Path(record["record_path"]).exists()
        assert str(worktree) in git_repository.git_output(repo, "worktree", "list", "--porcelain")
    finally:
        locked.chmod(0o700)
    assert payload.read_text(encoding="utf-8") == "保持する成果"


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_project_teardown_failure_preserves_record_and_retries_remaining_cleanup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    permit = tmp_path / "allow-delete"
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps(
            {
                "delete": [
                    sys.executable,
                    "-c",
                    "import pathlib,sys;sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)",
                    str(permit),
                ]
            }
        ),
        encoding="utf-8",
    )
    _repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    settle(record)
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"] and pathlib.Path(record["record_path"]).is_file()
    permit.touch()
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実Gitの履歴・所有作業先・公開CLIでしか判定できない状態を最小構成" + "で確認する。同群Linux CI所有CPU最大0.426秒。"
    ),
)
def test_cleanup_rechecks_git_registration_after_project_teardown(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"delete": ["git", "-C", "{worktree}", "switch", "-c", "different"]}), encoding="utf-8")
    repo, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    settle(record)
    worktree = pathlib.Path(record["worktree"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert "kept_branches" not in deleted
    assert not worktree.exists() and not pathlib.Path(record["record_path"]).exists()
    branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()
    assert "different" not in branches and record["branch"] not in branches


@pytest.mark.parametrize("kind", ["plain", "generated", "mixed", "nested-note", "recorded-share", "edited-share"])
@pytest.mark.cpu_limit(2.0, reason="登録済みレーンを実Gitの無視設定と公開CLIで削除か保持する。")
def test_selected_lane_removes_ignored_directory_without_identifying_it(tmp_path, monkeypatch, capsys, kind):
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    root = pathlib.Path(record["worktree"])
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
        exclude.write("\n/.venv/\n")
    environment = root / ".venv"
    environment.mkdir()
    if kind != "plain":
        (environment / "pyvenv.cfg").write_text("home = environment\n", encoding="ascii")
    item = environment / ("CACHEDIR.TAG" if kind == "generated" else "data")
    if kind in {"nested-note", "recorded-share", "edited-share"}:
        item = environment / "share" / "payload"
        item.parent.mkdir()
    if kind in {"recorded-share", "edited-share"}:
        installed = environment / "Lib" / "site-packages" / "demo.dist-info" / "RECORD"
        installed.parent.mkdir(parents=True)
        encoded = base64.urlsafe_b64encode(hashlib.sha256(b"data").digest()).decode("ascii").rstrip("=")
        installed.write_text(f"demo.dist-info/RECORD,,\n../../share/payload,sha256={encoded},4\n", encoding="ascii")
    item.write_text("edit" if kind == "edited-share" else "data", encoding="utf-8")

    status, result, stderr = _invoke(capsys, "delete")
    assert status == 0 and result["removed"] == ["lane-01"], stderr
    assert not root.exists()


def _testscope_records(root: pathlib.Path) -> pathlib.Path:
    records = root / ".testscope"
    (records / "tmp" / "gw0" / "1").mkdir(parents=True)
    contents: dict[str, object] = {
        "map.json": {
            "version": 2,
            "created": 0,
            "commit": "",
            "python": "3.15.2",
            "snap": {},
            "deps": [],
            "tests": {},
            "pkgs": {},
            "dur": {},
        },
        "lastfailed.json": [],
        "last-selection.json": {"changed": [], "unobserved": [], "full": None, "selected": {}},
        "ai-cache.json": {"key": "k", "result": {"add": [], "info": {}}},
        "shard-gw0.json": {"deps": [], "tests": {}, "dur": {}},
        "tmp/gw0/1/123-4.json": {"funcs": [], "files": [], "dirs": [], "pkgs": []},
        "pyfltr.json": ["a" * 64, "b" * 64],
        "boundary.json": {"version": 2, "nodes": ["tests/test_a.py::test_a"]},
        "boundary-gw0.json": [],
        "modes.json": {"tests/test_a.py": "100644"},
    }
    for name, content in contents.items():
        (records / name).write_text(json.dumps(content), encoding="utf-8")
    (records / "pyfltr.lock").write_bytes(b"")
    return records


@pytest.mark.parametrize(
    "kind",
    [
        "testscope",
        "testscope-note",
        "compiled-catalog",
        "same-stem-config",
        "named-config",
    ],
)
@pytest.mark.cpu_limit(2.0, reason="取り込み済みレーンを実Gitの無視規則と公開CLIで削除か保持する。")
def test_integrated_lane_removes_test_records_and_unidentified_data(tmp_path, monkeypatch, capsys, idle_lane, kind):
    repo, record = _create(tmp_path, monkeypatch, capsys)
    settle(record)
    root = pathlib.Path(record["worktree"])
    locales = root / "tests" / "fixtures" / "locales" / "ja" / "LC_MESSAGES"
    locales.mkdir(parents=True)
    (locales / "messages.po").write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
    (root / "settings.toml").write_text("[tool]\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.mo\n.testscope/\n*.json\n/settings.yaml\n", encoding="utf-8")
    git_repository.commit_all(root, "翻訳と無視規則")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    records = _testscope_records(root)
    extra = {
        "testscope": None,
        "testscope-note": records / "notes.json",
        "compiled-catalog": locales / "messages.mo",
        "same-stem-config": root / "settings.json",
        "named-config": root / "settings.yaml",
    }[kind]
    if extra is not None:
        extra.write_text('{"note": "手書きのデータ"}', encoding="utf-8")

    status, result, stderr = _invoke(capsys, "delete")

    assert status == 0 and result["removed"] == ["lane-01"], stderr
    assert not root.exists()


def test_packaged_cleanup_preserves_projection_without_manifest(tmp_path):
    from agent_toolkit._atk import lane_worktree_cleanup

    root = tmp_path / "agent-toolkit-codex"
    root.mkdir()
    (root / "GENERATED.md").write_text("# 自動生成ファイル\n", encoding="utf-8")
    assert not lane_worktree_cleanup._registered_generated_directory(tmp_path, root.name + "/")


def test_only_pnpm_installation_with_lockfile_is_regenerable(tmp_path):
    from agent_toolkit._atk import lane_worktree_cleanup

    modules = tmp_path / "node_modules"
    modules.mkdir()
    (modules / ".modules.yaml").write_text("layoutVersion: 5\n", encoding="utf-8")
    assert not lane_worktree_cleanup._registered_generated_directory(tmp_path, "node_modules/")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    assert lane_worktree_cleanup._registered_generated_directory(tmp_path, "node_modules/")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (None, True),
        ("edited", False),
        ("same-size", False),
        ("unknown-file", False),
        ("unknown-link", False),
        ("nested-git", False),
        ("lib64-elsewhere", False),
    ],
)
def test_environment_is_recognized_only_while_every_file_matches_its_record(tmp_path, change, expected):
    from agent_toolkit._atk import lane_worktree_cleanup

    root = tmp_path / ".venv"
    site = root / "lib" / "python3.15" / "site-packages"
    (site / "demo.dist-info").mkdir(parents=True)
    (site / "demo" / "__pycache__").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "pyvenv.cfg").write_text("home = environment\n", encoding="ascii")
    (site / "demo" / "__pycache__" / "main.pyc").write_bytes(b"cache")
    encoded = base64.urlsafe_b64encode(hashlib.sha256(b"data").digest()).decode("ascii").rstrip("=")
    installed = ("demo/main.py", "../../../bin/demo")
    for name in installed:
        (site / name).write_text("data", encoding="ascii")
    rows = "".join(f"{name},sha256={encoded},4\n" for name in installed)
    (site / "demo.dist-info" / "RECORD").write_text(f"demo.dist-info/RECORD,,\n{rows}", encoding="ascii")
    match change:
        case "edited":
            (root / "bin" / "demo").write_text("edited", encoding="ascii")
        case "same-size":
            (site / "demo" / "main.py").write_text("note", encoding="ascii")
        case "unknown-file":
            (site / "demo" / "note.txt").write_text("手書き", encoding="utf-8")
        case "unknown-link":
            (tmp_path / "notes").mkdir()
            (site / "notes").symlink_to(tmp_path / "notes", target_is_directory=True)
        case "nested-git":
            (site / "demo" / ".git").mkdir()
        case "lib64-elsewhere":
            (root / "lib64").symlink_to(tmp_path, target_is_directory=True)

    assert lane_worktree_cleanup._registered_generated_directory(tmp_path, ".venv/") is expected
