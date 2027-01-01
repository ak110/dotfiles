import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane_merge_queue,
    lane_records,
    merge_queue_settings,
)
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _create_lane,
    _Flow,
    _implement,
)


def _submit(flow: _Flow, head: str, *options: str) -> list[str]:
    return ["lane", "submit", "--push", "--lane", "lane-01", "--repo", str(flow.repo), "--reviewed-head", head, *options]


def _finished(record: dict[str, Any]) -> list[str]:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["handoff"]["finished"]


def _bare_origin(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    bare = git_repository.init_bare_repository(flow.tmp / "lane-origin.git")
    git = lane_records.git
    monkeypatch.setattr(
        lane_records, "git", lambda repo, *argv: git(repo, *(str(bare) if value == "origin" else value for value in argv))
    )
    git(flow.repo, "push", "--quiet", str(bare), "HEAD:refs/heads/main")
    return bare


def _queued_lane_with_two_wis(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, dict[str, Any], pathlib.Path]:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    return first, second, record, bare


def _ready_handoff(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any], pathlib.Path, str, list[str]]:
    wi = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", wi)
    bare = _bare_origin(flow, monkeypatch)
    head = _implement(flow, record, wi)
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    args = _submit(flow, head, "--result", str(report))
    return wi, record, bare, head, args


def _delete(flow: _Flow, record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code, out, _ = flow.atk("lane", "delete", "--record", record["record_path"])
    return code, json.loads(out)


def _advance_base(flow: _Flow, bare: pathlib.Path, name: str, message: str = "feat: elsewhere") -> None:
    clone = flow.tmp / "elsewhere"
    git_repository.git_output(flow.tmp, "clone", "--quiet", "--branch", "main", str(bare), str(clone))
    (clone / name).parent.mkdir(parents=True, exist_ok=True)
    (clone / name).write_text("別の担当の変更\n", encoding="utf-8")
    git_repository.commit_all(clone, message)
    git_repository.git_output(clone, "push", "--quiet", "origin", "HEAD:refs/heads/main")


def _use_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)


def _states(flow: _Flow, wis: list[str]) -> list[str]:
    texts = [entries.entry_path(flow.notes, wi).read_text(encoding="utf-8") for wi in wis]
    return [(frontmatter.parse_frontmatter(text) or ({}, ""))[0]["state"] for text in texts]
