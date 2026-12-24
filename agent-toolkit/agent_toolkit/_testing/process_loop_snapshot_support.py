"""process-loopのsnapshotと処理量の試験が共有する、private-notesの履歴とレーン登録の準備。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import state_paths


def git(repo: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> None:
    merged = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        **(env or {}),
    }
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=merged)


def configure_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *repo_ids: str) -> list[pathlib.Path]:
    """巡回の対象としてリポジトリを登録する（省略時はdotfiles）。区分とレーン数は登録した対象ごとに数える。

    pyfltr: allow-comment
    """
    from agent_toolkit._testing import git_repository  # noqa: PLC0415

    repos = [
        path if (path / ".git").exists() else git_repository.init_repository(path, origin=f"https://{repo_id}.git")
        for repo_id in repo_ids or ("github.com/ak110/dotfiles",)
        for path in [tmp_path / repo_id.replace("/", "_")]
    ]
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({str(repo): {"edit": "allow", "path": str(repo), "process_loop": True} for repo in repos}),
    )
    return repos


def write_wi(path: pathlib.Path, *, frontmatter: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}\n", encoding="utf-8")


def init_notes(tmp_path: pathlib.Path, now: int) -> pathlib.Path:
    notes = tmp_path / "private-notes"
    notes.mkdir()
    git(notes, "init", "-b", "main")
    month = notes / "2026" / "12"

    normal_adopted = month / "20261207-100000-001.md"
    write_wi(
        normal_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox",
        body="# 通常AWI",
    )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "chore: add normal",
        env={"GIT_AUTHOR_DATE": f"@{now - 3600}", "GIT_COMMITTER_DATE": f"@{now - 3600}"},
    )
    write_wi(
        normal_adopted,
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted\ndepends_on:\n- 20261207-100100-001.md"
        ),
        body="# 通常AWI",
    )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "chore: process 20261207-100000-001.md (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 1200}", "GIT_COMMITTER_DATE": f"@{now - 1200}"},
    )

    merge_adopted = month / "20261207-100100-001.md"
    write_wi(
        merge_adopted,
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted\nsource: implement\nmerge_branch: feat/sample"
        ),
        body="# 束ねた代表",
    )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "chore: process 20261207-100100-001.md (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 7200}", "GIT_COMMITTER_DATE": f"@{now - 7200}"},
    )

    write_wi(
        month / "20261207-100150-002.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: adopted",
        body="# 通常AWIと報告UWIの同時採用",
    )
    uwi_adopted = month / "20261207-100150-001.md"
    write_wi(
        uwi_adopted,
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: adopted\nquestion_type: report",
        body="# 採用済みUWI",
    )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "chore: process 2 entries (adopted)",
        env={"GIT_AUTHOR_DATE": f"@{now - 900}", "GIT_COMMITTER_DATE": f"@{now - 900}"},
    )

    write_wi(
        month / "20261207-100200-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox",
        body="# 着手可能通常AWI",
    )
    write_wi(
        month / "20261207-100300-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\nmerge_branch: feat/pending",
        body="# 着手可能マージ用AWI",
    )
    write_wi(
        month / "20261207-100400-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: hold\nmerge_branch: feat/held",
        body="# 保留マージ用AWI",
    )
    write_wi(
        month / "20261207-100500-001.md",
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\ncooldown_until: '2026-12-10T00:00:00+00:00'"
        ),
        body="# 未来の冷却期限付きAWI",
    )
    write_wi(
        month / "20261207-100550-001.md",
        frontmatter=(
            "target_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\ncooldown_until: '2026-12-01T00:00:00+00:00'"
        ),
        body="# 期限切れの冷却期限付きAWI",
    )
    write_wi(
        month / "20261207-100600-001.md",
        frontmatter="target_repo: github.com/ak110/dotfiles\ntype: uwi\nstate: inbox\nquestion_type: pre_approval",
        body="# 未回答UWI\n\n## 質問\n確認\n\n## 回答\n",
    )
    git(notes, "add", ".")
    git(
        notes,
        "commit",
        "-m",
        "chore: add active items",
        env={"GIT_AUTHOR_DATE": f"@{now - 600}", "GIT_COMMITTER_DATE": f"@{now - 600}"},
    )
    return notes


def setup_supervisor_and_lanes(tmp_path: pathlib.Path, now: int, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    (repo,) = configure_repository(tmp_path, monkeypatch)
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    sup_dir = state_root / "process-loop" / "supervisor"
    sup_dir.mkdir(parents=True)
    events_dir = sup_dir / "events"
    events_dir.mkdir()
    event_body = events_dir / "1.md"
    event_body.write_text("turn ended", encoding="utf-8")
    os.utime(event_body, (now - 1800, now - 1800))

    supervisor_id = "sup-session-1"
    state = {
        "supervisor_id": supervisor_id,
        "orchestrator": "orch-session-2",
        "generation": 2,
        "last_wake_at": now - 3900,
        "pending": [
            {"id": "end-1", "session": "worker-1", "status": "completed", "body": str(event_body)},
            {"id": f"msg-{(now - 600) * 1_000_000_000}-1234", "text": "b"},
        ],
        "orchestrators": [
            {"session_id": "orch-session-1", "started_at": now - 9000, "predecessor": None},
            {"session_id": "orch-session-2", "started_at": now - 900, "predecessor": "orch-session-1"},
        ],
    }
    (sup_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    lanes_dir = lane_records.record_directory("/tmp/dotfiles/.git", "develop")
    lanes_dir.mkdir(parents=True)

    # 持ち主は割当のWIのリースで決まる。lane-04だけ別の会話がリースを持つ。  # pyfltr: allow-comment
    def current_leases(_notes: pathlib.Path, names: list[str]) -> dict[str, lease.Holder]:
        return {
            name: lease.Owner(
                id=name,
                host=lease.host_name(),
                kind=lease.Kind.PROCESS_LOOP,
                session="other-supervisor" if name == "20261207-100400-001.md" else supervisor_id,
                process=None,
                acquired=datetime.datetime.fromtimestamp(now, tz=datetime.UTC),
            )
            for name in names
            if name != "20261207-100700-001.md"
        }

    monkeypatch.setattr(lease, "current_leases", current_leases)
    reports_dir = lanes_dir / "reports"
    reports_dir.mkdir()

    started_iso = datetime.datetime.fromtimestamp(now - 5400, tz=datetime.UTC).isoformat()
    active_record = {
        "lane": "lane-01",
        "repo": "/tmp/dotfiles",
        "common_dir": lane_records.common(repo),
        "branch": "process-wi-lane-01",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100200-001.md", "20261207-100300-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
    }
    (lanes_dir / "lane-01.json").write_text(json.dumps(active_record), encoding="utf-8")
    (reports_dir / f"lane-01-{(now - 2400) * 1_000_000_000}-integration_ready.json").write_text("{}", encoding="utf-8")
    (reports_dir / f"lane-01-{(now - 300) * 1_000_000_000}-integration_ready.json").write_text("{}", encoding="utf-8")
    (reports_dir / f"lane-01-extra-{(now - 10) * 1_000_000_000}-plan_ready.json").write_text("{}", encoding="utf-8")

    finalized_record = {
        "lane": "lane-02",
        "repo": "/tmp/dotfiles",
        "common_dir": lane_records.common(repo),
        "branch": "process-wi-lane-02",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100000-001.md"], "processed_wis": ["20261207-100000-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
        "integration": {"phase": "finalized"},
    }
    (lanes_dir / "lane-02.json").write_text(json.dumps(finalized_record), encoding="utf-8")

    recovered_record = {
        "lane": "lane-03",
        "repo": "/tmp/dotfiles",
        "branch": "process-wi-lane-03",
        "base_branch": "develop",
        "selection": {"lane_wis": ["20261207-100200-001.md"]},
        "lane_started_at": started_iso,
        "ready": True,
        "recovery": {"phase": "done"},
    }
    (lanes_dir / "lane-03.json").write_text(json.dumps(recovered_record), encoding="utf-8")

    foreign_record = {
        **active_record,
        "lane": "lane-04",
        "branch": "process-wi-lane-04",
        "selection": {"lane_wis": ["20261207-100400-001.md"]},
    }
    (lanes_dir / "lane-04.json").write_text(json.dumps(foreign_record), encoding="utf-8")
    return sup_dir
