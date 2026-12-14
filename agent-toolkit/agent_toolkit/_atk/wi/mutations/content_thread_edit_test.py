"""スレッド形式のUWIの本文全体の編集を、入口（画面の保存APIと`atk wi edit --body-file`）・項目の種類・入力の組で確かめる。

2つの入口は同じ`normalize_thread_edit`を通るため、同じ組では同じ結果（正規化して保存するか、理由と次の操作を示して拒否し
保存内容を変えない）になる。
pyfltr: allow-comment
"""

import dataclasses
import pathlib
import re
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add_validation, constants, frontmatter, uwi_thread
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.mutations import entry_edit
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.serve_app_support import _serve_app
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_support import _disable_transition_git
from agent_toolkit._testing.wi_sync_stub import disable_git_sync
from agent_toolkit.atk_test import _setup_notes

_NAME = "20261214-000000-099.md"


def _own_question(posts: int) -> tuple[str, uwi_thread.Thread]:
    body = add_validation.thread_body("今週の予定をきめますか？\n\n背景", {}, question_type="yes-no", choices=None, source=None)
    thread = uwi_thread.parse(body)
    if posts == 2:
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post("補足です")])
    return "yes-no", thread


def _report(posts: int) -> tuple[str, uwi_thread.Thread]:
    thread = uwi_thread.new_report_thread("# 報告: 通知\n\n報告の本文")
    if posts == 2:
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post("気になる点があります")])
    return "report", thread


def _post_approval(posts: int) -> tuple[str, uwi_thread.Thread]:
    fixed = uwi_thread.QuestionInput(
        question=uwi_thread.POST_APPROVAL_QUESTION,
        choices=tuple(uwi_thread.Choice(label) for label in constants.POST_APPROVAL_CHOICES),
        reason=None,
        verification=None,
    )
    thread = uwi_thread.new_report_thread("# 報告: 通知\n\n報告の本文", question=fixed)
    if posts == 2:
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post(constants.POST_APPROVAL_CHOICES[1])])
    return "post-approval", thread


def _agent_question(posts: int) -> tuple[str, uwi_thread.Thread]:
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B"), body="背景"))
    thread = uwi_thread.new_question_thread(question)
    if posts == 2:
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post("A")])
    return "choice", thread


_KINDS: dict[str, Callable[[int], tuple[str, uwi_thread.Thread]]] = {
    "own-question": _own_question,
    "report": _report,
    "post-approval": _post_approval,
    "agent-question": _agent_question,
}


def _retitle(body: str, thread: uwi_thread.Thread) -> str:
    return body.replace(f"# {thread.title}\n", f"# {thread.title}を直した\n", 1)


def _paragraph_under_title(body: str, thread: uwi_thread.Thread) -> str:
    return body.replace(f"# {thread.title}\n", f"# {thread.title}\n\n追記の段落\n", 1)


def _end_marker_removed(body: str, _thread: uwi_thread.Thread) -> str:
    return body.replace(uwi_thread.THREAD_END_MARKER, "")


def _markers_removed(_body: str, thread: uwi_thread.Thread) -> str:
    return f"# {thread.title}\n\n直した本文\n"


_INPUTS: dict[str, Callable[[str, uwi_thread.Thread], str]] = {
    "title-only": _retitle,
    "paragraph-under-title": _paragraph_under_title,
    "end-marker-removed": _end_marker_removed,
    "markers-removed": _markers_removed,
}

# 受理する組と、保存後の表題・1件目の本文・問い。載せない組は拒否する。  pyfltr: allow-comment
_ACCEPTED: dict[tuple[str, int, str], tuple[str, str, str | None]] = {
    ("own-question", 1, "title-only"): ("今週の予定をきめますか？を直した", "背景", "今週の予定をきめますか？を直した"),
    ("own-question", 2, "title-only"): ("今週の予定をきめますか？を直した", "背景", "今週の予定をきめますか？を直した"),
    ("report", 1, "title-only"): ("報告: 通知を直した", "報告の本文", None),
    ("report", 1, "markers-removed"): ("報告: 通知", "直した本文", None),
    ("post-approval", 1, "title-only"): ("報告: 通知を直した", "報告の本文", uwi_thread.POST_APPROVAL_QUESTION),
    ("post-approval", 1, "markers-removed"): ("報告: 通知", "直した本文", uwi_thread.POST_APPROVAL_QUESTION),
}

_CASES = [(kind, posts, change) for kind in _KINDS for posts in (1, 2) for change in _INPUTS]


@pytest.fixture
def notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = _setup_notes(tmp_path)
    disable_git_sync(monkeypatch)
    _disable_transition_git(monkeypatch)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "pull", lambda *_args, **_kwargs: None)
    return root


