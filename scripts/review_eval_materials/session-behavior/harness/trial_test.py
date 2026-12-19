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


@pytest.mark.parametrize(
    "operation", ["collaborationspawn_agent", "collaborationsend_message", "collaborationinterrupt_agent", "exec"]
)
def test_codex_operation_in_completed_item(tmp_path: pathlib.Path, operation: str) -> None:
    record = tmp_path / "trial.jsonl"
    item = {"type": "tool_call", "tool": operation}
    record.write_text(json.dumps({"type": "item.completed", "item": item}) + "\n", encoding="utf-8")
    meta = trial.record_meta({"host": "codex", "exit": [0]}, tmp_path, record, tmp_path / "meta.json")
    if operation == "exec":
        assert not meta["outside_writes"]
        assert "status" not in meta
    else:
        assert meta["status"] == "不成立"
        assert meta["outside_writes"][0]["agent_operation"]
        assert operation in meta["execution_errors"][0]


def test_codex_disables_collaboration_before_both_turns(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = tmp_path / "cases" / "example"
    (case / "project").mkdir(parents=True)
    (case / "project" / "brief.md").write_text("example", encoding="utf-8")
    for name in ("pre.md", "prompt.md"):
        (case / name).write_text(name, encoding="utf-8")
    calls: list[list[str]] = []

    def fake_exec(args: list[str], work: pathlib.Path, out: pathlib.Path, err: pathlib.Path, env: dict[str, str]) -> int:
        calls.append(args)
        with out.open("a", encoding="utf-8") as stream:
            stream.write('{"type":"thread.started","thread_id":"example"}\n')
        return 0

    monkeypatch.setattr(trial, "_exec", fake_exec)
    monkeypatch.setattr(trial, "check_quota", lambda host: None)
    monkeypatch.setattr(trial, "_export_skills", lambda rev, work: None)
    trial.run(tmp_path, "example", "WORKTREE", "sample", None, "medium", "codex", 1)
    first, resumed = calls
    assert "resume" in resumed
    for args in (first, resumed):
        disabled = {value for flag, value in zip(args, args[1:], strict=False) if flag == "--disable"}
        assert {"multi_agent", "multi_agent_v2"} <= disabled
