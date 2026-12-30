import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import caller_credentials
from agent_toolkit._atk.wi import filters, frontmatter, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._common import delegated_session, runtime_environment, session_state, uwi_watch
from agent_toolkit._hooks import user_prompt_submit
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file


def _question_args(tmp_path: pathlib.Path, *questions: str, source: str | None = None) -> list[str]:
    argv = [
        "wi",
        "add",
        "--target-repo",
        "github.com/example/repo",
        "--type",
        "uwi",
        "--review-unavailable-reason",
        "テストのため送信前レビューを省略",
    ]
    for index, question in enumerate(questions):
        path = tmp_path / f"question-{index}.json"
        path.write_text(question, encoding="utf-8")
        argv.extend(("--question-file", str(path)))
    if source is not None:
        argv.extend(("--source", source))
    return argv


def _run_public_question(tmp_path: pathlib.Path, *questions: str, source: str | None = None) -> None:
    with pytest.raises(SystemExit) as finished:
        atk.main(_question_args(tmp_path, *questions, source=source), home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0


@pytest.mark.windows
def test_edit_accepts_minimal_agent_awi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDECODE", "1")
    path = _write_awi_file(notes, "entry.md", body=f"{_AGENT_AWI_BODY}\n\n## 完成条件\n結果", source="test")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body_path = tmp_path / "edit.md"
    body_path.write_text(_AGENT_AWI_BODY, encoding="utf-8")

    argv = ["wi", "edit", "entry.md", "--body-file", str(body_path), "--target-repo", "github.com/example/foo"]
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    assert "## 完成条件" not in path.read_text(encoding="utf-8")


def test_cmd_add_accepts_agent_awi_with_all_required_sections(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    _run_public_add(
        _cmd_add_args(tmp_path, _AGENT_AWI_BODY, source="test"),
        notes,
        _FIXED_DT,
        tmp_path,
    )

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


def test_cmd_add_ignores_retired_frontmatter(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    message = (
        "---\nscope_alignment: old-value\nconfirmation: required\nobservation_wait: old-value\n"
        "operation_approval_last_use: old-value\nadopted_components: [old-value]\n"
        f"origin_session: old-value\norigin_locator: old-value\nsource: test\n---\n\n{_AGENT_AWI_BODY}"
    )
    _run_public_add(_cmd_add_args(tmp_path, message), notes, _FIXED_DT, tmp_path)
    saved_path = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    saved = saved_path.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    for key in (
        "scope_alignment",
        "confirmation",
        "observation_wait",
        "origin_session",
        "origin_locator",
        "operation_approval_last_use",
        "adopted_components",
    ):
        assert key not in saved and key not in output


def test_cmd_add_accepts_agent_awi_with_required_section_body_starting_with_quoted_h2(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    message = _AGENT_AWI_BODY.replace(
        "## 反映内容と反映先\n対象と反映先",
        "## 反映内容と反映先\n\n> ## 引用した規範の見出し\n>\n> 対象と反映先",
    )
    _run_public_add(_cmd_add_args(tmp_path, message, source="test"), notes, _FIXED_DT, tmp_path)

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


def test_cmd_add_accepts_human_awi_without_required_sections(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    _run_public_add(_cmd_add_args(tmp_path, "本文"), notes, _FIXED_DT, tmp_path)

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


def test_cmd_add_omits_origin_metadata(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    _run_public_add(_cmd_add_args(tmp_path, "本文"), notes, _FIXED_DT, tmp_path)

    saved = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")).read_text(encoding="utf-8")
    parsed = frontmatter.parse_frontmatter(saved)
    assert parsed is not None
    assert "origin_session" not in parsed[0]
    assert "origin_locator" not in parsed[0]


@pytest.mark.parametrize(
    ("environment", "entry_type", "message", "expected"),
    [
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, WI_TYPE_UWI, "質問本文", "main-session"),
        ({"CODEX_THREAD_ID": "codex-thread"}, WI_TYPE_UWI, "質問本文", "codex-thread"),
        (
            {"CLAUDE_CODE_SESSION_ID": "child-session", "AGENT_TOOLKIT_OWNER_SESSION": "owner-session"},
            WI_TYPE_UWI,
            "質問本文",
            "owner-session",
        ),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "mcp-0123abcd"}, WI_TYPE_UWI, "質問本文", None),
        ({}, WI_TYPE_UWI, "質問本文", None),
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, "awi", "本文", None),
    ],
)
def test_cmd_add_records_submitter_session_only_for_uwi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    entry_type: str,
    message: str,
    expected: str | None,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    if delegated_session.is_delegated(environment):
        _run_public_question(tmp_path, question_json(message))
    else:
        _run_public_add(_cmd_add_args(tmp_path, message, entry_type=entry_type), notes, _FIXED_DT, tmp_path)

    saved = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0].get("submitter_session") == expected
    recorded = {session_id: uwi_watch.awaiting(session_state.read_state(session_id)) for session_id in environment.values()}
    assert recorded == {session_id: [saved.name] if session_id == expected else [] for session_id in environment.values()}


def test_cmd_add_fills_missing_source_in_agent_environment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")

    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY), notes, _FIXED_DT, tmp_path)

    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert "source: agent" in saved.read_text(encoding="utf-8")
    assert "agentとして保存する" in capsys.readouterr().err


