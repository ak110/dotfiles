import functools
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable

import pytest

from agent_toolkit._testing import work_entries, work_probe

pytestmark = [
    pytest.mark.perf_controls,
    pytest.mark.skipif(sys.platform == "win32", reason="仕事量の基準はLinuxで校正した"),
    pytest.mark.timeout(600),
    pytest.mark.cpu_limit(120.0, reason="旧バージョン・修正後・基点を、それぞれ複数の規模の合成環境で別プロセスとして起動する"),
]

_REPOSITORY = pathlib.Path(__file__).resolve().parents[2]
_CANDIDATE = _REPOSITORY / "agent-toolkit"
BASE_ENV = "AGENT_TOOLKIT_PERF_BASE"


@pytest.fixture(scope="module")
def trees(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], pathlib.Path]:
    destination = tmp_path_factory.mktemp("trees")
    return functools.cache(lambda revision: work_entries.extract_tree(_REPOSITORY, revision, destination))


def _series_verdict(scenario: str, judge: Callable[[work_probe.Series], work_probe.Verdict]):
    def measure(tree: pathlib.Path, workdir: pathlib.Path) -> work_probe.Verdict:
        series = {}
        for size in work_entries.SIZES:
            result = work_entries.scenario(tree, scenario, workdir / f"{scenario}-{size}", size)
            series[size] = work_entries.counts_only({size: _checked(result)})[size]
        work_entries.record(scenario, str(tree), series)
        return judge(series)

    return measure


def _checked(result: dict[str, object]) -> dict[str, float]:
    checks = result["checks"]
    assert isinstance(checks, dict) and all(checks.values()), f"必要な処理が行われなかった: {checks}"
    counts = result["counts"]
    assert isinstance(counts, dict)
    return counts


def _lifetime(tree: pathlib.Path, workdir: pathlib.Path) -> work_probe.Verdict:
    result = work_entries.scenario(tree, "lifetime", workdir / "lifetime", 0)
    counts = _checked(result)
    seconds = result["seconds"]
    assert isinstance(seconds, float)
    return work_probe.judge_rate(counts, seconds, {"list_proc": 1.5})


def _launcher(tree: pathlib.Path, workdir: pathlib.Path) -> work_probe.Verdict:
    work = work_entries.launcher_hook(tree, workdir / "launcher")
    return work_probe.Verdict(work.processes <= 2 and work.spawn <= 1, f"ランチャー経由のフック: {work}")


_CONTROLS = {
    "be220ecb1": _lifetime,
    "fc08c908a": _series_verdict("session_end", work_probe.judge_constant),
    "c089770dd": _launcher,
    "fbc3255e3": _series_verdict("managed_temp_startup", work_entries.STARTUP_JUDGE),
}


@pytest.mark.parametrize("fix", _CONTROLS)
def test_old_version_fails_and_fix_passes(fix: str, trees: Callable[[str], pathlib.Path], tmp_path: pathlib.Path) -> None:
    judge = _CONTROLS[fix]
    old = judge(trees(f"{fix}^"), tmp_path / "old")
    fixed = judge(trees(fix), tmp_path / "fixed")
    assert not old.ok, f"{fix}^ の性能の悪化を検出できなかった: {old.detail}"
    assert fixed.ok, f"{fix} の修正後が不合格になった: {fixed.detail}"


def _base_revision() -> str:
    if revision := os.environ.get(BASE_ENV):
        return revision
    return subprocess.run(
        ["git", "-C", str(_REPOSITORY), "merge-base", "HEAD", "origin/develop"],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()


def test_each_tree_runs_its_own_code(trees: Callable[[str], pathlib.Path], tmp_path: pathlib.Path) -> None:
    tree = trees(_base_revision())
    shown = subprocess.run(
        [sys.executable, "-c", "from agent_toolkit._atk import environment; print(environment.__file__)"],
        env=work_entries.tree_environment(tree, tmp_path),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert pathlib.Path(shown).is_relative_to(tree), shown


@pytest.mark.parametrize("entry", work_entries.ENTRIES, ids=lambda entry: entry.name)
def test_candidate_does_not_worsen_unit_cost_against_base(
    entry: work_entries.Entry, trees: Callable[[str], pathlib.Path], tmp_path: pathlib.Path
) -> None:
    revision = _base_revision()
    try:
        base, candidate = work_entries.compare_series(entry, trees(revision), _CANDIDATE, tmp_path)
    except work_entries.EntryUnavailable as error:
        pytest.skip(f"基点{revision}と比べられない（退行として扱わない）: {error}")
    work_entries.record(entry.name, revision, base)
    work_entries.record(entry.name, "candidate", candidate)
    verdict = work_probe.judge_against_base(work_entries.counts_only(base), work_entries.counts_only(candidate))
    assert verdict.ok, f"{entry.name}: {verdict.detail}"


_TIME_SLACK = {"seconds": 0.05, "cpu_seconds": 0.001}

_TIMED = tuple(entry.name for entry in work_entries.ENTRIES if entry.name not in work_entries.IN_PROCESS)


@pytest.mark.parametrize(
    ("name", "metric"),
    [*((name, "seconds") for name in _TIMED), *((name, "cpu_seconds") for name in sorted(work_entries.IN_PROCESS))],
)
def test_candidate_time_against_base(
    name: str, metric: str, trees: Callable[[str], pathlib.Path], tmp_path: pathlib.Path
) -> None:
    entry = next(item for item in work_entries.ENTRIES if item.name == name)
    base_tree = trees(_base_revision())
    size = work_entries.SIZES[1]
    try:
        work_entries.require_comparable(entry, base_tree, _CANDIDATE)
    except work_entries.EntryUnavailable as error:
        pytest.skip(f"基点と比べられない（退行として扱わない）: {error}")
    base: list[float] = []
    candidate: list[float] = []
    for index in range(5):
        for side in ("base", "candidate"):
            (tmp_path / f"{side}-{index}").mkdir()
        try:
            base.append(entry.measure(base_tree, tmp_path / f"base-{index}", size)[metric])
        except work_entries.EntryUnavailable:
            pytest.skip("基点にこの入口が無い（旧バージョンの起動不能は退行として扱わない）")
        candidate.append(entry.measure(_CANDIDATE, tmp_path / f"candidate-{index}", size)[metric])
    work_entries.record(f"{name}:{metric}", "base-vs-candidate", {"base": base, "candidate": candidate})
    verdict = work_probe.judge_time(base, candidate, slack=_TIME_SLACK[metric])
    assert verdict.ok, f"{name}: {verdict.detail}"
