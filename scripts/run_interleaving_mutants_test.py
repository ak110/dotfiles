"""`run_interleaving_mutants`の判定と変異の一覧の試験。  pyfltr: allow-comment"""

import contextlib
import pathlib
import subprocess
from collections.abc import Generator
from types import SimpleNamespace

import pytest
import run_interleaving_mutants as runner
from agent_toolkit._common.isolated_environment import is_development_session_name
from agent_toolkit._testing.interleaving_mutants import APPLIED

_MUTANT = runner.MUTANTS[0]
_APPLIED_LINE = f"{APPLIED}: {_MUTANT.name}\n"


@pytest.mark.parametrize(
    ("returncode", "output", "verdict", "expected"),
    [
        (1, _APPLIED_LINE + _MUTANT.violation + "\n1 failed", runner.Verdict.DETECTED, ""),
        (1, _APPLIED_LINE + "AttributeError\n1 failed", runner.Verdict.INCONCLUSIVE, "期待する性質の違反"),
        (0, _APPLIED_LINE + "6 passed", runner.Verdict.MISSED, "検査が通った"),
        (1, "1 failed", runner.Verdict.INCONCLUSIVE, "適用されなかった"),
        (1, "MissingTarget: 差し替え先がない", runner.Verdict.INCONCLUSIVE, "差し替え先が見つからない"),
        (2, _APPLIED_LINE + "Interrupted", runner.Verdict.INCONCLUSIVE, "終了コード2"),
        (None, _APPLIED_LINE, runner.Verdict.INCONCLUSIVE, "終わらなかった"),
    ],
)
def test_judge_counts_only_expected_violations_after_applying_the_mutant(
    returncode: int | None, output: str, verdict: runner.Verdict, expected: str
) -> None:
    actual, reason = runner.judge(_MUTANT, returncode, output)
    assert actual is verdict and (expected in reason if expected else not reason)


def test_every_exhaustive_check_has_a_mutant() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--", "*_interleaving_test.py", "*/rotation_receipt_model_test.py"],
        cwd=runner.ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert sorted(tracked) == sorted({mutant.path for mutant in runner.MUTANTS})


def test_mutant_variables_reach_the_isolated_tests() -> None:
    """試験の隔離が変異と拡張の範囲の変数を除かず、各検査がその変数と変異の名前を定義している。  pyfltr: allow-comment"""
    for mutant in runner.MUTANTS:
        names = [mutant.variable, *dict(mutant.extended)]
        assert not any(is_development_session_name(name) for name in names), names
        source = (runner.ROOT / mutant.path).read_text(encoding="utf-8")
        assert f'"{mutant.variable}"' in source and f'"{mutant.name}"' in source, mutant


def test_unknown_name_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        runner.main(["no-such-mutant"])
    assert raised.value.code == 2
    assert "no-such-mutant" in capsys.readouterr().err


def test_slot_wait_precedes_both_mutant_watchdogs_and_the_measured_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mutants = runner.MUTANTS[:2]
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
        mutant = next(mutant for mutant in mutants if env.get(mutant.variable) == mutant.name)
        assert timeout == 600 and clock > timeout
        events.append(mutant.name)
        clock += 1
        return subprocess.CompletedProcess(argv, 1, f"{APPLIED}: {mutant.name}\n{mutant.violation}")

    monkeypatch.setattr(runner.short_pytest, "ancestor_slot_directory", lambda: None)
    monkeypatch.setattr(runner.execution_slot, "hold", hold)
    monkeypatch.setattr(runner.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock))
    assert runner.main([mutant.name for mutant in mutants]) == 0
    assert events == ["acquired", *(mutant.name for mutant in mutants), "released"]
    output = capsys.readouterr().out
    assert output.count("検出: ") == 2
    assert "未検出0件、判定不能0件、実行時間2.0秒" in output


def test_run_inside_the_slot_of_its_caller_does_not_wait_for_another(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(runner.short_pytest, "ancestor_slot_directory", lambda: tmp_path)
    monkeypatch.setattr(runner.execution_slot, "hold", lambda **_kwargs: pytest.fail("祖先の枠を持ったまま別の枠を待った"))
    monkeypatch.setattr(runner, "_check_mutants", len)
    assert runner.main([runner.MUTANTS[0].name]) == 1


def test_cli_separates_timeout_and_launch_failure_from_undetected_mutant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expired, missed, unavailable = runner.MUTANTS[:3]

    def run(mutant: runner.Mutant) -> tuple[int | None, str]:
        if mutant == expired:
            return None, ""
        if mutant == unavailable:
            raise OSError("試験用の起動エラー")
        assert mutant == missed
        return 0, f"{APPLIED}: {mutant.name}"

    monkeypatch.setattr(runner.execution_slot, "hold", lambda **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(runner, "_run", run)
    assert runner.main([expired.name, missed.name, unavailable.name]) == 1
    output = capsys.readouterr().out
    assert f"title=網羅検査の結果を判定できない::{expired.path}の変異{expired.name}: 600秒以内に検査が終わらなかった" in output
    assert f"title=網羅検査が変異を検出できない::{missed.path}の変異{missed.name}" in output
    assert "検査を起動できなかった: 試験用の起動エラー" in output
    assert "未検出1件、判定不能2件" in output


def test_checks_are_not_cut_by_the_usual_test_timeout() -> None:
    """変異で探索が長くなった試験が、通常の1件ごとの上限で落ちて判定不能にならない。  pyfltr: allow-comment"""
    argv = _MUTANT.argv()
    assert f"--timeout={runner.TIMEOUT_SECONDS}" in argv and "-x" in argv
