from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._common.quotation_heading import FORMER_QUOTATION_HEADING
from agent_toolkit._common.wi_archive import Record, encode, ledger_path
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _setup_notes

_REPO = "github.com/example/repo"
_WORD = "合言葉"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.chdir(tmp_path)
    return _setup_notes(tmp_path)


def _save(notes: pathlib.Path, number: int, body: str, *, kind: str = "awi", **metadata: object) -> pathlib.Path:
    path = notes / "2026" / "11" / f"20261101-000000-{number:03}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {"target_repo": _REPO, "type": kind, "state": "adopted", **metadata}
    path.write_text(frontmatter.serialize_frontmatter(fields, body), encoding="utf-8")
    return path


def _grep(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *options: str) -> str:
    argv = ["wi", "grep", "--skip-pull", "--user-text", "--state=all", "--target-repo=all", *(options or ("-F", _WORD))]
    with pytest.raises(SystemExit) as stopped:
        atk.main(argv, home=tmp_path)
    assert stopped.value.code == 0
    return capsys.readouterr().out


def _thread() -> uwi_thread.Thread:
    choices = (uwi_thread.Choice("はい"), uwi_thread.Choice("いいえ"))
    question = uwi_thread.QuestionInput(question="保存を速くしてよいですか？", choices=choices, body=f"担当の{_WORD}の説明")
    thread = uwi_thread.new_question_thread(question)
    first = uwi_thread.user_post(f"{_WORD}を使って\n\n二行目も{_WORD}", post_id="reply0000001")
    return thread.with_posts([*thread.posts, first, uwi_thread.agent_post(f"担当の{_WORD}の返事", kind="reply")])


def test_a_reply_is_shown_once_in_full_with_its_question(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _save(notes, 1, _thread().render(), kind="uwi", source="process-wi")
    shown = _grep(tmp_path, capsys)
    assert shown.count(f"{_WORD}を使って\n\n二行目も{_WORD}") == 1
    assert path.name in shown and "reply0000001" in shown and "問い: 保存を速くしてよいですか？" in shown
    assert "担当の" not in shown


def test_a_question_asked_by_the_user_is_found_with_escaped_characters(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    question = uwi_thread.QuestionInput(question='"保存"は<自動>か？', choices=(uwi_thread.Choice("答えて"),))
    _save(notes, 1, uwi_thread.new_question_thread(question, author="user").render(), kind="uwi")
    assert '"保存"は<自動>か？' in _grep(tmp_path, capsys, "-F", '"保存"は<自動>')


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            f"# 依頼\n\n担当の{_WORD}\n\n## ユーザーコメント\n\n{_WORD}に直して\n\n### 補足\n\n続き\n",
            f"{_WORD}に直して\n\n### 補足\n\n続き",
        ),
        (f"# 依頼\n\n## {FORMER_QUOTATION_HEADING}\n\n> {_WORD}が遅い\n\n## 原因分析\n\n担当の{_WORD}\n", f"> {_WORD}が遅い"),
        (
            f"# 依頼\n\n## 追記: 表示\n\n担当の{_WORD}\n\n### ユーザー発言の逐語引用（追加）\n\n> {_WORD}も\n\n### 完成条件\n\n担当の{_WORD}\n",
            f"> {_WORD}も",
        ),
    ],
    ids=["comment", "former-heading", "nested-heading"],
)
def test_sections_written_by_the_user_are_found(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, expected: str
) -> None:
    _save(notes, 1, body, source="add-awi-by-user")
    shown = _grep(tmp_path, capsys)
    assert shown.count("--- ") == 1 and expected in shown
    assert "担当の" not in shown and "書き手は未確認" not in shown


def test_an_answer_of_the_former_format_is_shown_with_its_question(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = "<!-- ユーザーはこの行以降に回答を追記する -->"
    result = f"## 処理結果\n\n- メモ: 担当の{_WORD}"
    _save(
        notes,
        1,
        f"## 質問\n\n# 消してよいか\n\n担当の{_WORD}\n\n## 回答\n\n{marker}\n{_WORD}は残して\n\n{result}\n",
        kind="uwi",
    )
    shown = _grep(tmp_path, capsys)
    assert "問い: 消してよいか" in shown and f"{_WORD}は残して" in shown
    assert marker not in shown and "担当の" not in shown


@pytest.mark.parametrize("heading", ["追記: 調査", "追記（2026-11-02の実測）", "点検の観点（2026-11-02追記）", "保留"])
def test_a_body_without_a_source_is_marked_and_limited_to_what_was_submitted(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], heading: str
) -> None:
    added = f"\n## {heading}\n\n担当の{_WORD}\n\n## 処理結果\n\n担当の{_WORD}\n"
    quoted = f"\n## ユーザー発言の逐語引用\n\n> {_WORD}の引用\n"
    _save(notes, 1, f"# {_WORD}を足して\n{quoted}{added}")
    _save(notes, 2, f"# 詳細化した{_WORD}\n", detailed=True)
    _save(notes, 3, f"# 起草した{_WORD}\n", source="session-review")
    shown = _grep(tmp_path, capsys)
    assert shown.count("--- ") == 2 and shown.count(f"> {_WORD}の引用") == 1
    body = next(part for part in shown.split("--- ") if f"# {_WORD}を足して" in part)
    assert "書き手は未確認" in body and "引用" not in body
    assert "担当の" not in shown and "詳細化した" not in shown and "起草した" not in shown


def test_other_outputs_count_utterances(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _save(notes, 1, _thread().render(), kind="uwi", source="process-wi")
    _save(notes, 2, f"# 担当の{_WORD}\n", source="process-wi")
    assert _grep(tmp_path, capsys, "-c", "-F", _WORD) == f"{path.name}:1\n"
    assert _grep(tmp_path, capsys, "-l", "-F", _WORD) == f"{path.name}\n"
    summary = json.loads(_grep(tmp_path, capsys, "--summary-only", "-F", "-e", _WORD, "-e", "二行目", "-e", "担当の"))
    assert (summary["filename"], summary["match_count"], summary["patterns"]) == (path.name, 1, [_WORD, "二行目"])


def test_utterances_moved_to_the_history_are_found(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repository.init_repository(notes)
    metadata: dict[str, object] = {"target_repo": _REPO, "type": "uwi", "state": "adopted", "source": "process-wi"}
    path = _save(notes, 1, _thread().render(), kind="uwi", source="process-wi")
    relative = path.relative_to(notes).as_posix()
    commit = git_repository.commit_all(notes, "保存")
    blob = git_repository.git_output(notes, "rev-parse", f"HEAD:{relative}")
    ledger = ledger_path(notes, "202611")
    ledger.parent.mkdir()
    ledger.write_bytes(
        encode({path.name: Record(relative, commit, blob, metadata, True, "2026-11-02T00:00:00+00:00", "処理日時")})
    )
    path.unlink()
    git_repository.commit_all(notes, "退避")
    assert f"{_WORD}を使って" in _grep(tmp_path, capsys)
