"""公開前の性能回帰検査（現行版）。代表入口の仕事量を小・中・大の規模で数え、件数に見合わない増加を止める。

仕事量は監査フックで数えるファイルを開いた回数・列挙・子プロセスの生成で、ホストの負荷に左右されない。
旧版5対照と基点の版との単価の比較は、全履歴が要るため`perf_regression_controls_test.py`が担う。
設計は`docs/development/design-performance-regression.md`にある。
"""

import os
import pathlib
import runpy
import sys

import pytest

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
    # 2026-12-07の実測（Linux）。gitの起動とcommitのhook（atkのhookを含む）の合計。
    "atk_wi_hold": (35, 19),
}
"""入口名 → (子の生成の回数, 起動されたPythonのプロセス数)の上限。

フック本体とCLIの読み取りは子を起動しない。`wi hold`はキューのcommitでgitとcommitのhookを起動する。
予算を増やす変更は、増えた起動と必要な理由をここへ記録する。
"""

_LINUX_ONLY_BUDGETS = frozenset({"atk_wi_hold"})
"""Linuxの実測で決めた予算。Windowsはcommitのhookの起動形が異なるため、規模の判定と記録だけを行う。"""

_UNCHANGED_BUDGETS = {"serve_idle": ("readiness", "markdown", "plan_scan")}
"""何も変わらない間は1回も行わない計算。件数の規模の判定は、件数によらず毎回行う計算を通すため別に確かめる。

pyfltr: allow-comment"""


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(30.0, reason="代表入口1つを3段階の規模の合成環境で、それぞれ別プロセスとして起動する")
@pytest.mark.parametrize("entry", work_entries.ENTRIES, ids=lambda entry: entry.name)
def test_entry_work_matches_its_scale(entry: work_entries.Entry, tmp_path: pathlib.Path) -> None:
    """無関係な件数で仕事量が増えず、必要な全件処理は線形に留まり、子孫の生成が予算内にある。"""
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


@pytest.mark.skipif(sys.platform == "win32", reason="ランチャーの共有依存環境のリンクはPOSIXの配置を前提にする")
@pytest.mark.timeout(120)
@pytest.mark.cpu_limit(10.0, reason="ランチャーとフック本体を別プロセスで起動する")
def test_launcher_starts_hook_without_a_second_launcher(tmp_path: pathlib.Path) -> None:
    """ランチャー経由のフックは、ランチャーとフック本体の2つのPythonだけを起動する（c089770ddの二重起動を戻さない）。"""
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
    """別の負荷で基点も候補も遅い時は通し、同じ負荷の下で候補だけが遅い時は止める。"""
    assert work_probe.judge_time([0.9, 1.1, 1.0], [1.05, 1.2, 0.95]).ok
    assert work_probe.judge_time([2.7, 3.3, 3.0], [3.1, 3.5, 2.9]).ok
    assert not work_probe.judge_time([0.9, 1.1, 1.0], [2.4, 2.6, 2.5]).ok


def test_cpu_only_regression_is_rejected_although_counts_match() -> None:
    """回数（開く・列挙・子の生成）が基点と同じでも、CPUの単価だけが悪化した候補は止める。"""
    counts = {100: {"open": 9, "list": 1, "spawn": 0}}
    assert work_probe.judge_against_base(counts, counts).ok
    assert not work_probe.judge_time([0.0030, 0.0034, 0.0032], [0.0098, 0.0101, 0.0105]).ok


@pytest.mark.real_host
@pytest.mark.skipif(sys.platform != "linux", reason="/procはLinuxだけが持つ")
def test_host_process_scan_is_judged_but_own_thread_reads_are_only_recorded() -> None:
    """周期処理が/proc直下の列挙（全プロセスの走査）へ戻れば止め、自プロセスの/proc/self/taskの揺れでは止めない。"""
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
    """入口が計測の結果を残さない（監査フックが入らない起動）場合は、合格にせず失敗させる。"""
    with pytest.raises(work_probe.MissingMeasurement):
        work_probe.run([sys.executable, "-S", "-I", "-c", "pass"], workdir=tmp_path, env={}, cwd=tmp_path)


def test_import_path_listing_is_not_counted_as_entries(tmp_path: pathlib.Path) -> None:
    """importが`sys.path`を列挙した項目は数えず、入口自身の列挙だけを数える。  pyfltr: allow-comment

    その項目数は件数ではなく実行環境（作業ツリーや依存の配置）の中身で決まる。
    2026-12-08のCI（run 48048060045）では`atk_wi_list`の項目数が列挙の回数は同じまま約400揺れ、規模の判定が失敗した。
    """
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

    # 同一プロセス計測（work_scenarios）でもimport機構の列挙がlistでなくlist_importへ分離される。  # pyfltr: allow-comment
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
    """importの`open`とディレクトリ列挙は実行環境で揺れるため、件数の規模の判定に使わない。  pyfltr: allow-comment

    2026-12-08のWindowsのCI（run 48021856591）では`atk_wi_list`の`open`が件数10の時だけ約100多く、規模の判定が失敗した。
    2026-12-17の並列CI（run 49961851446）でもimport機構の列挙回数が揺れて`list`が増えた。
    """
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
    from agent_toolkit._atk.serve.entry_index import EntryIndex
    from agent_toolkit._atk.wi import add_drafts, entries, readiness
    from agent_toolkit._atk.wi.constants import WI_STATES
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
