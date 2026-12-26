from __future__ import annotations

import errno
import os
import pathlib
import subprocess
from types import SimpleNamespace

import pytest

from agent_toolkit._atk.managed_temp import resources
from agent_toolkit._git import command as git_command


@pytest.mark.parametrize("kind", ["venv", "node", "rust", "cache"])
@pytest.mark.parametrize("state", ["unused", "missing-source", "busy", "unknown", "tracked", "link"])
def test_cleanup_selection_preserves_sources_and_live_resources(tmp_path, monkeypatch, kind, state):
    project = tmp_path / "owned"
    project.mkdir()
    name, source, marker = {
        "venv": ("custom-venv", "uv.lock", "pyvenv.cfg"),
        "node": ("node_modules", "package-lock.json", None),
        "rust": ("target", "Cargo.lock", None),
        "cache": ("custom-cache", None, "CACHEDIR.TAG"),
    }[kind]
    target = project / name
    target.mkdir()
    (project / "package.json").write_text("{}", encoding="utf-8")
    (project / "Cargo.toml").write_text("[package]", encoding="utf-8")
    if source is not None:
        (project / source).write_text("rebuild input", encoding="utf-8")
    if marker is not None:
        (target / marker).write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n" if kind == "cache" else "home=python\n",
            encoding="ascii",
        )
    if state == "missing-source":
        (project / source if source else target / marker).unlink()
    if state == "link":
        moved = tmp_path / "outside"
        target.rename(moved)
        target.symlink_to(moved, target_is_directory=True)
    if state == "tracked":
        (project / ".git").write_text("fixture", encoding="ascii")

        def git_result(argv, *_args, **_kwargs):
            stdout = {"rev-parse": "true\n\n", "ls-files": "tracked-source"}
            return subprocess.CompletedProcess(argv, 0, stdout[argv[0]])

        monkeypatch.setattr(resources.git_command, "run", git_result)
    removed: list[pathlib.Path] = []
    monkeypatch.setattr(resources, "shutil", SimpleNamespace(rmtree=removed.append))
    references = None if state == "unknown" else [project / "running.py"] if state == "busy" else []
    result = resources.cleanup_regenerable(project, references=lambda: references)
    assert removed == ([target] if state == "unused" else [])
    assert result["removed"] == [str(path) for path in removed]
    assert not any(item.get("failed") for item in result["retained"])
    if state in {"tracked", "link"}:
        assert result["retained"] and all(not item["retryable"] for item in result["retained"])
    elif state in {"busy", "unknown"}:
        assert result["retained"] and all(item["retryable"] for item in result["retained"])
    assert target.exists()


