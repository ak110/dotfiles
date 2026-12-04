from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Resolved[T]:
    value: T


@dataclass(frozen=True)
class Unresolved:
    reason: str


type Reading[T] = Resolved[T] | Unresolved


def agree[T](readings: Sequence[Reading[T]], conflict: str) -> Reading[T]:
    reasons = sorted({reading.reason for reading in readings if isinstance(reading, Unresolved)})
    values = [reading.value for reading in readings if isinstance(reading, Resolved)]
    if values and any(value != values[0] for value in values[1:]):
        reasons.append(conflict)
    return Unresolved("・".join(reasons)) if reasons else Resolved(values[0])


def all_values[T](readings: Mapping[str, Reading[T]]) -> Reading[dict[str, T]]:
    reasons = sorted({reading.reason for reading in readings.values() if isinstance(reading, Unresolved)})
    if reasons:
        return Unresolved("・".join(reasons))
    return Resolved({name: reading.value for name, reading in sorted(readings.items()) if isinstance(reading, Resolved)})


@dataclass(frozen=True)
class Possibilities[T]:
    readings: tuple[Reading[T], ...]
    conflict: str

    def project[U](self, read: Callable[[Reading[T]], Reading[U]]) -> Reading[U]:
        return agree([read(value) for value in self.readings], self.conflict)

    def agreement(self) -> Reading[T]:
        return agree(self.readings, self.conflict)
