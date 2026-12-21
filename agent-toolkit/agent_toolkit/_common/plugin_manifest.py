"""配布物のmanifest（plugin.json）を読む窓口。

ソース配置とClaude Code・Codex・Antigravityの配布物はどれも`.claude-plugin/plugin.json`を持ち、
同じ配布物にある他のmanifest（`.codex-plugin/plugin.json`、root直下の`plugin.json`）と名前・版は同じ値になる。
そのため`.claude-plugin/plugin.json`を正とし、無い配置だけ残りを順に使う。
読めないときの扱いは呼び出し側が関数で選ぶ。必須なら`read`・`required_text`、
無ければ省く用途は`read_if_present`、不明として扱う用途は`load`を使う。  pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

MANIFEST_PATHS = (
    pathlib.PurePath(".claude-plugin/plugin.json"),
    pathlib.PurePath(".codex-plugin/plugin.json"),
    pathlib.PurePath("plugin.json"),
)


class PluginManifestError(ValueError):
    pass


def manifest_path(root: pathlib.Path, relative: pathlib.PurePath | None = None) -> pathlib.Path:
    if relative is not None:
        return root / relative
    for candidate in MANIFEST_PATHS:
        path = root / candidate
        if path.is_file():
            return path
    return root / MANIFEST_PATHS[0]


def read(root: pathlib.Path, *, relative: pathlib.PurePath | None = None) -> dict[str, Any]:
    path = manifest_path(root, relative)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise PluginManifestError(f"plugin manifestを解析できません: {path}: {error}") from error
    if not isinstance(data, dict):
        raise PluginManifestError(f"plugin manifestがobjectではありません: {path}")
    return data


def read_if_present(root: pathlib.Path, *, relative: pathlib.PurePath | None = None) -> dict[str, Any] | None:
    try:
        return read(root, relative=relative)
    except FileNotFoundError:
        return None


def load(root: pathlib.Path, *, relative: pathlib.PurePath | None = None) -> dict[str, Any] | None:
    try:
        return read(root, relative=relative)
    except OSError, PluginManifestError:
        return None


def text(manifest: dict[str, Any] | None, key: str) -> str | None:
    value = None if manifest is None else manifest.get(key)
    return value if isinstance(value, str) and value else None


def required_text(root: pathlib.Path, key: str) -> str:
    value = text(read(root), key)
    if value is None:
        raise PluginManifestError(f"plugin manifestの{key}がありません: {manifest_path(root)}")
    return value