def _tagged_cache(path: pathlib.Path) -> pathlib.Path:
    path.mkdir(parents=True)
    (path / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
    return path


@pytest.mark.skipif(os.name != "posix", reason="Linuxのパス長上限と記述子からの相対照会を検証する")
def test_cleanup_keeps_unaddressable_branch_and_removes_ordinary_sibling(tmp_path: pathlib.Path) -> None:
    outside = _tagged_cache(tmp_path / "outside")
    area = tmp_path / "owned"
    area.mkdir()
    near = area
    target_length = os.pathconf(area, "PC_PATH_MAX") - 4
    while (remaining := target_length - len(os.fsencode(near))) > 0:
        length = min(240, remaining - 1)
        near /= "x" * (length - int(remaining - length == 2))
        near.mkdir()
    (area / "link").symlink_to(outside, target_is_directory=True)

    initial = resources.cleanup_regenerable(area, references=list)
    assert [row["path"] for row in initial["retained"]] == [str(area / "link")]

    branch = "beyond-path-max"
    fd = os.open(near, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.mkdir(branch, dir_fd=fd)
        with pytest.raises(OSError) as too_long:
            (near / branch).stat()
        assert too_long.value.errno == errno.ENAMETOOLONG
        removable = _tagged_cache(area / "cache")

        result = resources.cleanup_regenerable(area, references=list)

        assert result["removed"] == [str(removable)] and not removable.exists()
        assert branch in os.listdir(fd) and (outside / "CACHEDIR.TAG").exists()
        assert (area / "link").is_symlink()
        assert not any(row.get("failed") for row in result["retained"])
        held = [row for row in result["retained"] if row.get("path_limited")]
        assert len(held) == 1 and held[0]["path"] == str(near / branch)
    finally:
        os.close(fd)


@pytest.mark.parametrize("change", ["accessed", "modified"])
def test_only_reading_during_the_check_does_not_hold_the_cache(tmp_path: pathlib.Path, change: str) -> None:
    cache = _tagged_cache(tmp_path / "cache")
    os.utime(cache, (1_000_000_000, 1_700_000_000))

    def references() -> list[pathlib.Path]:
        if change == "accessed":
            os.utime(cache, ns=(1_800_000_000_000_000_000, cache.stat().st_mtime_ns))
        else:
            (cache / "added").touch()
        return []

    before = cache.stat()
    stamp = resources._marker_stamp

    def without_change_time(metadata: os.stat_result) -> tuple[int, ...]:
        # `os.utime`は、読むだけでは変わらない状態変更時刻も進める。 pyfltr: allow-comment(外部制約)
        return stamp(metadata)[:-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(resources, "_marker_stamp", without_change_time)
        result = resources.cleanup_regenerable(tmp_path, references=references)

    if change == "accessed":
        assert result["removed"] == [str(cache)] and not result["retained"]
    else:
        assert not result["removed"] and "変化した" in result["retained"][0]["reason"]
        assert cache.stat().st_mtime_ns != before.st_mtime_ns


@pytest.mark.parametrize("busy", [False, True])
def test_empty_git_markers_keep_outer_usage_scope(tmp_path: pathlib.Path, busy: bool) -> None:
    project = tmp_path / "trial"
    project.mkdir()
    marker = project / ".git"
    marker.mkdir()
    evidence = project / "review.md"
    evidence.write_text("keep", encoding="ascii")
    sibling = _tagged_cache(project / "cache")
    nested = _tagged_cache(project / "nested" / "cache")
    inner_marker = project / "nested" / ".git"
    inner_marker.mkdir()
    unmarked = _tagged_cache(tmp_path / "unmarked" / "cache")

    result = resources.cleanup_regenerable(tmp_path, references=lambda: [project / "running.py"] if busy else [])

    assert set(result["removed"]) == ({str(unmarked)} if busy else {str(unmarked), str(sibling), str(nested)})
    assert sibling.exists() == nested.exists() == busy
    assert not unmarked.exists()
    assert marker.is_dir() and inner_marker.is_dir()
    assert evidence.read_text(encoding="ascii") == "keep"
    assert {row["path"]: row["reason"] for row in result["retained"]} == (
        dict.fromkeys([str(sibling), str(nested)], "実行中プロセスが使用している") if busy else {}
    )


@pytest.mark.parametrize("gitfile", [False, True], ids=["directory", "gitfile"])
def test_outer_git_still_protects_tracked_unignored_and_live_caches(tmp_path: pathlib.Path, gitfile: bool) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    init = ["init", "--quiet"]
    if gitfile:
        init.extend(["--separate-git-dir", str(tmp_path / "gitdir")])
    git_command.run(init, project, check=True)
    nested = project / "trial"
    ignored = _tagged_cache(nested / "ignored")
    tracked = _tagged_cache(nested / "tracked")
    unignored = _tagged_cache(nested / "unignored")
    marker = nested / ".git"
    marker.mkdir()
    (project / ".gitignore").write_text("/trial/ignored/\n/trial/tracked/\n", encoding="ascii")
    git_command.run(["add", "--force", "--", "trial/tracked/CACHEDIR.TAG"], project, check=True)

    live = resources.cleanup_regenerable(project, references=lambda: [project / "running.py"])
    assert not live["removed"]
    assert any(row["path"] == str(ignored) and row["reason"] == "実行中プロセスが使用している" for row in live["retained"])
    result = resources.cleanup_regenerable(project, references=list)

    assert result["removed"] == [str(ignored)]
    assert not ignored.exists()
    assert tracked.is_dir() and unignored.is_dir() and marker.is_dir()
    assert {row["path"] for row in result["retained"]} == {str(tracked), str(unignored)}
    assert all(not row["retryable"] for row in result["retained"])


@pytest.mark.parametrize(
    "state", ["broken-directory", "unreadable", "dangling-link", "link-to-empty", "other-worktree", "dubious-owner"]
)
def test_uncertain_git_marker_never_uses_outer_ignore(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    git_command.run(["init", "--quiet"], project, check=True)
    (project / ".gitignore").write_text("/trial/cache/\n", encoding="ascii")
    target = _tagged_cache(project / "trial" / "cache")
    marker = target.parent / ".git"
    git_calls: list[tuple[str, pathlib.Path]] = []
    if state in {"dangling-link", "link-to-empty"}:
        destination = tmp_path / "not-git"
        if state == "link-to-empty":
            destination.mkdir()
        marker.symlink_to(destination, target_is_directory=True)
    elif state == "other-worktree":
        other = tmp_path / "other"
        (other / "cache").mkdir(parents=True)
        (other / ".gitignore").write_text("/cache/\n", encoding="ascii")
        git_command.run(["init", "--quiet"], target.parent, check=True)
        git_command.run(["config", "core.worktree", str(other)], target.parent, check=True)
    elif state == "dubious-owner":
        git_command.run(["init", "--quiet"], target.parent, check=True)
        (target.parent / ".gitignore").write_text("/cache/\n", encoding="ascii")
        run_git = git_command.run

        def dubious_owner(args, cwd, **kwargs):
            git_calls.append((args[0], cwd))
            if args[0] == "rev-parse" and cwd == target.parent:
                result = subprocess.CompletedProcess(
                    args, 128, "", f"fatal: detected dubious ownership in repository at '{cwd}'"
                )
                if kwargs.get("check"):
                    result.check_returncode()
                return result
            return run_git(args, cwd, **kwargs)

        monkeypatch.setattr(git_command, "run", dubious_owner)
    else:
        marker.mkdir()
        if state == "broken-directory":
            (marker / "not-git").touch()
        else:
            scandir = os.scandir

            def denied(path):
                if path == marker:
                    raise PermissionError("fixture: Git marker cannot be read")
                return scandir(path)

            monkeypatch.setattr(os, "scandir", denied)

    result = resources.cleanup_regenerable(project, references=list)

    assert not result["removed"]
    assert target.is_dir()
    assert len(result["retained"]) == 1
    retained = result["retained"][0]
    assert retained["path"] == str(target) and retained["retryable"] and retained["failed"]
    if state == "dubious-owner":
        assert git_calls == [("rev-parse", target.parent)]


@pytest.mark.parametrize("change", ["fill", "replace"])
def test_initially_empty_git_marker_is_rechecked_before_removal(tmp_path: pathlib.Path, change: str) -> None:
    marker = tmp_path / ".git"
    marker.mkdir()
    target = _tagged_cache(tmp_path / "cache")

    def references() -> list[pathlib.Path]:
        if change == "fill":
            (marker / "HEAD").touch()
        else:
            marker.rename(tmp_path / "former-git")
            marker.mkdir()
        return []

    result = resources.cleanup_regenerable(tmp_path, references=references)

    assert not result["removed"]
    assert target.is_dir()
    assert result["retained"] == [{"path": str(target), "reason": "確認中にGitの目印が変化した", "retryable": True}]
