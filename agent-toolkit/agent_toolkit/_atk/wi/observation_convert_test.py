import datetime
import pathlib

import pytest

from agent_toolkit._atk.wi import observation_convert, observation_record
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import entry_path, with_observation

leaf_git_commands = git_repository.leaf_git_commands
_NOW = datetime.datetime(2026, 12, 23, tzinfo=datetime.UTC).timestamp()
_COMMIT = "a" * 40
_OLD = f"""---
type: awi
state: processing
---

# 件名

## 反映後の観測の再開記録
- 再開区分: 反映後の観測だけが残る
- 実装commit: {_COMMIT}
- 残る条件: 完成条件2
- 観測できる最も早い時刻: 2026-12-25T16:00:00+09:00（この時刻まで起動しない）
- 確認期限: 2027-01-20T12:00:00+09:00
- 計画: 計画なし
- 観測先への反映: {{"公開HEAD":"{"b" * 40}","反映確認時刻":"2026-12-22T17:02:00+09:00","結果":"公開の記録"}}
- 観測待機: なし
"""


def test_a_note_after_a_time_no_longer_hides_the_time() -> None:
    value = observation_convert.parse(_OLD, _NOW)
    assert value == observation_record.Observation(
        "observe",
        commit=_COMMIT,
        remaining=("- 残る条件: 完成条件2\n- 観測できる最も早い時刻: 2026-12-25T16:00:00+09:00（この時刻まで起動しない）"),
        earliest="2026-12-25T16:00:00+09:00",
        deadline="2027-01-20T12:00:00+09:00",
        plan="計画なし",
        reflection=observation_record.Reflection("b" * 40, "2026-12-22T17:02:00+09:00", "公開の記録"),
        waiting="none",
    )


@pytest.mark.parametrize("remaining", ["1行の条件", "- 1つ目\n\n## 見出しに見える行\n- 計画: 別の値"])
def test_displayed_text_carries_every_value_for_older_hosts(remaining: str) -> None:
    value = observation_record.Observation(
        "observe", commit=_COMMIT, remaining=remaining, deadline="2027-01-20T12:00:00+09:00", plan="計画なし"
    )
    assert observation_convert.parse(f"---\n---\n{observation_record.render(value)}", _NOW) == value


@pytest.mark.usefixtures("leaf_git_commands")
def test_each_clone_converts_once_and_takes_over_text_from_older_hosts(tmp_path: pathlib.Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    saved = with_observation(_OLD.split("\n## ", 1)[0], commit=_COMMIT, deadline="2027-01-20T12:00:00+09:00")
    texts = {
        "20261222-100000-001.md": _OLD,
        "20261222-100000-002.md": saved.replace("- 再開区分: 反映後の観測だけが残る", "- 再開区分: 再実装へ戻す"),
        "20261222-100000-003.md": saved.replace("- 実装commit", "- 実装のcommit"),
        "20261222-100000-004.md": saved.replace("## 反映後の観測の再開記録", "## 残った確認"),
        "20261222-100000-005.md": _OLD.replace("state: processing", "state: adopted"),
    }
    paths = [entry_path(notes, name) for name in texts]
    for path, text in zip(paths, texts.values(), strict=True):
        path.write_text(text, encoding="utf-8")
    git_repository.commit_all(notes, "更新前の版が書いた記録")

    assert observation_convert.run_once(notes) == 2
    resumes = [(value.resume if (value := observation_record.read(path.read_text("utf-8"))) else None) for path in paths]
    assert resumes == ["observe", "reimplement", "observe", "observe", None]
    first = paths[0].read_text(encoding="utf-8")
    assert first.split("\n---\n", 1)[1] == _OLD.split("\n---\n", 1)[1]
    assert git_repository.git_output(notes, "status", "--porcelain") == ""

    paths[1].write_text(_OLD, encoding="utf-8")
    assert observation_convert.run_once(notes) == 0
    assert paths[1].read_text(encoding="utf-8") == _OLD
