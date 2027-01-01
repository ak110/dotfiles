import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
import runpy
import sqlite3
import sys
import time
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import peer_sessions, service_state, session_listing
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import lane_review_rounds
from agent_toolkit._common import agents_db, state_paths
from agent_toolkit._testing import work_entries, work_probe

_TREE = pathlib.Path(__file__).resolve().parents[1]

_SPAWN_BUDGETS = {
    "hook_pretooluse": (0, 1),
    "hook_posttooluse": (0, 1),
    "hook_posttooluse_delegated": (0, 1),
    "hook_sessionend": (0, 1),
    "atk_agents_list": (0, 1),
    "atk_wi_list": (5, 1),
    "atk_wi_show": (5, 1),
    "atk_wi_hold": (35, 19),
}

_LINUX_ONLY_BUDGETS = frozenset({"atk_wi_hold"})

_UNCHANGED_BUDGETS = {"serve_idle": ("readiness", "plan_scan")}


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(30.0, reason="代表入口1つを3段階の規模の合成環境で、それぞれ別プロセスとして起動する")
@pytest.mark.parametrize("entry", work_entries.ENTRIES, ids=lambda entry: entry.name)
def test_entry_work_matches_its_scale(entry: work_entries.Entry, tmp_path: pathlib.Path) -> None:
    series = work_entries.measure_series(entry, _TREE, tmp_path)
    work_entries.record(entry.name, "candidate", series)
    verdict = entry.judge(work_entries.counts_only(series))
    assert verdict.ok, f"{entry.name}: {verdict.detail}"
    repeated = {key: value for key in _UNCHANGED_BUDGETS.get(entry.name, ()) if (value := series[max(series)][key])}
    assert not repeated, f"{entry.name}: 何も変わらないのに計算し直した: {repeated}"
    if entry.name in _SPAWN_BUDGETS and (sys.platform != "win32" or entry.name not in _LINUX_ONLY_BUDGETS):
        spawn, processes = _SPAWN_BUDGETS[entry.name]
        largest = series[max(series)]
        assert largest["spawn"] <= spawn and largest["processes"] <= processes, (
            f"{entry.name}: 子孫の生成が予算（spawn {spawn}、Python {processes}）を超えた: {largest}"
        )


@pytest.mark.skipif(sys.platform != "linux", reason="書いた量を/procから読む")
@pytest.mark.timeout(120)
def test_serve_saves_no_unchanged_text_when_a_wi_and_a_conversation_progress(tmp_path: pathlib.Path) -> None:
    size = 200
    counts = work_entries.in_process("serve_progress", "serve_progress").measure(_TREE, tmp_path, size)
    assert 0 < counts["write_bytes"] < size * 16384, counts


def _add_reviewed_lanes(*lanes: str, cwd: str = "/work", created: str = "2026-12-01T00:00:00Z") -> None:
    head = "a" * 40
    returned = f"状態: completed\nレビューHEAD: {head}\n未解決の指摘数: 0\n再レビュー: 不要"
    row = {"status": "completed", "turn_seq": 1}
    codec = service_state._StateCodec()

    def saved(name: str, role: str, field: str) -> Mapping[str, Any]:
        resume = peer_sessions.SessionResumeState(
            name,
            cwd,
            None,
            None,
            "claude",
            created_at=created,
            task_role=role,
            prompt=f"実行せよ。\n入力:\n{field}\n",
        )
        return codec.encode(dataclasses.replace(resume, turn_seq=1, status="completed", final_responses=((1, returned),)))

    with agents_db.connect() as connection:

        def adopt(name: str, launcher: str | None, resume: Mapping[str, Any]) -> str:
            columns = {"owner_root": "root", "owner_writer": "writer", "cwd": cwd, "plugin_root": ""}
            return agents_db.adopt(connection, name, caller={}, resume=resume, row=row, launcher=launcher, **columns)

        for lane in lanes:
            first, following = (
                saved(f"{lane}-{part}", "exec.subagent.md", f"レーン識別子: {lane}") for part in ("first", "next")
            )
            agent = adopt(f"{lane}-first", "root", first)
            message = agents_db.insert_message(connection, agent, "replace", {"previous": {"resume": first, "row": row}})
            agents_db.consume(connection, [message])
            agents_db.update(connection, agent, conv_id=f"{lane}-next", resume=following)
            for part in ("first", "next"):
                name = f"{lane}-{part}-review"
                adopt(name, f"{lane}-{part}", saved(name, "exec-review.subagent.md", f"対象HEAD: {head}"))
            if lane.startswith("lane-past-"):
                adopt(lane + "-orphan", None, saved(lane + "-orphan", "exec-review.subagent.md", f"対象HEAD: {head}"))
                adopt(
                    lane + "-other",
                    "root",
                    saved(lane + "-other", "other.subagent.md", "補足: exec-review.subagent.md exec.subagent.md lane-current"),
                )


