"""lane cleanupが無視対象・準備出力・teardownを、生成物と手書きのデータに分けて扱う契約を検証する。  pyfltr: allow-comment"""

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

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session, lane, lane_activity, managed_temp
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _legacy
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, _selection


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


@pytest.mark.parametrize("operation", ["delete", "exit"])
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
    operation: str,
    output: str,
) -> None:
    commands = tmp_path / "commands.json"
    commands.write_text(
        json.dumps({"delete": [sys.executable, "-c", "import shutil,sys;shutil.rmtree(sys.argv[1])", "{worktree}/" + output]}),
        encoding="utf-8",
    )
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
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
        if operation == "exit":
            patch.setattr(agents_exit_session, "request_termination", lambda **_kwargs: ("unsupported", None))
            with pytest.raises(SystemExit) as ended:
                atk.main(["agents-exit-session"])
            code = ended.value.code
            observed = capsys.readouterr()
            deleted, stderr = json.loads(observed.out)["lane_cleanup"], observed.err
        else:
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
def test_delete_protects_git_content_before_project_teardown(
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
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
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
        assert code == 1, stderr
        assert "未commitまたは未追跡" in result["retained"][0]["reason"]
        assert not marker.exists()
        assert payload.read_text(encoding="utf-8") == "未保存の成果"
        assert pathlib.Path(record["record_path"]).exists()
    finally:
        folder.chmod(0o700)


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
    """固有撤去の未設定・失敗・撤去漏れは資源を保持し、原因解消後の同じdeleteで再開する。  pyfltr: allow-comment"""
    script = tmp_path / "delete.py"
    script.write_text("raise SystemExit(7)\n" if teardown == "failure" else "pass\n", encoding="utf-8")
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"delete": [sys.executable, str(script), "{worktree}/data"]}), encoding="utf-8")
    extra = ("--commands-file", str(commands)) if teardown != "none" else ()
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys, *extra)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text("/data/\n", encoding="utf-8")
    git_repository.commit_all(worktree, "生成物を無視する")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    foreign = worktree / "data" / "mysql"
    foreign.mkdir(parents=True)
    (foreign / "payload").write_text("生成物", encoding="utf-8")
    original_owner_check = lane.temp_permissions._require_owner  # noqa: SLF001  # pylint: disable=protected-access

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
    git_repository.commit_all(repo, "撤去hookと無視対象を保存")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected)
    assert code == 0, stderr
    foreign = destination / "data" / "mysql"
    foreign.mkdir(parents=True)
    (foreign / "payload").write_text("生成物", encoding="utf-8")
    _legacy(record)

    original_owner_check = lane.temp_permissions._require_owner  # noqa: SLF001  # pylint: disable=protected-access

    def require_owner(metadata: os.stat_result, path: pathlib.Path | str) -> None:
        if pathlib.Path(path) == foreign:
            raise managed_temp.ManagedTempError("所有者が異なる: mysql (uid=999)")
        original_owner_check(metadata, path)

    monkeypatch.setattr(lane.temp_permissions, "_require_owner", require_owner)
    code, recovered, stderr = _invoke(capsys, "recover", "--session-id", "lane-test-session")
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
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    locked = worktree / "foreign-owner"
    locked.mkdir()
    payload = locked / "payload"
    payload.write_text("保持する成果", encoding="utf-8")
    metadata = locked.lstat()
    foreign_uid = metadata.st_uid + 1
    locked.chmod(0)
    if operation == "recover":
        _legacy(record)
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
            code, result, stderr = _invoke(capsys, operation, "--session-id", "lane-test-session")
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
    """固有撤去の失敗後も資源と記録を失わず、成功後の回収へ進める。  pyfltr: allow-comment"""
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
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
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
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys, "--commands-file", str(commands))
    code, held, _stderr = _invoke(capsys, "delete")
    assert code == 1 and "worktreeの登録" in held["retained"][0]["reason"]
    worktree = pathlib.Path(record["worktree"])
    assert worktree.is_dir() and pathlib.Path(record["record_path"]).is_file()
    git_repository.run_git(worktree, "switch", record["branch"])
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert "different" in git_repository.git_output(repo, "branch", "--format=%(refname:short)").splitlines()


@pytest.mark.parametrize("kind", ["plain", "generated", "mixed", "nested-note", "recorded-share", "edited-share"])
@pytest.mark.cpu_limit(2.0, reason="登録済みレーンを実Gitの無視設定と公開CLIで削除か保持する。")
def test_selected_lane_retains_unknown_ignored_directory(tmp_path, monkeypatch, capsys, kind):
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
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
    if kind in {"generated", "recorded-share"}:
        assert status == 0 and result["removed"] == ["lane-01"], stderr
        assert not root.exists()
    else:
        assert status == 1 and "無視対象" in result["retained"][0]["reason"], stderr
        assert item.is_file()


def _testscope_records(root: pathlib.Path) -> pathlib.Path:
    """testscope・pyfltr・試験補助が記録の実行で`.testscope/`へ書くファイルを、同じ名前と形で置く。  pyfltr: allow-comment"""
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
        "testscope-edited",
        "pyfltr-edited",
        "compiled-catalog",
        "same-stem-config",
        "named-config",
    ],
)
@pytest.mark.cpu_limit(2.0, reason="統合済みレーンを実Gitの無視規則と公開CLIで削除か保持する。")
def test_integrated_lane_removes_test_records_and_keeps_unidentified_data(tmp_path, monkeypatch, capsys, idle_lane, kind):
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    root = pathlib.Path(record["worktree"])
    locales = root / "tests" / "fixtures" / "locales" / "ja" / "LC_MESSAGES"
    locales.mkdir(parents=True)
    (locales / "messages.po").write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
    (root / "settings.toml").write_text("[tool]\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.mo\n.testscope/\n*.json\n/settings.yaml\n", encoding="utf-8")
    git_repository.commit_all(root, "翻訳と無視規則")
    git_repository.run_git(repo, "merge", "--ff-only", record["branch"])
    records = _testscope_records(root)
    kept, reported = {
        "testscope": (None, ""),
        "testscope-note": (records / "notes.json", ".testscope/"),
        "testscope-edited": (records / "lastfailed.json", ".testscope/"),
        "pyfltr-edited": (records / "pyfltr.json", ".testscope/"),
        "compiled-catalog": (locales / "messages.mo", "tests/fixtures/locales/ja/LC_MESSAGES/messages.mo"),
        "same-stem-config": (root / "settings.json", "settings.json"),
        "named-config": (root / "settings.yaml", "settings.yaml"),
    }[kind]
    if kept is not None:
        kept.write_text('{"note": "手書きのデータ"}', encoding="utf-8")

    status, result, stderr = _invoke(capsys, "delete")

    if kept is None:
        assert status == 0 and result["removed"] == ["lane-01"], stderr
        assert not root.exists()
    else:
        assert status == 1, stderr
        assert result["retained"][0]["reason"] == f"Gitの無視対象または新たな変更がある: {reported}"
        assert kept.is_file()


def test_packaged_cleanup_preserves_projection_without_manifest(tmp_path):
    from agent_toolkit._atk import lane_worktree_cleanup  # pylint: disable=import-outside-toplevel

    root = tmp_path / "agent-toolkit-codex"
    root.mkdir()
    (root / "GENERATED.md").write_text("# 自動生成ファイル\n", encoding="utf-8")
    assert not lane_worktree_cleanup._registered_generated_directory(tmp_path, root.name + "/")  # pylint: disable=protected-access
