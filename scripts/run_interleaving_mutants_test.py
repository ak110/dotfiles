import contextlib
import itertools
import pathlib
import subprocess
from collections.abc import Generator
from types import SimpleNamespace

import pytest
import run_interleaving_mutants as runner
from agent_toolkit._common.isolated_environment import is_development_session_name
from agent_toolkit._testing.interleaving_mutants import APPLIED

_CASES = runner.collect()
_MUTANT = _CASES[0].mutant
_APPLIED_LINE = f"{APPLIED}: {_MUTANT.name}\n"


@pytest.mark.parametrize(
    ("returncode", "output", "verdict", "expected"),
    [
        (1, _APPLIED_LINE + _MUTANT.violation + "\n1 failed", runner.Verdict.DETECTED, ""),
        (1, _APPLIED_LINE + "AttributeError\n1 failed", runner.Verdict.INCONCLUSIVE, "期待する性質の違反"),
        (0, _APPLIED_LINE + "6 passed", runner.Verdict.MISSED, "試験が通った"),
        (1, "1 failed", runner.Verdict.INCONCLUSIVE, "適用されなかった"),
        (1, "MissingTarget: 差し替え先がない", runner.Verdict.INCONCLUSIVE, "見つからない"),
        (2, _APPLIED_LINE + "Interrupted", runner.Verdict.INCONCLUSIVE, "終了コード2"),
        (None, _APPLIED_LINE, runner.Verdict.INCONCLUSIVE, "終わらなかった"),
    ],
)
def test_judge_counts_only_expected_violations_after_applying_the_mutant(
    returncode: int | None, output: str, verdict: runner.Verdict, expected: str
) -> None:
    actual, reason = runner.judge(_MUTANT, returncode, output)
    assert actual is verdict and (expected in reason if expected else not reason)


def test_every_exhaustive_check_defines_mutants_with_existing_targets() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--", "*_interleaving_test.py"], cwd=runner.ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert sorted(tracked) == sorted({case.path for case in _CASES})
    names = [case.mutant.name for case in _CASES]
    assert len(names) == len(set(names))
    for case in _CASES:
        case.check.check_targets()


def test_mutant_variables_reach_the_isolated_tests() -> None:
    for case in _CASES:
        names = [case.check.variable, *case.check.extended]
        assert not any(is_development_session_name(name) for name in names), names


def test_every_mutant_breaks_a_listed_property() -> None:
    for case in _CASES:
        assert case.mutant.breaks in case.properties
        assert len({item.name for item in case.properties}) == len(case.properties)


def test_list_shows_properties_and_mutants_without_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runner, "_check_mutants", lambda _selected: pytest.fail("一覧を出すだけの時に変異を当てた"))
    assert runner.main(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    checks = {case.path: case.properties for case in _CASES}
    assert len(lines) == len(_CASES) + len(checks) + sum(map(len, checks.values()))
    assert f"  変異{_MUTANT.name}: {_MUTANT.aim} → {_MUTANT.violation}" in lines
    for item in itertools.chain(*checks.values()):
        assert f"  性質「{item.name}」: {item.keeps} → 害: {item.harm}" in lines


def test_file_limits_the_list_and_rejects_an_unknown_file(capsys: pytest.CaptureFixture[str]) -> None:
    name = pathlib.PurePosixPath(_CASES[0].path).name
    assert runner.main(["--list", "--file", name]) == 0
    assert [line for line in capsys.readouterr().out.splitlines() if not line.startswith(" ")] == [_CASES[0].path]
    with pytest.raises(SystemExit) as raised:
        runner.main(["--list", "--file", "no_such_test.py"])
    assert raised.value.code == 2 and _CASES[0].path in capsys.readouterr().err


def test_unknown_name_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        runner.main(["no-such-mutant"])
    assert raised.value.code == 2
    assert "no-such-mutant" in capsys.readouterr().err


def test_slot_wait_precedes_both_mutant_watchdogs_and_the_measured_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = _CASES[:2]
    events: list[str] = []
    clock = 0.0

    @contextlib.contextmanager
    def hold(**_kwargs: object) -> Generator[None]:
        nonlocal clock
        assert not events
        clock += runner.TIMEOUT_SECONDS + 1
        events.append("acquired")
        yield
        events.append("released")

    def run(argv: list[str], *, env: dict[str, str], timeout: int, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal clock
        assert events[0] == "acquired" and "released" not in events
        mutant = next(case.mutant for case in cases if env.get(case.check.variable) == case.mutant.name)
        assert timeout == 600 and clock > timeout
        events.append(mutant.name)
        clock += 1
        return subprocess.CompletedProcess(argv, 1, f"{APPLIED}: {mutant.name}\n{mutant.violation}")

    monkeypatch.setattr(runner.short_pytest, "ancestor_slot_directory", lambda: None)
    monkeypatch.setattr(runner.execution_slot, "hold", hold)
    monkeypatch.setattr(runner.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock))
    assert runner.main([case.mutant.name for case in cases]) == 0
    assert events == ["acquired", *(case.mutant.name for case in cases), "released"]
    output = capsys.readouterr().out
    assert output.count("検出: ") == 2
    assert "未検出0件、判定不能0件、実行時間2.0秒" in output


def test_run_inside_the_slot_of_its_caller_does_not_wait_for_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(runner.short_pytest, "ancestor_slot_directory", lambda: tmp_path)
    monkeypatch.setattr(runner.execution_slot, "hold", lambda **_kwargs: pytest.fail("祖先の枠を持ったまま別の枠を待った"))
    monkeypatch.setattr(runner, "_check_mutants", len)
    assert runner.main([_MUTANT.name]) == 1


def test_cli_separates_timeout_and_launch_failure_from_undetected_mutant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expired, missed, unavailable = _CASES[:3]

    def run(case: runner.Case) -> tuple[int | None, str]:
        if case == expired:
            return None, ""
        if case == unavailable:
            raise OSError("試験用の起動エラー")
        assert case == missed
        return 0, f"{APPLIED}: {case.mutant.name}"

    monkeypatch.setattr(runner.execution_slot, "hold", lambda **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(runner, "_run", run)
    assert runner.main([case.mutant.name for case in (expired, missed, unavailable)]) == 1
    output = capsys.readouterr().out
    assert (
        f"title=総当たり試験の結果を判定できない::{expired.path}の変異{expired.mutant.name}: 600秒以内に試験が終わらなかった"
        in output
    )
    assert f"title=総当たり試験が変異を検出できない::{missed.path}の変異{missed.mutant.name}" in output
    assert "試験を起動できなかった: 試験用の起動エラー" in output
    assert "未検出1件、判定不能2件" in output


def test_checks_are_not_cut_by_the_usual_test_timeout() -> None:
    argv = _CASES[0].argv()
    assert f"--timeout={runner.TIMEOUT_SECONDS}" in argv and "-x" in argv
