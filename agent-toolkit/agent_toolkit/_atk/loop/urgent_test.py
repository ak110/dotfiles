"""スーパーバイザーが急ぎのWIの新着を見つける走査。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib

from agent_toolkit._atk.loop import urgent
from agent_toolkit._testing import git_repository


def _write(root: pathlib.Path, name: str, state: str, priority: str) -> pathlib.Path:
    path = root / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: awi\nstate: {state}\npriority: {priority}\n---\n\n# 表題\n", encoding="utf-8")
    return path


def test_only_unfinished_urgent_entries_are_found_and_edits_are_reread(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "20261201-000000-001.md", "inbox", "urgent")
    _write(tmp_path, "20261201-000000-002.md", "processing", "urgent")
    _write(tmp_path, "20261201-000000-003.md", "adopted", "urgent")
    normal = _write(tmp_path, "20261201-000000-004.md", "inbox", "normal")
    scan = urgent.UrgentScan()
    assert sorted(scan(tmp_path)) == ["20261201-000000-001.md", "20261201-000000-002.md"]

    normal.write_text(normal.read_text(encoding="utf-8").replace("normal", "urgent"), encoding="utf-8")
    stat = normal.stat()
    os.utime(normal, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert "20261201-000000-004.md" in scan(tmp_path), "優先を後から上げた項目も見つける"


def test_urgent_pushed_from_another_clone_is_found_before_the_idle_deadline(tmp_path: pathlib.Path) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "notes.git")
    sender = git_repository.init_repository(
        tmp_path / "sender", origin=str(remote), initial_branch="main", commit_message="initial"
    )
    git_repository.run_git(sender, "push", "--quiet", "-u", "origin", "main")
    watcher = tmp_path / "watcher"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(watcher))
    scan = urgent.UrgentScan(sync_remote=True)
    assert scan(watcher, now=0.0) == []

    _write(sender, "20261201-000000-001.md", "inbox", "urgent")
    legacy = sender / "inbox" / "20261130-000000-001.md"
    legacy.parent.mkdir()
    legacy.write_text("---\ntype: awi\n---\n\n# 旧配置の項目\n", encoding="utf-8")
    git_repository.commit_all(sender, "urgent")
    git_repository.run_git(sender, "push", "--quiet")
    pushed = git_repository.git_output(remote, "rev-parse", "HEAD")
    assert scan(watcher, now=10.0) == [], "同期の間隔の内側では取り込まない"
    os.utime(watcher / ".git" / "FETCH_HEAD", (0, 0))
    assert scan(watcher, now=urgent.SYNC_INTERVAL_SECONDS) == ["20261201-000000-001.md"]
    assert git_repository.git_output(remote, "rev-parse", "HEAD") == pushed, (
        "スーパーバイザーの走査は旧配置の移行や送信をしない"
    )
    assert (watcher / "inbox" / "20261130-000000-001.md").exists()
    assert urgent.SYNC_INTERVAL_SECONDS < 30 * 60, "オーケストレーターを起こす無変化の期限より前に届く"
