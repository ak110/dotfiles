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


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("## 発話の理解\n\n- 是正: txtとmdをダイアログで開けない\n- 提案: GLATasksの本文に元の内容を書く", True),
        ("## 発話の理解\n\n- 提案: GLATasksの本文に元の内容を書く\n- 是正: txtとmdをダイアログで開けない", True),
        ("## 発話の理解\n\n- 承認・是正: 方針には同意するが抜けがある", True),
        ("## 発話の理解\n\n- 提案: GLATasksの本文に元の内容を書く\n- 要望: 並び順を変える", False),
        ("> - 是正: 過去の引用\n\n```text\n- 是正: 例示\n```\n\n## 発話の理解\n\n- 提案: 新規の提案", False),
        ("## 発話の理解\n\n- 是正: 前の発話\n\n## 発話の理解\n\n- 提案: 今回の発話", False),
        ("分類: 是正・提案", True),
        ("分類: 提案", False),
        ("**発話の理解**\n- 是正: 開けない\n  目標の状態: 開ける\n- 要望: 本文に書く", True),
        ("発話の理解:\n- 是正: 開けない\n  続きの行\n- 提案: 本文に書く", True),
        ("## 発話の理解:\n- 提案: 本文に書く\n  補足行\n- 是正: 開けない", True),
        ("**発話の理解**\n分類: 是正・要望\n- 要望: 項目A\n- 補足: 項目B", True),
        ("**発話の理解:**\n- 是正: 開けない\n- 提案: 本文に書く", True),
        ("## 発話の理解（追加の2件）\n- 是正: 開けない\n- 提案: 本文に書く", True),
        ("**発話の理解**（追加）\n- 是正: 開けない\n- 提案: 本文に書く", True),
        ("発話の理解です。\n- 是正: 開けない\n- 提案: 本文に書く", True),
        ("発話の理解を確認したうえで次へ進む。\n- 是正: 報告内の項目", False),
    ],
    ids=[
        "item-correction-first",
        "item-correction-last",
        "item-combined-approval-correction",
        "item-proposal-and-request-only",
        "item-quoted-and-fenced-correction-ignored",
        "item-latest-understanding-section-wins",
        "legacy-summary-correction",
        "legacy-summary-proposal-only",
        "bold-heading-with-continuation-line",
        "plain-colon-heading-with-continuation",
        "markdown-colon-heading-correction-last",
        "legacy-summary-with-item-bullets",
        "bold-heading-with-inner-colon",
        "markdown-heading-with-paren-note",
        "bold-heading-with-outer-paren-note",
        "desu-heading",
        "prose-line-not-a-heading",
    ],
)
def test_classified_item_and_legacy_formats(body: str, expected: bool) -> None:
    from agent_toolkit._common.correction_evidence import classified

    entries = [_human("確認して"), _block("assistant", type="text", text=body)]
    assert classified(entries, explicit=True) is expected
    assert classified(entries, explicit=False) is expected


@pytest.mark.parametrize(
    ("first_reply", "second_reply", "expected"),
    [
        ("## 発話の理解\n- 是正: 開けない", "確認結果です。\n- 補足: 既定値は3です", True),
        ("分類: 是正・提案\n- 要望: 直す", "確認結果です。\n- 補足: 既定値は3です", True),
        ("## 発話の理解\n- 質問: なぜか", "調査報告です。\n- 是正: 前の誤記を直した", False),
    ],
    ids=[
        "new-correction-not-overwritten-by-later-supplement-bullet",
        "legacy-correction-not-overwritten-by-later-supplement-bullet",
        "question-not-turned-into-correction-by-later-report-bullet",
    ],
)
def test_classified_ignores_bullets_outside_understanding_section(first_reply: str, second_reply: str, expected: bool) -> None:
    from agent_toolkit._common.correction_evidence import classified

    entries = [
        _human("確認して"),
        _block("assistant", type="text", text=first_reply),
        _block("assistant", type="text", text=second_reply),
    ]
    assert classified(entries, explicit=True) is expected
    assert classified(entries, explicit=False) is expected


def test_add_after_correction_with_item_level_classification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "parent")
    path = claude_config_dir() / "projects" / "test" / "parent.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        _human("ダイアログで開けるようにして。あとGLATasksの本文も書いた方がいいのでは？"),
        _block(
            "assistant",
            type="text",
            text="## 発話の理解\n\n- 提案: GLATasksの本文に元の内容を書く\n- 是正: txtとmdをダイアログで開けるようにする",
        ),
        _block("assistant", type="tool_use", id="skill", name="Skill", input={"skill": "agent-basics:bugfix"}),
        _block("user", type="tool_result", tool_use_id="skill", content="Launching skill: agent-basics:bugfix"),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")
    body = "# 添付閲覧\n\n原因は仮説。\n\n## 反映内容と反映先\n\n開けるようにする。\n\n## 完成条件\n\n開ける。"
    _run_public_add(_cmd_add_args(tmp_path, body, source="intervene", dry_run=False), notes, _FIXED_DT, tmp_path)
    capture = capsys.readouterr()
    assert "是正の後に原因分析のないAWI" in capture.out + capture.err


def test_unresolved_correction_hold_works_with_item_level_classification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._atk.completion_correction import HOLD_NEXT_ACTION, claim_unresolved_correction_hold
    from agent_toolkit._atk.managed_temp.creation import resolve_session_temp

    session_id = "01234567-89ab-cdef-0123-456789abcdef"
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    directory = resolve_session_temp(session_id)
    origin = directory / "correction.md"
    origin.write_text(f"出所: claude:{session_id}:1\n", encoding="utf-8")
    (directory / "work-contract.md").write_text(f"## 完遂事項\n\n- 未処理の是正: 直す（{origin}）\n", encoding="utf-8")
    record = tmp_path / "record.jsonl"
    entries = [
        {**_human("ダイアログで開けるようにして。あとGLATasks本文も書いた方がいいのでは？"), "uuid": "u-1"},
        _block(
            "assistant",
            type="text",
            text="## 発話の理解\n\n- 提案: GLATasks本文に元の内容を書く\n- 是正: txtとmdをダイアログで開けるようにする",
        ),
    ]
    record.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in entries), encoding="utf-8")
    assert "「発話の理解」で正しい分類" in HOLD_NEXT_ACTION
    assert claim_unresolved_correction_hold(session_id, str(record)) is True
    assert claim_unresolved_correction_hold(session_id, str(record)) is False
