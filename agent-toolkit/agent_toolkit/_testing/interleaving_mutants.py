from __future__ import annotations

import os
from collections.abc import Callable, Collection
from typing import Any

import pytest

APPLIED = "網羅検査の変異を適用"

_announced: set[str] = set()


class MissingTarget(RuntimeError):
    pass


def selected(variable: str, names: Collection[str]) -> str:
    name = os.environ.get(variable, "")
    if name and name not in names:
        raise ValueError(f"{variable}={name}は定義されていない変異である。定義済み: {', '.join(sorted(names))}")
    return name


def announce(mutant: str) -> None:
    if mutant not in _announced:
        _announced.add(mutant)
        print(f"{APPLIED}: {mutant}", flush=True)


def require(owner: Any, attributes: Collection[str], mutant: str) -> None:
    for attribute in attributes:
        _get(owner, attribute, mutant)


def _get(owner: Any, attribute: str, mutant: str) -> Any:
    try:
        return getattr(owner, attribute)
    except AttributeError as error:
        name = getattr(owner, "__name__", type(owner).__name__)
        raise MissingTarget(
            f"変異{mutant}の差し替え先{name}.{attribute}が見つからない。"
            "改名・削除に合わせて検査の変異と各スキルの「検査が働く証拠」を直す"
        ) from error


def replace(monkeypatch: pytest.MonkeyPatch, owner: Any, attribute: str, mutant: str, make: Callable[[Any], Any]) -> None:
    original = _get(owner, attribute, mutant)
    monkeypatch.setattr(owner, attribute, make(original))
    announce(mutant)
