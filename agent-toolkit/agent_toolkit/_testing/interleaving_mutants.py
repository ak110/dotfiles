from __future__ import annotations

import dataclasses
import functools
import os
import types
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from agent_toolkit._testing.interleaving_properties import Property, defined_in

APPLIED = "総当たり試験の変異を適用"

_announced: set[str] = set()


class MissingTarget(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Swap:
    owner: Any
    attribute: str
    make: Callable[[Any], Any]

    def original(self, mutant: str) -> Any:
        try:
            return getattr(self.owner, self.attribute)
        except AttributeError as error:
            name = getattr(self.owner, "__name__", type(self.owner).__name__)
            raise MissingTarget(
                f"変異{mutant}の差し替え先{name}.{self.attribute}が見つからない。改名・削除に合わせて、検査のMUTANTSを直す"
            ) from error


@dataclasses.dataclass(frozen=True)
class Mutant:
    name: str
    aim: str
    breaks: Property
    swaps: tuple[Swap, ...]
    tests: tuple[str, ...] = ()
    detail: str = ""

    @property
    def violation(self) -> str:
        """例外で落ちた失敗を検出とみなさないために照合する。 pyfltr: allow-comment(判断の理由)"""
        return self.breaks.broken(self.detail)

    def covers(self, item: pytest.Function) -> bool:
        return not self.tests or not {item.name, item.originalname}.isdisjoint(self.tests)


@dataclasses.dataclass(frozen=True)
class Mutants:
    variable: str
    mutants: tuple[Mutant, ...]
    extended: Mapping[str, str] = dataclasses.field(default_factory=dict)
    judged_in: tuple[types.ModuleType, ...] = ()

    def properties(self, module: types.ModuleType) -> tuple[Property, ...]:
        return defined_in(module, *self.judged_in)

    def selected(self) -> Mutant | None:
        name = os.environ.get(self.variable, "")
        if not name:
            return None
        for mutant in self.mutants:
            if mutant.name == name:
                return mutant
        defined = ", ".join(sorted(mutant.name for mutant in self.mutants))
        raise ValueError(f"{self.variable}={name}は定義されていない変異である。定義済み: {defined}")

    def apply(self, request: pytest.FixtureRequest) -> None:
        mutant = self.selected()
        if mutant is None:
            self.check_targets()
            self._check_tests(request.node.getparent(pytest.Module))
            return
        if not mutant.covers(request.node):
            return
        monkeypatch = request.getfixturevalue("monkeypatch")
        for swap in mutant.swaps:
            monkeypatch.setattr(swap.owner, swap.attribute, swap.make(swap.original(mutant.name)))
        if mutant.name not in _announced:
            _announced.add(mutant.name)
            print(f"{APPLIED}: {mutant.name}", flush=True)

    def check_targets(self) -> None:
        for mutant in self.mutants:
            for swap in mutant.swaps:
                swap.original(mutant.name)

    def _check_tests(self, module: pytest.Module) -> None:
        for mutant in self.mutants:
            if missing := set(mutant.tests) - _test_names(module):
                raise MissingTarget(
                    f"変異{mutant.name}が実行する試験{sorted(missing)}が{module.name}に見つからない。"
                    "改名・削除に合わせて、検査のMUTANTSを直す"
                )


@functools.cache
def _test_names(module: pytest.Module) -> frozenset[str]:
    # 1件だけを選んだ実行でも漏れが分かるよう、選ばれた試験でなくファイルの全部の試験と比べる。
    # pyfltr: allow-comment(判断の理由)
    return frozenset(
        name for item in module.collect() if isinstance(item, pytest.Function) for name in (item.name, item.originalname)
    )
