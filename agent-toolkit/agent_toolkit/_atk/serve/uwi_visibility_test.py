"""`atk wi add`で保存したUWIが、ユーザーが普段見るatk serveの表示に出ることを確かめる。  pyfltr: allow-comment

ユーザーは通常表示と判断待ちだけを見るため、保存直後にどちらにも出ない種類は読まれないまま残る。
"""

import pathlib

import pytest

from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import NEW_QUESTION_TYPES, WI_TYPE_UWI
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes

_QUESTION = f"\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
_BODIES = {
    "choice": (f"どちらの表示名を使いますか？{_QUESTION}", ["短い名前", "長い名前"]),
    "yes-no": (f"表示名を短くしますか？{_QUESTION}", None),
    "post-approval": (f"実施した対応で問題ありませんか？{_QUESTION}", None),
    "report": ("# 報告: 表示名を短くしました\n\n一覧の表示名を短くした。", None),
}
"""種類ごとの保存できる本文と選択肢。種類を足したら、ここへ本文が無いため試験が失敗する。  pyfltr: allow-comment"""

_NORMAL_VIEW = {"view": "normal", "type": "all", "status": "active", "answered": "all"}
"""画面の通常表示が送る条件（`wi_list_render.js`の`buildQuery`）。  pyfltr: allow-comment"""


@pytest.mark.parametrize("question_type", NEW_QUESTION_TYPES)
def test_saved_uwi_is_visible_in_normal_and_waiting_views(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, question_type: str
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    body, choices = _BODIES[question_type]
    args = _cmd_add_args(tmp_path, body, source="test", entry_type=WI_TYPE_UWI)
    args.question_type = question_type
    args.choices = choices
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
