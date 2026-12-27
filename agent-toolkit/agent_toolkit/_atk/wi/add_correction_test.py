import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._common.host_homes import claude_config_dir
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, question_json
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


def _run_public_question(question: pathlib.Path, *, home: pathlib.Path) -> None:
    argv = [
        "wi",
        "add",
        "--target-repo",
        "github.com/example/repo",
        "--type",
        "uwi",
        "--source",
        "intervene",
        "--review-unavailable-reason",
        "原因分析警告の単体試験のためレビュー起動を省略",
    ]
    with pytest.raises(SystemExit) as finished:
        atk.main([*argv, "--question-file", str(question)], home=home, now=_FIXED_DT)
    assert finished.value.code == 0


def _human(prompt: str) -> dict:
    return {"type": "user", "origin": {"kind": "human"}, "message": {"content": prompt}}


def _block(role: str, **block: object) -> dict:
    return {"type": role, "message": {"content": [block]}}


@pytest.mark.parametrize(
    "case", ["missing", "request", "hypothesis", "analysis", "written", "edited", "failed", "dry", "merge", "uwi"]
)
def test_add_after_correction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "parent")
    path = claude_config_dir() / "projects" / "test" / "parent.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    correction = case not in {"request", "hypothesis"}
    entries = [
        _human("それはユーザーが決めることではないのでは？" if correction else "滞留した項目を一覧にして"),
        _block("assistant", type="text", text="分類: 是正" if correction else "分類: 要望"),
        _block("assistant", type="tool_use", id="skill", name="Skill", input={"skill": "agent-basics:bugfix"}),
        _block("user", type="tool_result", tool_use_id="skill", content="Launching skill: agent-basics:bugfix"),
        _human("あとさっきのWI以外にも長時間滞留してるのたくさんあるのでは？"),
        _block("assistant", type="text", text="分類: 質問"),
    ]
    if case in {"written", "edited", "failed"}:
        record = tmp_path / "bugfix.md"
        content = plan_fixture.cause_record()
        if case == "written":
            record.write_text(content, encoding="utf-8")
        name, fields = "Write", {"content": content}
        if case == "edited":
            name, fields = "MultiEdit", {"edits": [{"old_string": "", "new_string": "前"}, {"new_string": content}]}
        entries.extend(
            [
                _block("assistant", type="tool_use", id="write", name=name, input={"file_path": str(record), **fields}),
                _block("user", type="tool_result", tool_use_id="write", is_error=case == "failed"),
            ]
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")
    body = "# AWIの滞留を表示する\n\n原因は仮説。\n\n## 反映内容と反映先\n\n見送り理由を残す。\n\n## 完成条件\n\n理由が分かる。"
    if case == "analysis":
        body = body.replace("## 完成条件", f"## 原因分析\n\n{plan_fixture.cause_record()}\n\n## 完成条件")
    elif case == "request":
        body = AGENT_AWI_BODY
    elif case == "merge":
        body = "---\nmerge_branch: topic\n---\n" + body
    if case == "uwi":
        question = tmp_path / "question.json"
        question.write_text(question_json("どちらを選ぶか？"), encoding="utf-8")
        _run_public_question(question, home=tmp_path)
    else:
        _run_public_add(_cmd_add_args(tmp_path, body, source="intervene", dry_run=case == "dry"), notes, _FIXED_DT, tmp_path)
    capture = capsys.readouterr()
    assert ("是正の後に原因分析のないAWI" in capture.out + capture.err) == (case in {"missing", "failed"})
    if case == "missing":
        (saved,) = notes.rglob("*.md")
        assert "成功:" in capture.out and saved.name in capture.out
        assert '<atk-auto source="wi-add-missing-cause-after-correction" kind="warn">' in capture.out
        assert "atk wi edit" in capture.out and "## 原因分析" in capture.out and "独立別件" in capture.out
        assert "submitter_session" not in saved.read_text(encoding="utf-8")
