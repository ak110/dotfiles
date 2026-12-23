from __future__ import annotations

import datetime
import json
from pathlib import Path

from agent_toolkit._atk.loop import supervisor_records
from efficiency_metrics import exhaustion, metrics


def test_exhaustion_retries_restart_and_open_end() -> None:
    state = supervisor_records.State("test")
    for at, causes in [(0, ["予算", "上限"]), (12, ["予算", "上限"]), (30, []), (40, ["予算"])]:
        supervisor_records.record_exhaustion(state, at, causes)
        state = supervisor_records.State(**json.loads(json.dumps(vars(state))))
    assert len(state.exhaustion) == 3
    assert exhaustion(state.exhaustion, 10, 50) == {"seconds": 30, "overlapping_seconds_by_cause": {"予算": 30, "上限": 20}}
    supervisor_records.record_exhaustion(state, 60, [])
    assert exhaustion(state.exhaustion, 0, 90)["seconds"] == 50


def test_efficiency_uses_only_headers(tmp_path: Path) -> None:
    directory = tmp_path / "2026" / "12"
    directory.mkdir(parents=True)
    until = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC)

    def report():
        return metrics(tmp_path, tmp_path / "missing", until - datetime.timedelta(days=7), until)

    def add(number: int, extra: str, state: str = "adopted") -> str:
        name = f"20261202-000000-{number:03d}.md"
        (directory / name).write_text(
            f"---\ntype: awi\nstate: {state}\nsource: process-loop\n{extra}\n---\nkind: feature\n", encoding="utf-8"
        )
        return name

    add(1, "cooldown_count: 1", "inbox")
    add(92, "kind: bug\nobserves: 20260101-000000-001.md")
    assert not report()["stalled"] and not report()["bugs_exceed_features"]
    add(3, "")
    assert report()["bugs_exceed_features"]
    add(4, "kind: feature")
    assert not report()["bugs_exceed_features"]
    add(5, "kind: bug\nadopted_components: [toolkit, toolkit]")
    name = add(6, "cooldown_count: 2", "inbox")
    result = report()
    assert result["adopted"] == {"bug": 1, "feature": 1, "unknown": 1}
    assert result["bugs_exceed_features"]
    assert result["stalled"] == [{"wi": name, "state": "inbox", "cooldown_count": 2}]
    assert {"source": "process-loop", "component": "toolkit", "count": 1} in result["top_bug_groups_including_unknown"]


def test_a_bundled_request_is_counted_once_and_a_solo_merge_counts(tmp_path: Path) -> None:
    directory = tmp_path / "2026" / "12"
    directory.mkdir(parents=True)
    until = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC)
    bundle = "20261202-000000-002.md"
    for name, extra in {
        "20261202-000000-001.md": f"depends_on: [{bundle}]",
        bundle: "source: implement\nmerge_branch: bundle",
        "20261202-000000-003.md": "source: implement\nmerge_branch: solo",
        # 引き渡した通常のAWIと、それに後から依存したAWIは、束ねた組ではない。  pyfltr: allow-comment
        "20261202-000000-004.md": "source: agent\nmerge_branch: handoff/lane-01",
        "20261202-000000-005.md": "depends_on: [20261202-000000-003.md, 20261202-000000-004.md]",
    }.items():
        (directory / name).write_text(f"---\ntype: awi\nstate: adopted\nkind: bug\n{extra}\n---\n", encoding="utf-8")
    result = metrics(tmp_path, tmp_path / "missing", until - datetime.timedelta(days=7), until)
    assert result["adopted"]["bug"] == 4


def test_legacy_names_and_deferral_states(tmp_path: Path) -> None:
    directory = tmp_path / "2026" / "12"
    directory.mkdir(parents=True)
    until = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC)
    state = tmp_path / "state.json"
    for name, stamp in [
        ("old", ""),
        ("within", "2026-12-07T00:00:00Z"),
        ("outside", "2026-12-08T00:00:00Z"),
        ("20261203-120000-001", ""),
    ]:
        (directory / f"{name}.md").write_text(
            f"---\ntype: awi\nstate: adopted\nkind: bug\nadopted_at: '{stamp}'\n---\n", encoding="utf-8"
        )
    for status in ("inbox", "processing", "hold"):
        (directory / f"{status}.md").write_text(f"---\ntype: awi\nstate: {status}\ncooldown_count: 2\n---\n", encoding="utf-8")
    for hours, recent in [(144, 0), (1, 60)]:
        start = until.timestamp() - hours * 3600
        events = [{"at": start, "causes": ["予算"]}, {"at": start + 60, "causes": []}]
        state.write_text(json.dumps({"exhaustion": events}), encoding="utf-8")
        result = metrics(tmp_path, state, until - datetime.timedelta(days=7), until)
        assert result["adopted"]["bug"] == 2
        assert result["undated_adoptions"] == ["old.md"]
        assert {item["state"] for item in result["stalled"]} == {"hold", "processing", "inbox"}
        assert result["exhaustion"]["seconds"] == 60
        assert result["last_3h_exhaustion"]["seconds"] == recent


def test_claude_quota_block_adds_to_exhaustion(tmp_path: Path) -> None:
    from agent_toolkit._common import claude_quota_guard

    directory = tmp_path / "2026" / "12"
    directory.mkdir(parents=True)
    until = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.UTC)
    since = until - datetime.timedelta(days=1)
    state_dir = tmp_path / "state"
    block_start = (until - datetime.timedelta(hours=1)).timestamp()
    block_end = (until - datetime.timedelta(minutes=30)).timestamp()
    claude_quota_guard.record_quota_block(block_start, block_end, state_root=state_dir)
    claude_quota_guard.record_quota_block(block_start + 60, block_end, state_root=state_dir)
    result = metrics(tmp_path, tmp_path / "missing", since, until, state_dir=state_dir)
    assert result["exhaustion"]["seconds"] == 1800.0
    assert result["exhaustion"]["overlapping_seconds_by_cause"][claude_quota_guard.BLOCK_CAUSE] == 1800.0
    assert result["last_3h_exhaustion"]["seconds"] == 1800.0
