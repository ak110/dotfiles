"""利用ガイドに手書きした、実装が要素を決める一覧が、実装の定義と一致することを検査する。  pyfltr: allow-comment

機能を足した変更が一覧を直し忘れると、使える機能や保存先を誤って伝える。
閉じた一覧を利用ガイドへ足すときは、定義元と比べる試験をここへ足す。
"""

import json
import pathlib
import re

from agent_toolkit._atk import config_settings
from agent_toolkit._common import skill_modes

_ROOT = pathlib.Path(__file__).resolve().parent
_GUIDE = _ROOT / "docs/guide"


def _rows(name: str, first_cell: str) -> list[list[str]]:
    """先頭の欄が正規表現`first_cell`に一致する表の行を、欄へ分けて返す。  pyfltr: allow-comment"""
    rows = []
    for line in (_GUIDE / name).read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if cells and re.match(first_cell, cells[0]):
            rows.append(cells)
    return rows


def _events(name: str) -> set[str]:
    return set(json.loads((_ROOT / "agent-toolkit/hooks" / name).read_text(encoding="utf-8"))["hooks"])


def test_codex_guide_lists_every_plugin_hook_event() -> None:
    supported: dict[str, set[str]] = {"claude": set(), "codex": set()}
    for identifier, _summary, claude, codex in _rows("codex-guide.md", r"plugin `"):
        event = identifier.removeprefix("plugin `").split("/", maxsplit=1)[0]
        for host, status in (("claude", claude), ("codex", codex)):
            if status.startswith(("対応", "部分対応")):
                supported[host].add(event)
            else:
                assert status.startswith(("非対応", "該当なし")), identifier
    assert supported == {"claude": _events("hooks.json"), "codex": _events("hooks.codex.json")}


def test_features_guide_lists_every_entry_work() -> None:
    ((_command, description),) = _rows("claude-code-features.md", r"`agent-toolkit:atk-mode <作業> \[入力\]`")
    listed = re.search(r"作業は((?:`[a-z-]+`・?)+)。", description)
    assert listed is not None
    assert sorted(re.findall(r"`([a-z-]+)`", listed[1])) == sorted(skill_modes.ENTRY_WORKS)


def test_settings_guide_lists_every_host_setting() -> None:
    ((_place, settings),) = _rows("claude-code-settings.md", r"端末ごと（")
    assert sorted(re.findall(r"`([^`]+)`", settings)) == sorted(config_settings.HOST_SETTING_REASONS)
