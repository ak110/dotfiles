import types

import pytest

from agent_toolkit._testing.interleaving_mutants import APPLIED, MissingTarget, Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property

_VARIABLE = "AGENT_TOOLKIT_EXAMPLE_INTERLEAVINGS_MUTANT"
_OWNER = types.SimpleNamespace(double=lambda value: value * 2, triple=lambda value: value * 3)
_EXACT = Property("足さない", "値を足さない", "数が合わない")


def _mutants(*tests: str, attribute: str = "double") -> Mutants:
    swaps = tuple(Swap(_OWNER, name, lambda real: lambda value: real(value) + 1) for name in (attribute, "triple"))
    return Mutants(_VARIABLE, (Mutant("example", "1を足す。", _EXACT, swaps, tests),))


@pytest.fixture(autouse=True)
def _no_mutant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_VARIABLE, raising=False)


def test_undefined_name_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_VARIABLE, "typo")
    with pytest.raises(ValueError, match="typo"):
        _mutants().selected()


@pytest.mark.parametrize("position", ["first", "second"])
@pytest.mark.parametrize(
    ("tests", "applied"),
    [
        ((), {"first", "second"}),
        (("test_mutant_wraps_the_originals_only_in_its_tests",), {"first", "second"}),
        (("test_mutant_wraps_the_originals_only_in_its_tests[one-first]",), {"first"}),
    ],
    ids=["all", "function", "one"],
)
def test_mutant_wraps_the_originals_only_in_its_tests(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tests: tuple[str, ...],
    applied: set[str],
    position: str,
) -> None:
    monkeypatch.setenv(_VARIABLE, "example")
    monkeypatch.setattr("agent_toolkit._testing.interleaving_mutants._announced", set())
    _mutants(*tests).apply(request)
    expected = position in applied
    assert (_OWNER.double(1), _OWNER.triple(1)) == ((3, 4) if expected else (2, 3))
    assert capsys.readouterr().out.count(f"{APPLIED}: example") == expected


def test_run_without_a_mutant_finds_renamed_targets_and_tests(request: pytest.FixtureRequest) -> None:
    _mutants(request.node.name, "test_mutant_wraps_the_originals_only_in_its_tests[one-first]").apply(request)
    with pytest.raises(MissingTarget, match="renamed"):
        _mutants(attribute="renamed").apply(request)
    with pytest.raises(MissingTarget, match=r"test_renamed\[one\]"):
        _mutants("test_renamed[one]").apply(request)
    assert (_OWNER.double(1), _OWNER.triple(1)) == (2, 3)


def test_missing_target_fails_when_the_mutant_is_applied(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_VARIABLE, "example")
    with pytest.raises(MissingTarget, match="renamed"):
        _mutants(attribute="renamed").apply(request)
