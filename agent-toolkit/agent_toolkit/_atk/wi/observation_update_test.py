from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.wi import observation_record, observation_update
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing import git_repository

_NAME = "20261128-232504-001.md"
_FRONT = "---\ntype: awi\nstate: inbox\n---\n"
_HEAD = "## 反映後の観測の再開記録"
_MODE = "- 再開区分: 反映後の観測だけが残る"
_OLD = f"{_HEAD}\n\n{_MODE}\n- 計画: /old\n"
_NEW = f"{_HEAD}\n\n- 再開区分: 再実装へ戻す\n- 条件: 控えを読む"
_APPEND = "別に保存した結果\n\n- 計画: /unrelated\n"
_COMMENT = "## ユーザーコメント\n\nユーザーの記入\n"


@pytest.mark.parametrize("result_heading", ["## 反映内容と反映先\n\n実装\n\n## 処理結果", "## 処理結果", ""])
def test_new_record_is_bounded_and_updates_without_history(tmp_path, monkeypatch, result_heading):
    def no_history(*_args):
        pytest.fail("新形式に旧履歴は不要")

    monkeypatch.setattr(observation_update, "_history", no_history)
    path = tmp_path / _NAME
    literal = f"> {_HEAD}\n> {observation_record.END}\n\n```md\n{_HEAD}\n{observation_record.END}\n```\n"
    source = f"{_FRONT}# 題\n\n{literal}\n{result_heading}\n\n{_COMMENT}"
    first = observation_update.replacement(tmp_path, path, source.encode(), _NEW).decode()
    updated = first
    marker = observation_record.records(updated)[0].boundaries[0]
    lines = observation_record.line_segments(updated)
    lines.insert(marker + 1, f"\n{_APPEND}\n")
    updated = "".join(lines)
    assert observation_record.latest_lines(updated) == _NEW.split("\n")[1:]
    assert observation_record.for_display(updated).count(observation_record.END) == 2
    resent = observation_update.replacement(tmp_path, path, updated.encode(), _NEW).decode()
    assert len(observation_record.records(resent)) == 1
    assert resent.count(_APPEND) == 1
    assert literal in resent and resent.endswith(_COMMENT)
    assert resent == observation_update.replacement(tmp_path, path, resent.encode(), _NEW).decode()
    if result_heading:
        assert resent.index(_NEW) < resent.index(result_heading)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("history", ["detail", "separate", "unknown"])
def test_identical_legacy_body_uses_parent_and_child_blobs(tmp_path: pathlib.Path, history: str):
    origin = f"{_FRONT}# 題\n\n## 処理結果\n\n先行結果\n"
    legacy = f"{origin}\n\n{_OLD}\n\n{_APPEND}"
    path = tmp_path / _NAME
    initial = legacy if history == "unknown" else origin
    git_repository.init_repository(tmp_path, files={_NAME: initial}, commit_message="初期")
    if history == "separate":
        path.write_bytes(f"{origin}\n\n{_OLD}".encode())
        git_repository.commit_all(tmp_path, "共通の追記")
    if history != "unknown":
        path.write_bytes(legacy.encode())
        git_repository.commit_all(tmp_path, "共通の追記")
    assert path.read_text(encoding="utf-8") == legacy
    if history == "unknown":
        with pytest.raises(WebInputError, match="更新範囲を確定できない"):
            observation_update.replacement(tmp_path, path, path.read_bytes(), _NEW)
        assert path.read_text(encoding="utf-8") == legacy
        return
    updated = observation_update.replacement(tmp_path, path, path.read_bytes(), _NEW).decode()
    assert (bool(_APPEND in updated)) is (history == "separate")
    assert observation_record.latest_lines(updated) == _NEW.split("\n")[1:]
    assert "先行結果" in updated and "- 計画: /old" not in updated
    assert git_repository.run_git(tmp_path, "show", f"HEAD:{_NAME}").stdout == legacy


def test_generated_end_must_not_be_inside_code(tmp_path: pathlib.Path):
    contents = f"{_FRONT}# 題\n\n## 処理結果\n"
    with pytest.raises(WebInputError, match="生成候補"):
        observation_update.replacement(tmp_path, tmp_path / _NAME, contents.encode(), f"{_NEW}\n```")