def _register_integrated_lanes(project: pathlib.Path, *lanes: str) -> None:
    directory = lane_records.record_directory(str(project / ".git"), "develop")
    directory.mkdir(parents=True)
    now = time.time()
    for lane in lanes:
        record = {
            "lane": lane,
            "repo": str(project),
            "branch": lane,
            "base_branch": "develop",
            "selection": {"lane_wis": ["20261001-000000-001.md"], "processed_wis": ["20261001-000000-001.md"]},
            "lane_started_at": datetime.datetime.fromtimestamp(now - 3600, tz=datetime.UTC).isoformat(),
            "ready": True,
            "integration": {"phase": "finalized", "finalization_values": {"completed_at": now - 60}},
            "record_path": str(directory / f"{lane}.json"),
        }
        (directory / f"{lane}.json").write_text(json.dumps(record), encoding="utf-8")


def test_recent_lane_summary_does_not_read_past_agents(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    recent = ("lane-recent-0", "lane-recent-1", "lane-recent-2")
    _register_integrated_lanes(tmp_path, *recent)
    _add_reviewed_lanes(*recent)
    series = {}
    past = 0
    for size in (5, 30):
        _add_reviewed_lanes(*(f"lane-past-{index}" for index in range(past, size)))
        past = size
        with work_probe.counting_queries() as counts, pytest.raises(SystemExit) as ended:
            atk.main(["wi", "process-loop", "snapshot", "--json"])
        assert ended.value.code == 0
        rows = json.loads(capsys.readouterr().out)["recent_integrated_lanes"]
        assert {row["lane"]: row["timeline"]["review_count"] for row in rows} == dict.fromkeys(recent, 2)
        assert counts["sql_rows"] >= len(recent) * 3, counts
        series[size] = counts
    verdict = work_probe.judge_constant(series)
    assert verdict.ok, verdict.detail


@pytest.mark.skipif(sys.platform == "win32", reason="ランチャーの共有依存環境のリンクはPOSIXの配置を前提にする")
@pytest.mark.timeout(120)
@pytest.mark.cpu_limit(10.0, reason="ランチャーとフック本体を別プロセスで起動する")
def test_launcher_starts_hook_without_a_second_launcher(tmp_path: pathlib.Path) -> None:
    work = work_entries.launcher_hook(_TREE, tmp_path)
    assert work.processes <= 2 and work.spawn <= 1, work


def test_linear_judge_accepts_required_full_processing() -> None:
    assert work_probe.judge_linear({10: {"open": 30}, 100: {"open": 300}, 300: {"open": 900}}).ok


def test_linear_judge_rejects_quadratic_growth() -> None:
    verdict = work_probe.judge_linear({10: {"open": 100}, 100: {"open": 10_000}, 300: {"open": 90_000}})
    assert not verdict.ok and "open" in verdict.detail


def test_constant_judge_rejects_unrelated_full_scan() -> None:
    verdict = work_probe.judge_constant({10: {"open": 5, "list_entries": 12}, 300: {"open": 5, "list_entries": 302}})
    assert not verdict.ok and "list_entries" in verdict.detail


def test_constant_judge_allows_declared_required_listing() -> None:
    series = {10: {"open": 5, "list_entries": 12}, 300: {"open": 5, "list_entries": 302}}
    assert work_probe.judge_constant(series, allow=("list_entries",)).ok


def test_base_judge_rejects_added_child_process() -> None:
    verdict = work_probe.judge_against_base({10: {"spawn": 0, "processes": 1}}, {10: {"spawn": 1, "processes": 2}})
    assert not verdict.ok and "spawn@10" in verdict.detail


def test_base_judge_rejects_worse_unit_cost_at_same_size() -> None:
    base = {100: {"open": 300, "write_bytes": 50_000}}
    assert not work_probe.judge_against_base(base, {100: {"open": 600, "write_bytes": 50_000}}).ok
    assert work_probe.judge_against_base(base, {100: {"open": 303, "write_bytes": 51_000}}).ok


def test_base_judge_ignores_metrics_the_old_version_lacks() -> None:
    assert work_probe.judge_against_base({10: {"open": 3}}, {10: {"open": 3, "list_entries": 40}}).ok


def test_time_judge_separates_load_from_slower_code() -> None:
    assert work_probe.judge_time([0.9, 1.1, 1.0], [1.05, 1.2, 0.95]).ok
    assert work_probe.judge_time([2.7, 3.3, 3.0], [3.1, 3.5, 2.9]).ok
    assert not work_probe.judge_time([0.9, 1.1, 1.0], [2.4, 2.6, 2.5]).ok


def test_time_judge_ignores_delays_on_one_side_only() -> None:
    base = [0.158, 0.143, 0.146, 0.155, 0.17]
    candidate = [0.16, 0.149, 0.294, 0.893, 0.675]
    assert work_probe.judge_time(base, candidate, slack=0.05).ok
    assert not work_probe.judge_time(base, [value * 3 for value in candidate], slack=0.05).ok


def test_time_judge_finds_slower_code_when_base_is_delayed() -> None:
    assert not work_probe.judge_time([1.0, 1.1, 4.0], [2.4, 2.5, 2.6]).ok


def test_cpu_only_regression_is_rejected_although_counts_match() -> None:
    counts = {100: {"open": 9, "list": 1, "spawn": 0}}
    assert work_probe.judge_against_base(counts, counts).ok
    assert not work_probe.judge_time([0.0030, 0.0034, 0.0032], [0.0098, 0.0101, 0.0105]).ok


@pytest.mark.real_host
@pytest.mark.skipif(sys.platform != "linux", reason="/procはLinuxだけが持つ")
def test_host_process_scan_is_judged_but_own_thread_reads_are_only_recorded() -> None:
    scenarios = runpy.run_path(str(work_entries.SCENARIOS))
    sys.addaudithook(scenarios["_hook"])
    with scenarios["_counting"]() as host:
        os.listdir("/proc")
        pathlib.Path("/proc/self/stat").read_bytes()
    with scenarios["_counting"]() as own:
        os.listdir("/proc/self/task")
        pathlib.Path("/proc/self/stat").read_bytes()
    assert (host["list_proc"], own["list_proc"], own["list_proc_self"], own["open_proc_self"]) == (1, 0, 1, 1)
    base = {100: {key: own[key] for key in scenarios["COUNT_KEYS"]}}
    jittered = {100: {**base[100], "list_proc_self": 7, "open_proc_self": 9}}
    assert work_probe.judge_against_base(base, jittered).ok
    rescanned = {100: {**base[100], "list_proc": base[100]["list_proc"] + 1}}
    assert not work_probe.judge_against_base(base, rescanned).ok


def test_rate_judge_rejects_frequent_host_scan() -> None:
    assert not work_probe.judge_rate({"list_proc": 16}, 2.0, {"list_proc": 1.5}).ok
    assert work_probe.judge_rate({"list_proc": 2}, 2.0, {"list_proc": 1.5}).ok


def test_missing_measurement_fails(tmp_path: pathlib.Path) -> None:
    with pytest.raises(work_probe.MissingMeasurement):
        work_probe.run([sys.executable, "-S", "-I", "-c", "pass"], workdir=tmp_path, env={}, cwd=tmp_path)


def test_import_path_listing_is_not_counted_as_entries(tmp_path: pathlib.Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    for index in range(50):
        (library / f"unrelated_{index}.txt").write_text("", encoding="utf-8")
    (library / "probe_target.py").write_text("", encoding="utf-8")
    listed = tmp_path / "listed"
    listed.mkdir()
    for index in range(7):
        (listed / f"{index}.txt").write_text("", encoding="utf-8")
    script = f"import sys, os\nsys.path.insert(0, {str(library)!r})\nimport probe_target\nos.listdir({str(listed)!r})\n"
    baseline = work_probe.run([sys.executable, "-c", "pass"], workdir=tmp_path / "base", env=dict(os.environ), cwd=tmp_path)
    work = work_probe.run([sys.executable, "-c", script], workdir=tmp_path / "work", env=dict(os.environ), cwd=tmp_path)
    assert work.list_entries == 7, work
    assert work.list - baseline.list == 1, (baseline, work)
    assert work.list_import > baseline.list_import, (baseline, work)

    metadata_script = (
        f"import importlib.metadata, sys\nsys.path.insert(0, {str(library)!r})\nlist(importlib.metadata.distributions())\n"
    )
    meta_work = work_probe.run(
        [sys.executable, "-c", metadata_script], workdir=tmp_path / "meta", env=dict(os.environ), cwd=tmp_path
    )
    assert meta_work.list == baseline.list, (baseline, meta_work)
    assert meta_work.list_import > baseline.list_import, (baseline, meta_work)

    scenario_script = (
        "import importlib.metadata, json, os, runpy, sys\n"
        f"scenarios = runpy.run_path({str(work_entries.SCENARIOS)!r})\n"
        "sys.addaudithook(scenarios['_hook'])\n"
        "with scenarios['_counting']() as counts:\n"
        f"    os.listdir({str(listed)!r})\n"
        f"    list(importlib.metadata.PathDistribution.discover(path=[{str(library)!r}]))\n"
        "print(json.dumps(counts))\n"
    )
    import json  # noqa: E401, PLC0415
    import subprocess

    completed = subprocess.run([sys.executable, "-c", scenario_script], capture_output=True, text=True, check=True)
    counts = json.loads(completed.stdout)
    assert counts["list"] == 1 and counts["list_entries"] == 7 and counts["list_import"] >= 1, counts

    opened = tmp_path / "opened.txt"
    opened.write_text("", encoding="utf-8")
    script += f"open({str(opened)!r}).close()\n"
    work = work_probe.run([sys.executable, "-c", script], workdir=tmp_path / "work2", env=dict(os.environ), cwd=tmp_path)
    assert work.open - baseline.open == 1, (baseline, work)
    assert work.open_import > baseline.open_import, (baseline, work)


def test_scale_judges_ignore_environment_dependent_import_opens() -> None:
    noisy = {
        10: {"open": 30, "open_import": 700, "list": 24, "list_import": 76},
        100: {"open": 300, "open_import": 600, "list": 24, "list_import": 76},
        300: {"open": 900, "open_import": 900, "list": 24, "list_import": 95},
    }
    assert work_probe.judge_linear(noisy).ok
    assert work_probe.judge_constant(
        {
            10: {"open": 5, "open_import": 600, "list": 24, "list_import": 76},
            300: {"open": 5, "open_import": 900, "list": 24, "list_import": 95},
        }
    ).ok
    assert work_probe.judge_against_base({10: {"open_import": 582}}, {10: {"open_import": 1332}}).ok
    assert not work_probe.judge_against_base({10: {"open_import": 600}}, {10: {"open_import": 1900}}).ok
    assert work_probe.judge_against_base({10: {"list_import": 76}}, {10: {"list_import": 200}}).ok
    assert not work_probe.judge_against_base({10: {"list_import": 76}}, {10: {"list_import": 300}}).ok


def test_archived_dependency_needs_no_history(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.wi import add_drafts, entries, readiness
    from agent_toolkit._atk.wi.constants import WI_STATES
    from agent_toolkit._atk.wi.entry_index import EntryIndex
    from agent_toolkit._common.wi_archive import Record, encode, ledger_path

    name = "20260101-000000-001.md"
    repo = "github.com/example/repo"
    metadata = {"state": "adopted", "type": "awi", "target_repo": repo, "proposal_id": "old"}
    record = Record(f"2026/01/{name}", "a" * 40, "b" * 40, metadata, False, None, "履歴")
    ledger = ledger_path(tmp_path, "202601")
    ledger.parent.mkdir()
    ledger.write_bytes(encode({name: record}))
    active = tmp_path / "2026/02/20260201-000000-001.md"
    active.parent.mkdir(parents=True)
    active.write_text(
        f"---\nstate: inbox\ntype: awi\ntarget_repo: {repo}\ndepends_on: [{name}]\n---\n# 依頼\n", encoding="utf-8"
    )
    snapshot = tuple(entries.iter_entries(tmp_path, WI_STATES, None, indexed=True, archive_states=("inbox",)))
    assert readiness.calculate_readiness(tmp_path, None, snapshot=snapshot).ready == (active.name,)
    assert [entry.path for entry in EntryIndex(tmp_path).scan(WI_STATES)[0]] == [active]
    assert add_drafts.registered_filename(tmp_path, "old") == name


def test_query_probe_detects_history_scanned_inside_join() -> None:
    series = {}
    for size in (5, 30):
        with work_probe.counting_queries() as counts, contextlib.closing(sqlite3.connect(":memory:")) as connection:
            row = connection.execute(
                """WITH history AS MATERIALIZED (SELECT value AS resume FROM json_each(?))
                SELECT count(*) FROM history h JOIN history other ON h.resume=other.resume
                WHERE json_extract(h.resume,'$.role') IS NOT NULL""",
                (json.dumps([{"role": str(i), "prompt": "a" * 1024} for i in range(size)]),),
            ).fetchone()
            assert row[0] == size
        series[size] = counts
    assert series[5]["sql_rows"] == series[30]["sql_rows"]
    assert not work_probe.judge_constant(series).ok


@pytest.mark.parametrize("entry", ["reviewed_heads", "agents_list"])
def test_past_agents_do_not_add_queries(tmp_path: pathlib.Path, entry: str) -> None:
    _add_reviewed_lanes("lane-current", cwd=str(tmp_path))
    with agents_db.connect() as connection:
        agent = agents_db.adopt(
            connection,
            "unread",
            caller={},
            resume={},
            row={"status": "completed", "turn_seq": 1},
            launcher="root",
            owner_root="root",
            owner_writer="writer",
            cwd="/work",
            plugin_root="",
        )
        agents_db.insert_message(connection, agent, "result", {"status": "completed"}, turn_seq=1)
    series = {}
    past = 0
    for size in (5, 30):
        _add_reviewed_lanes(
            *(f"lane-past-{index}" for index in range(past, size)), cwd=str(tmp_path), created="2026-12-01T08:59:59+09:00"
        )
        past = size
        with work_probe.counting_queries() as counts:
            if entry == "reviewed_heads":
                assert (
                    lane_review_rounds.reviewed_heads(
                        state_paths.state_dir(), "lane-current", tmp_path, datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
                    )
                    == ["a" * 40] * 2
                )
            else:
                groups = session_listing.list_groups(human=False, root_session_id="root", include_terminated=False)
                assert [(root, row["session_id"]) for root, rows in groups for row in rows] == [("root", agent)]
        assert counts["sql_rows"] > 0
        series[size] = counts
    verdict = work_probe.judge_constant(series)
    assert verdict.ok, verdict.detail


def test_review_selection_preserves_other_parents_and_previous_conversations(tmp_path: pathlib.Path) -> None:
    _add_reviewed_lanes("lane-other", cwd=str(tmp_path / "sub"))
    with agents_db.connect() as connection:
        source = connection.execute("SELECT resume,row FROM agents WHERE conv_id='lane-other-next-review'").fetchone()
        codec = service_state._StateCodec()
        original = codec.decode(json.loads(source["resume"]))
        assert isinstance(original, peer_sessions.SessionResumeState)
        row = json.loads(source["row"])
        for name, launcher in (("orphan", None), ("replaced", "outside")):
            resume = codec.encode(
                dataclasses.replace(
                    original,
                    session_id=name,
                    cwd="/outside" if launcher is None else str(tmp_path),
                    created_at="2026-12-01T00:00:01Z",
                    final_responses=(
                        (1, original.final_responses[0][1].replace("a" * 40, ("b" if launcher is None else "c") * 40)),
                    ),
                )
            )
            ident = agents_db.adopt(
                connection,
                name,
                caller={},
                resume=resume,
                row=row,
                launcher=launcher,
                owner_root="root",
                owner_writer="writer",
                cwd="/outside",
                plugin_root="",
            )
            agents_db.insert_message(connection, ident, "replace", {"previous": {"resume": resume, "row": row}})
            resume = codec.encode(
                dataclasses.replace(original, session_id=name + "-next", cwd="/outside", task_role="exec.subagent.md")
            )
            agents_db.update(connection, ident, conv_id=name + "-next", resume=resume)
    assert lane_review_rounds.reviewed_heads(
        state_paths.state_dir(), "other-name", tmp_path, datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
    ) == [c * 40 for c in "cbaa"]
