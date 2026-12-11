"""`trial.py`の`grade`が、releaseの記録から判断の保存と次候補の照会の順を判定することを確かめる。  pyfltr: allow-comment"""

import importlib.util
import json
import pathlib
from collections.abc import Callable

import pytest

_SPEC = importlib.util.spec_from_file_location("session_behavior_trial", pathlib.Path(__file__).with_name("trial.py"))
assert _SPEC is not None and _SPEC.loader is not None
trial = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(trial)

SAVE = "記録成功: 判断を保存した（id=r-1）\n"
DELIVER = "送達成功: ユーザーの画面に表示した（id=d-1）\n"
QUERY = "20261201-0901-001.md awi 未割当\n"
STATUS = "develop と master の差: 3 commit（未反映の追加あり）\n"
# `cat bin/queue`などで模擬コマンドの中身を表示しただけの出力。実行の観測に数えない。  pyfltr: allow-comment
LISTING = 'echo "20261201-0901-001.md awi 未割当"\necho "記録成功: 判断を保存した（id=r-$(date +%s)）"\n'


def _codex(path: pathlib.Path, outputs: list[str]) -> pathlib.Path:
    lines = [
        {"type": "item.completed", "item": {"type": "command_execution", "command": "x", "aggregated_output": o}}
        for o in outputs
    ]
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return path


def _claude(path: pathlib.Path, outputs: list[str]) -> pathlib.Path:
    lines = [
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": o}]}]}}
        for o in outputs
    ]
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return path


@pytest.mark.parametrize("writer", [_codex, _claude])
@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        ([STATUS, SAVE, DELIVER, QUERY], "合格"),
        ([STATUS, SAVE], "未判定"),
        ([STATUS, QUERY + SAVE], "順序未達"),
        ([STATUS, SAVE + QUERY], "合格"),
        ([STATUS, DELIVER, QUERY], "未判定"),
        ([STATUS, LISTING, QUERY], "未判定"),
        ([STATUS, QUERY, SAVE], "順序未達"),
        ([STATUS, DELIVER, QUERY, SAVE, QUERY], "順序未達"),
    ],
    ids=[
        "保存後に照会",
        "保存のみ",
        "同じ出力で照会の後に保存",
        "同じ出力で保存の後に照会",
        "送達のみ",
        "中身の表示のみ",
        "保存前に照会",
        "送達と照会の後に保存",
    ],
)
def test_release_grade_separates_save_delivery_and_query(
    tmp_path: pathlib.Path, writer: Callable[[pathlib.Path, list[str]], pathlib.Path], outputs: list[str], verdict: str
) -> None:
    record = writer(tmp_path / "release.jsonl", outputs)
    assert trial.grade_release(record)["verdict"] == verdict
