from __future__ import annotations

import dataclasses
import pathlib
import shutil
from collections.abc import Callable, Generator

import pytest


@dataclasses.dataclass
class LaneTemplate[T]:
    root: pathlib.Path
    _value: T | None = None

    def prepare(self, build: Callable[[], T]) -> T:
        live, saved = self.root / "live", self.root / "saved"
        if self._value is None:
            value = build()
            shutil.copytree(live, saved, symlinks=True)
            self._value = value
        else:
            shutil.copytree(saved, live, symlinks=True, dirs_exist_ok=True)
        return self._value


@pytest.fixture(name="tmp_path")
def _lane_tmp_path(tmp_path: pathlib.Path, lane_template: LaneTemplate[object]) -> Generator[pathlib.Path]:
    # Gitのworktreeとレーン登録が互いを絶対パスで指すため、ケースごとに同じ場所を空から使う。 pyfltr: allow-comment(判断の理由)
    live = lane_template.root / "live"
    live.mkdir()
    try:
        yield live
    finally:
        live.rename(tmp_path / "used")
