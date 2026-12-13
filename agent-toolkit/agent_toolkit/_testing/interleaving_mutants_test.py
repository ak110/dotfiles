import types

import pytest

from agent_toolkit._testing import interleaving_mutants


def test_selected_rejects_undefined_names(monkeypatch: pytest.MonkeyPatch) -> None:
    variable = "AGENT_TOOLKIT_EXAMPLE_INTERLEAVINGS_MUTANT"
    monkeypatch.delenv(variable, raising=False)
    assert not interleaving_mutants.selected(variable, ("known",))
    monkeypatch.setenv(variable, "known")
    assert interleaving_mutants.selected(variable, ("known",)) == "known"
    monkeypatch.setenv(variable, "typo")
    with pytest.raises(ValueError, match="typo"):
        interleaving_mutants.selected(variable, ("known",))


def test_replace_wraps_the_original_and_announces_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    owner = types.SimpleNamespace(double=lambda value: value * 2)
    for _ in range(2):
        interleaving_mutants.replace(monkeypatch, owner, "double", "example-wrap", lambda real: lambda value: real(value) + 1)
    assert owner.double(1) == 4
    assert capsys.readouterr().out.count(f"{interleaving_mutants.APPLIED}: example-wrap") == 1


def test_missing_target_fails_at_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = types.SimpleNamespace(renamed=lambda: None)
    with pytest.raises(interleaving_mutants.MissingTarget, match="original"):
        interleaving_mutants.replace(monkeypatch, owner, "original", "example-missing", lambda real: real)
    with pytest.raises(interleaving_mutants.MissingTarget, match="helper"):
        interleaving_mutants.require(owner, ("renamed", "helper"), "example-missing")
    assert not hasattr(owner, "original")
