"""監督が急ぎのWIの新着を見つける走査。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib

from agent_toolkit._atk.loop import urgent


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