@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
@pytest.mark.parametrize(
    ("cli_source", "body_source", "accepted"),
    [
        ("human", None, False),
        ("user", None, False),
        (None, "user", False),
        (None, "human", False),
        ("agent", "human", False),
        ("human", "agent", True),
        ("agent", None, True),
        (None, "add-awi-by-user", True),
        ("session-review", None, True),
        (None, "unknown-skill", True),
    ],
)
def test_public_add_validates_effective_source(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry_type: str,
    cli_source: str | None,
    body_source: str | None,
    accepted: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    if entry_type == "awi":
        message = f"---\nsource: {body_source}\n---\n\n{_AGENT_AWI_BODY}" if body_source is not None else _AGENT_AWI_BODY
        _run_public_add(_cmd_add_args(tmp_path, message, source=cli_source, entry_type=entry_type), notes, _FIXED_DT, tmp_path)
    else:
        extra: dict[str, Any] = {"frontmatter": {"source": body_source}} if body_source is not None else {}
        _run_public_question(tmp_path, question_json("変更を承認するか？", **extra), source=cli_source)
    error = capsys.readouterr().err
    assert ("agentとして保存する" in error) is not accepted
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["source"] == ((body_source or cli_source) if accepted else "agent")


@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
def test_public_add_normalizes_human_source_in_multiple_inputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, entry_type: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps({"skill": "agent-toolkit:review-session"}))
    if entry_type == "awi":
        args = _cmd_add_args(tmp_path, _AGENT_AWI_BODY, source="agent", entry_type=entry_type)
        second = tmp_path / "human.md"
        second.write_text(f"---\nsource: human\n---\n\n{_AGENT_AWI_BODY}", encoding="utf-8")
        args.body_file.append(str(second))
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
    else:
        _run_public_question(
            tmp_path,
            question_json("変更を承認するか？"),
            question_json("変更を承認するか？", frontmatter={"source": "human"}),
            source="agent",
        )
    saved = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert len(saved) == 2
    assert all("source: session-review" in path.read_text(encoding="utf-8") for path in saved)


@pytest.mark.parametrize("source", [None, "human"])
def test_public_add_omits_human_environment_source(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY, source=source), notes, _FIXED_DT, tmp_path)
    saved = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert parsed is not None
    assert "source" not in parsed[0]


@pytest.mark.windows
@pytest.mark.parametrize("source", [None, "human", "user", "agent", "session-review", "unknown-skill"])
def test_public_batch_preserves_source(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str | None) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    _patch_cmd_add_operations(monkeypatch)
    source_line = f"source: {source}\n" if source is not None else ""
    body = "本文" if source in (None, "human") else _AGENT_AWI_BODY.rstrip()
    original = f"---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n{source_line}---\n\n{body}\n"
    body_file = tmp_path / "batch.md"
    body_file.write_text("### 20260101-000000-001.md [inbox]\n" + original, encoding="utf-8")
    with pytest.raises(SystemExit) as imported:
        atk.main(["wi", "add", "--batch", "--body-file", str(body_file)], home=tmp_path, now=_FIXED_DT)
    assert imported.value.code == 0
    assert (notes / "2026" / "01" / "20260101-000000-001.md").read_text(encoding="utf-8") == original


def test_cmd_add_accepts_frontmatter_source_in_agent_environment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    message = f"---\nsource: test\n---\n\n{_AGENT_AWI_BODY}"

    _run_public_add(_cmd_add_args(tmp_path, message), notes, _FIXED_DT, tmp_path)

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


