"""`run_interleaving_mutants`の判定と変異の一覧の試験。  pyfltr: allow-comment"""

import subprocess

import pytest
import run_interleaving_mutants as runner
from agent_toolkit._common.isolated_environment import is_development_session_name
from agent_toolkit._testing.interleaving_mutants import APPLIED

_MUTANT = runner.MUTANTS[0]
_APPLIED_LINE = f"{APPLIED}: {_MUTANT.name}\n"


@pytest.mark.parametrize(
    ("returncode", "output", "expected"),
    [
        (1, _APPLIED_LINE + _MUTANT.violation + "\n1 failed", None),
        (1, _APPLIED_LINE + "AttributeError\n1 failed", "期待する性質の違反"),
        (0, _APPLIED_LINE + "6 passed", "検査が通った"),
        (1, "1 failed", "適用されなかった"),
        (1, "MissingTarget: 差し替え先がない", "差し替え先が見つからない"),
        (2, _APPLIED_LINE + "Interrupted", "終了コード2"),
        (None, _APPLIED_LINE, "終わらなかった"),
    ],
)
def test_judge_counts_only_expected_violations_after_applying_the_mutant(
    returncode: int | None, output: str, expected: str | None
) -> None:
    reason = runner.judge(_MUTANT, returncode, output)
    assert reason is None if expected is None else expected in (reason or "")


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
