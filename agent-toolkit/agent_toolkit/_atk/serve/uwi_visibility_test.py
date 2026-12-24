import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import NEW_QUESTION_TYPES, POST_APPROVAL_CHOICES, WI_TYPE_UWI
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes

_BODIES = {
    "choice": (question_json("どちらの表示名を使いますか？", ("短い名前", "長い名前")), "test"),
    "yes-no": ("表示名を短くしますか？", None),
    "post-approval": (question_json("実施した対応で問題ありませんか？", POST_APPROVAL_CHOICES), "test"),
    "report": ("# 報告: 表示名を短くしました\n\n一覧の表示名を短くした。", "test"),
}

_NORMAL_VIEW = {"view": "normal", "type": "all", "status": "active", "answered": "all"}


@pytest.mark.parametrize("question_type", NEW_QUESTION_TYPES)
def test_saved_uwi_is_visible_in_normal_and_waiting_views(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, question_type: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    body, source = _BODIES[question_type]
    if body.startswith("{"):
        question_file = tmp_path / "question.json"
        question_file.write_text(body, encoding="utf-8")
        argv = ["wi", "add", "--target-repo=github.com/example/repo", "--type=uwi", f"--source={source}"]
        argv += [f"--question-type={question_type}", "--question-file", str(question_file)]
        with pytest.raises(SystemExit) as finished:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        assert finished.value.code == 0
    else:
        args = _cmd_add_args(tmp_path, body, source=source, entry_type=WI_TYPE_UWI)
        args.question_type = question_type
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
    [saved] = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "inbox"

    operations = wi_operations.Operations(notes)
    for view in (_NORMAL_VIEW, {"view": "waiting"}):
        entries, warnings = operations.entries_with_warnings(view)
        assert not warnings
        assert [entry["filename"] for entry in entries] == [saved.name], view
