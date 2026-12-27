from __future__ import annotations

import dataclasses
import functools
import json
import pathlib
import re
from collections.abc import Collection, Mapping
from typing import Any

from agent_toolkit._atk import place

MESSAGES = "process-loop/messages"
DELIVERED = "delivered"
WITHDRAWN = "withdrawn"
_STEM = re.compile(r"[0-9]+-[A-Za-z0-9_.-]+-[0-9]+")


@dataclasses.dataclass(frozen=True)
class Mark:
    kind: str
    owner: str
    host: str = ""
    at: float | None = None
    user: str | None = None

    @property
    def where(self) -> str:
        return str(place.Place(self.host or "ホスト不明", self.user))


@dataclasses.dataclass(frozen=True)
class Judgment:
    deliver: list[str]
    done: list[str]


@dataclasses.dataclass(frozen=True)
class View:
    messages: dict[str, dict[str, Any]]
    marks: dict[str, list[Mark]]
    owner: str = ""
    held: Collection[str] = ()
    draining: bool = False

    def record(self, ident: str) -> dict[str, Any] | None:
        return self.messages.get(stem_of(ident))

    def first(self, stem: str) -> Mark | None:
        return next(iter(self.marks.get(stem, ())), None)

    def own(self, stem: str) -> Mark | None:
        return next((mark for mark in self.marks.get(stem, ()) if mark.owner == self.owner), None)

    @functools.cached_property
    def targeted(self) -> set[str]:
        return {stem_of(target) for raw in self.messages.values() if (target := target_of(raw)) is not None}

    def _chain(self, stem: str) -> list[str]:
        found = [stem]
        while (target := target_of(self.messages.get(found[-1]) or {})) is not None and stem_of(target) not in found:
            found.append(stem_of(target))
        return found

    def broadcast(self, stem: str) -> bool:
        records = [self.messages.get(name) for name in self._chain(stem)]
        return any(raw is None or raw.get("keep") for raw in records)

    def reached_before(self, stem: str) -> bool:
        return any(name not in self.messages or self._reached(name) for name in self._chain(stem)[1:])

    def _reached(self, stem: str) -> bool:
        marks = self.marks.get(stem, [])
        return any(mark.kind == DELIVERED for mark in (marks if self.broadcast(stem) else marks[:1]))

    def successor(self, stem: str) -> str | None:
        found: str | None = None
        seen = {stem}
        while (
            following := next(
                (name for name, raw in self.messages.items() if name not in seen and self._targets(raw, stem)), None
            )
        ) is not None:
            raw = self.messages[following]
            if "release" in raw:
                return None
            seen.add(following)
            stem, found = following, ident_of(following, raw)
        return found

    @staticmethod
    def _targets(raw: Mapping[str, Any], stem: str) -> bool:
        target = target_of(raw)
        return target is not None and stem_of(target) == stem

    def destination(self, stem: str) -> str | None:
        records = [self.messages.get(name) or {} for name in self._chain(stem)]
        return next((raw["to"] for raw in records if isinstance(raw.get("to"), str)), None)

    def settled(self, stem: str) -> Mark | None:
        result: Mark | None = None
        receiver: Mark | None = None
        for name in reversed(self._chain(stem)):
            first = self.first(name)
            if first is not None and first.kind == WITHDRAWN:
                result = first
            else:
                receiver = receiver or first
                result = receiver
        return result

    def delivers(self, stem: str) -> bool:
        mark = self.own(stem) if self.broadcast(stem) else self.settled(stem)
        return mark is not None and mark.kind == DELIVERED and mark.owner == self.owner

    def received(self, ident: str) -> bool:
        return ident in self.held or (self.record(ident) is not None and self.delivers(stem_of(ident)))

    def ancestors(self, stem: str) -> list[str]:
        targets = [target_of(self.messages.get(name) or {}) for name in self._chain(stem)]
        return [target for target in targets if target is not None]

    def wanted_mark(self, stem: str, here: place.Place) -> str | None:
        destination = self.destination(stem)
        if self.own(stem) is not None or (destination is not None and not place.addressed(destination, here)):
            return None
        kind = WITHDRAWN if stem in self.targeted else DELIVERED
        if self.broadcast(stem):
            return kind
        if self.first(stem) is not None:
            return DELIVERED if self.delivers(stem) else None
        settled = self.settled(stem)
        if self.draining and kind == DELIVERED and destination is None and self._open_message(stem, settled):
            return None
        if kind == WITHDRAWN or settled is None or settled.kind == WITHDRAWN or settled.owner == self.owner:
            return kind
        return None

    def _open_message(self, stem: str, settled: Mark | None) -> bool:
        return "release" not in (self.messages.get(stem) or {}) and (settled is None or settled.kind == WITHDRAWN)

    def judge(self, done: Collection[str], cutoff: float) -> Judgment:
        deliver: list[str] = []
        judged: list[str] = []
        for stem in sorted(self.messages):
            broadcast = self.broadcast(stem)
            own = self.own(stem)
            mark = own if broadcast else own or self.first(stem)
            if mark is None or (mark.at is not None and mark.at < cutoff):
                continue
            key = f"{_KEPT_KEY}{stem}" if broadcast and mark.user is not None else stem
            if key not in done and self.delivers(stem):
                deliver.append(stem)
            judged.append(key)
        return Judgment(deliver, judged)


_KEPT_KEY = "kept-"


def target_of(raw: Mapping[str, Any]) -> str | None:
    target = raw.get("release") or raw.get("replaces")
    return target if isinstance(target, str) else None


def stem_of(ident: str) -> str:
    return ident.split("-", 1)[1] if ident.startswith(("msg-", "release-")) else ident


def ident_of(stem: str, record: Mapping[str, Any]) -> str:
    return f"release-{stem}" if "release" in record else f"msg-{stem}"


def read_messages(private_notes: pathlib.Path) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for path in sorted((private_notes / MESSAGES).glob("*.json")):
        if not _STEM.fullmatch(path.stem):
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            raw = None
        found[path.stem] = raw if isinstance(raw, dict) else {}
    return found


def kept_instructions(private_notes: pathlib.Path, here: place.Place | None = None) -> list[dict[str, Any]]:
    here = here or place.current()
    view = View(read_messages(private_notes), {})
    found = []
    for stem, raw in view.messages.items():
        destination = view.destination(stem)
        if not raw.get("text") or stem in view.targeted or not view.broadcast(stem):
            continue
        if destination is not None and not place.addressed(destination, here):
            continue
        chain = [view.messages.get(name) or {} for name in [stem, *map(stem_of, view.ancestors(stem))]]
        until = next((row["until"] for row in chain if row.get("until")), None)
        found.append({"id": ident_of(stem, raw), "text": raw["text"], "note": raw.get("note"), "until": until})
    return found