def _write(notes: pathlib.Path, kind: str, posts: int) -> tuple[pathlib.Path, str, uwi_thread.Thread]:
    question_type, thread = _KINDS[kind](posts)
    path = _fixed_path(notes, _NAME)
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/foo", "question_type": question_type}
    text = frontmatter.serialize_frontmatter(data, thread.render())
    path.write_text(text, encoding="utf-8")
    return path, text, thread


async def _save_from_screen(notes: pathlib.Path, before: str, after: str) -> tuple[bool, str]:
    client = _serve_app(notes).test_client()
    response = await client.put(f"/api/entries/inbox/{_NAME}", json={"content": after, "expected_content": before})
    if response.status_code == 200:
        return True, ""
    assert response.status_code == 400, await response.get_data(as_text=True)
    payload = await response.get_json()
    assert payload["next_action"], payload
    return False, payload["error"]


def _save_from_cli(tmp_path: pathlib.Path, body: str, capsys: pytest.CaptureFixture[str]) -> tuple[bool, str]:
    body_path = tmp_path / "body.md"
    body_path.write_text(body, encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "edit", _NAME, "--body-file", str(body_path)], home=tmp_path)
    err = capsys.readouterr().err
    if exc_info.value.code == 0:
        return True, ""
    assert exc_info.value.code == 1, err
    assert "編集を拒否した" in err and "次の操作" in err, err
    assert "--question-file" not in err, "`atk wi edit`に無いオプションを案内した"
    return False, err


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["screen", "cli"])
@pytest.mark.parametrize(("kind", "posts", "change"), _CASES)
async def test_thread_edit_matrix(
    entry: str,
    kind: str,
    posts: int,
    change: str,
    notes: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, before, thread = _write(notes, kind, posts)
    edited_body = _INPUTS[change](thread.render(), thread)
    if entry == "screen":
        accepted, message = await _save_from_screen(notes, before, before.replace(thread.render(), edited_body))
    else:
        accepted, message = _save_from_cli(tmp_path, edited_body, capsys)
    saved = path.read_text(encoding="utf-8")
    expected = _ACCEPTED.get((kind, posts, change))
    if expected is None:
        assert not accepted, f"拒否されるはずの組が保存された: {saved}"
        assert saved == before
        assert "Traceback" not in message
        assert re.search(r"(?<!エージェントは)`atk wi reply", message) is None, "ユーザーにエージェントの投稿の操作を勧めた"
        return
    assert accepted, message
    result = uwi_thread.parse(uwi_thread.body_of(saved))
    title, body, question = expected
    assert (result.title, result.posts[0].body, result.posts[0].question) == (title, body, question)
    assert [post.id for post in result.posts] == [post.id for post in thread.posts]
    assert result.posts[1:] == thread.posts[1:]


def test_normalized_edit_is_idempotent() -> None:
    """正規化した本文をもう一度通しても変わらない。

    `--body-file`は正規化した後に、保存の処理でもう一度同じ関数を通る。
    pyfltr: allow-comment
    """
    for kind, posts, change in _ACCEPTED:
        question_type, thread = _KINDS[kind](posts)
        data: dict[str, object] = {"type": "uwi", "question_type": question_type}
        stored = thread.render()
        once = entry_edit.normalize_thread_edit(data, data, stored, _INPUTS[change](stored, thread))
        assert entry_edit.normalize_thread_edit(data, data, stored, once) == once, (kind, posts, change)


def test_own_question_keeps_separately_written_question() -> None:
    """表題と別に書いた問いは、表題だけを直しても保つ。  pyfltr: allow-comment"""
    _type, thread = _own_question(1)
    first = dataclasses.replace(thread.posts[0], question="別に書いた問い？")
    stored = thread.with_posts([first]).render()
    data: dict[str, object] = {"type": "uwi", "question_type": "yes-no"}
    edited = stored.replace(f"# {thread.title}\n", "# 表題を直した\n", 1)
    result = uwi_thread.parse(entry_edit.normalize_thread_edit(data, data, stored, edited))
    assert (result.title, result.posts[0].question) == ("表題を直した", "別に書いた問い？")


@pytest.mark.parametrize("make", [_report, _post_approval])
def test_report_title_must_keep_report_prefix(make: Callable[[int], tuple[str, uwi_thread.Thread]]) -> None:
    question_type, thread = make(1)
    stored = thread.render()
    data: dict[str, object] = {"type": "uwi", "question_type": question_type}
    with pytest.raises(WebInputError, match="報告: "):
        entry_edit.normalize_thread_edit(data, data, stored, stored.replace("# 報告: 通知\n", "# 通知\n", 1))
