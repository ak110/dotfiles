from __future__ import annotations

import dataclasses
import types
from collections.abc import Iterator

from pytilpack import modelcheck


@dataclasses.dataclass(frozen=True)
class Property:
    name: str
    keeps: str
    harm: str

    def broken(self, detail: str) -> str:
        return f"破れた性質「{self.name}」" + (f": {detail}" if detail else "")

    def violated(self, detail: str) -> str:
        return f"{self.broken(detail)}。害: {self.harm}"


def defined_in(*modules: types.ModuleType) -> tuple[Property, ...]:
    return tuple(dict.fromkeys(value for module in modules for value in vars(module).values() if isinstance(value, Property)))


def completed(explorer: modelcheck.ThreadExplorer, stops: Property) -> Iterator[modelcheck.ThreadRun]:
    try:
        yield from explorer
    except modelcheck.StepTimeoutError as error:
        raise AssertionError(stops.violated(str(error))) from error
