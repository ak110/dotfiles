import contextlib
import datetime
import os
import pathlib
import types

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add, frontmatter, layout, sync
from agent_toolkit._atk.wi.constants import POST_APPROVAL_CHOICES
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import question_message

_REPO = "github.com/test/package"
_STORAGE = sync.Storage(local_only=True)
_RUN_ID = "run-1"
_SCOPE = "my-skill"


@pytest.fixture(name="notes")
def _notes():
    path = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    git_repository.init_repository(path)
    return path


def _save(
    notes, header="", *, source="run-skill", question_type="post-approval", title=True, saved_details=None, destination=None
):
    body = (
        "# 報告: 処理結果\n\n2026-12-06のパッケージの作業結果について、この対応で問題ありませんか？\n\n確認した。"
        if title
        else question_message("表示順はこれでよいですか？", tuple(POST_APPROVAL_CHOICES), title="表示順を決める")
    )
    return add.add_entries(
        notes if destination is None else destination,
        messages=[header + body],
        target_repo=_REPO,
        source=source,
        now=datetime.datetime.now(datetime.UTC),
        storage=_STORAGE,
        entry_type="uwi",
        scope=_SCOPE,
        question_type=question_type,
        saved_details=saved_details,
    )


def _saved(notes):
    result = {}
    for path in layout.iter_entry_paths(notes):
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        result[path.name] = parsed[0]
    return result


@pytest.mark.parametrize(
    ("running", "source", "question_type", "title", "header", "expected"),
    [
        (True, "run-skill", "post-approval", True, "", "true"),
        (True, "run-skill", "post-approval", True, "---\nrun_skill_report: true\n---\n", "true"),
        (True, "run-skill", "post-approval", True, "---\nrun_skill_report: false\n---\n", "false"),
        (True, "run-skill", "post-approval", True, "---\nsource: other\n---\n", None),
        (True, "other", "post-approval", True, "", None),
        (True, "run-skill", "post-approval", False, "", None),
        (True, "run-skill", "report", True, "", "true"),
        (True, "run-skill", "report", True, "---\nrun_skill_report: false\n---\n", "false"),
        (False, "run-skill", "post-approval", True, "", None),
    ],
    ids=[
        "missing",
        "explicit-true",
        "explicit-false",
        "body-source",
        "other-source",
        "question-not-report",
        "completion-report",
        "notification",
        "not-running",
    ],
)
def test_marks_only_new_run_skill_reports(notes, monkeypatch, running, source, question_type, title, header, expected):
    if running:
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", _RUN_ID)
    else:
        monkeypatch.delenv("AGENT_TOOLKIT_RUN_SKILL_ID", raising=False)
    saved_details: dict[str, dict[str, object | None]] = {}

    names = _save(notes, header, source=source, question_type=question_type, title=title, saved_details=saved_details)

    data = _saved(notes)[names[0]]
    assert data.get("run_skill_report") == expected
    assert saved_details[names[0]]["run_skill_report_auto"] is (expected == "true" and not header)


def test_unmarked_report_is_found_by_launcher_check(notes, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", _RUN_ID)
    saved_details: dict[str, dict[str, object | None]] = {}

    names = _save(notes, saved_details=saved_details)

    assert len(names) == 1 and list(_saved(notes)) == names
    assert _saved(notes)[names[0]]["run_skill_run_id"] == _RUN_ID
    assert add.check_run_report_sync(notes, run_id=_RUN_ID) is None
    add.print_entry_details(saved_details[names[0]])
    assert "run_skill_report: 本文に無いため、run-skillの実行中の報告として自動で付けた" in capsys.readouterr().out


@pytest.mark.parametrize("wrong_destination", [False, True])
def test_unmarked_batch_report_passes_save_guard(notes, monkeypatch, tmp_path, wrong_destination):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", _RUN_ID)
    steps: list[tuple[str, str]] = []
    writer = types.SimpleNamespace(record_report_step=lambda step, details: steps.append((step, details["status"])))
    batch = types.SimpleNamespace(report_notes=str(notes), run_id="batch-run")
    monkeypatch.setattr(add, "_active_batch", lambda: (writer, batch))
    destination = None
    if wrong_destination:
        destination = git_repository.init_repository(tmp_path / "other-notes")

    names: list[str] = []
    with pytest.raises(WebInputError, match="同じprivate-notes") if wrong_destination else contextlib.nullcontext():
        names = _save(notes, destination=destination)

    assert steps == [("save-start", "attempted"), ("save-result", "wrong-destination" if wrong_destination else "returned")]
    assert [(data["run_skill_report"], data["run_skill_run_id"]) for data in _saved(notes).values()] == (
        [] if wrong_destination else [("true", "batch-run")]
    )
    assert len(names) == (0 if wrong_destination else 1)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("option", [[], ["--source=user"], ["--source=agent"]])
def test_report_without_specific_source_is_accepted_as_run_skill(notes, monkeypatch, capsys, tmp_path, dry_run, option):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", _RUN_ID)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = tmp_path / "report.md"
    body.write_text("# 報告: 処理結果\n\n確認した。", encoding="utf-8")
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--question-type=post-approval",
        "--target-repo",
        _REPO,
        "--body-file",
        str(body),
        "--review-unavailable-reason",
        "run-skill報告の単体試験のためレビュー起動を省略",
        *option,
    ]

    with pytest.raises(SystemExit) as result:
        atk.main([*argv, *(["--dry-run"] if dry_run else [])], home=tmp_path)

    assert not result.value.code
    assert "sourceが未指定" not in capsys.readouterr().err
    assert [data["source"] for data in _saved(notes).values()] == ([] if dry_run else ["run-skill"])