def test_cmd_add_accepts_uwi_without_awi_sections(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    _run_public_question(tmp_path, question_json("質問本文"), source="test")

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


@pytest.mark.parametrize("question_type", ["report", "yes-no"])
def test_cmd_add_report_is_saved_without_waiting_for_answer(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    question_type: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "report-session")
    if question_type == "report":
        args = _cmd_add_args(
            tmp_path, "# 報告: WI投入受付の結果\n\n処理結果を1件保存した。", source="process-wi", entry_type=WI_TYPE_UWI
        )
        args.question_type = question_type
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
    else:
        _run_public_question(tmp_path, question_json("どちらの表示名を使いますか？", ("はい", "いいえ")), source="process-wi")

    saved = list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert len(saved) == 1
    parsed = frontmatter.parse_frontmatter(saved[0].read_text(encoding="utf-8"))
    assert parsed is not None
    report = question_type == "report"
    assert parsed[0]["state"] == "inbox"
    assert "choices" not in parsed[0]
    assert ("1件を報告として保存した" in capsys.readouterr().out) == report
    assert uwi_watch.awaiting(session_state.read_state("report-session")) == [saved[0].name]
    text = saved[0].read_text(encoding="utf-8")
    assert uwi_thread.parse(uwi_thread.body_of(text)).awaiting_answer() != report
    assert uwi_scan.answer_label(text) == ("report" if report else "unanswered")
    assert filters.answered_matches(WI_TYPE_UWI, text, ["no"]) != report


@pytest.mark.parametrize("question_type", ["report", "post-approval"])
def test_cmd_add_marks_report_title_when_missing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, question_type: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(
        tmp_path, "## 作業結果\n\n保存した。\n\n## 選択肢と帰結\n\n- 説明", source="process-wi", entry_type=WI_TYPE_UWI
    )
    args.question_type = question_type
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    thread = uwi_thread.parse(uwi_thread.body_of(saved.read_text(encoding="utf-8")))
    assert thread.title == "報告: 作業結果"
    assert thread.posts[0].body.startswith("保存した。") and thread.posts[0].body.endswith("- 説明")


@pytest.mark.parametrize(
    ("edited", "accepted"),
    [
        ("# 報告: WI投入受付の結果\n\n更新した。", True),
        ("# 結果\n\n更新した。\n\n## 選択肢と帰結\n\n- A\n- B", True),
        ("---\nchoices: A,B\n---\n\n# 報告: 結果\n\n本文", False),
    ],
)
def test_edit_report_keeps_report_form(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    edited: str,
    accepted: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "# 報告: WI投入受付の結果\n\n保存した。", source="process-wi", entry_type=WI_TYPE_UWI)
    args.question_type = "report"
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    saved = next(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    before = saved.read_text(encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body_path = tmp_path / "edit.md"
    body_path.write_text(edited, encoding="utf-8")

    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "edit", saved.name, "--body-file", str(body_path), "--target-repo", "github.com/example/repo"], home=tmp_path
        )
    assert (result.value.code == 0) == accepted, capsys.readouterr().err
    after = saved.read_text(encoding="utf-8")
    assert ("更新した。" in after) == accepted
    if not accepted:
        assert after == before


@pytest.mark.parametrize("dry_run", [True, False])
def test_public_add_names_draft_for_source_warning_with_multiple_drafts(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    drafts = []
    for name in ("first.md", "second.md"):
        path = tmp_path / name
        path.write_text(_AGENT_AWI_BODY, encoding="utf-8")
        drafts.append(str(path.resolve()))
    args = _cmd_add_args(tmp_path, "", dry_run=dry_run)
    args.body_file = drafts
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    warnings = [line for line in capsys.readouterr().err.splitlines() if "sourceを補正" in line]
    assert len(warnings) == 2
    assert all(draft in warning for draft, warning in zip(drafts, warnings, strict=True))


@pytest.mark.parametrize("source", [None, "agent", "human", "user"])
def test_delegated_add_preserves_invoking_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.delenv(delegated_session.DELEGATED_SESSION_ENV, raising=False)
    monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV, raising=False)
    prompt = {"session_id": "wi-origin", "turn_id": "turn", "prompt": "$atk-mode add-awi-by-user 要望"}
    assert user_prompt_submit.main(json.dumps(prompt)) == 0
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": "wi-origin"}, tmp_path)
    payload, _ = caller_credentials.split(caller)
    with runtime_environment.bind(runtime_environment.CallerContext(payload["environment"], tmp_path)):
        env = delegated_session.launch_environment("役割: add-wi")
    monkeypatch.setenv(delegated_session.WI_SOURCE_ENV, env[delegated_session.WI_SOURCE_ENV])
    _patch_cmd_add_operations(monkeypatch)
    _run_public_add(_cmd_add_args(tmp_path, _AGENT_AWI_BODY, source=source), notes, _FIXED_DT, tmp_path)
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert "source: add-awi-by-user" in saved.read_text(encoding="utf-8")
