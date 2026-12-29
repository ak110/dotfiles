from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import attachments, conflict_copy, entry_merge, frontmatter, user_comment, uwi_thread
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.wi_entry_files import entry_path

_FIRST = "20261125-101303-001.md"
_SECOND = "20261125-101303-002.md"
_ANSWERED = "20261125-101303-003.md"
_PATH = f"2026/11/{_FIRST}"
_HISTORY = "attachments/20261125-101303-001/history.md"


def _entry(metadata: str, body: str, *, kind: str = "awi") -> str:
    return f"---\ntype: {kind}\n{metadata}\n---\n{body}"


_BASE = _entry("state: inbox", "\n# 本文\n")


@pytest.mark.parametrize(
    ("upstream", "local", "expected"),
    [
        pytest.param(
            _entry("state: inbox", "\n# 本文\n\n上流\n"),
            _entry("state: inbox", "\n# 本文\n\n手元\n"),
            _entry("state: inbox", "\n# 本文\n\n上流\n\n手元\n"),
            id="both-append",
        ),
        pytest.param(
            _entry("state: processing\nowner: a", "\n# 本文\n"),
            _entry("state: inbox\ncooldown_until: '2027'", "\n# 本文\n\n手元\n"),
            _entry("state: processing\nowner: a\ncooldown_until: '2027'", "\n# 本文\n\n手元\n"),
            id="different-keys",
        ),
        pytest.param(
            _entry("state: processing\nowner: a", "\n# 直した本文\n"),
            _entry("state: processing\nowner: b", "\n# 本文\n"),
            None,
            id="same-key",
        ),
        pytest.param(_entry("state: hold", "\n# 本文\n"), _entry("state: adopted", "\n# 本文\n"), None, id="same-state-key"),
        pytest.param(_entry("state: inbox", "\n# 上流\n"), _entry("state: inbox", "\n# 手元\n"), None, id="same-line"),
        pytest.param(
            _entry("state: adopted", "\n# 本文\n\n## 処理結果\n"),
            _entry("state: inbox", "\n# 本文\n\n追加の要求\n"),
            None,
            id="append-to-settled",
        ),
        pytest.param("壊れた項目\n", _entry("state: hold", "\n# 本文\n"), None, id="broken"),
    ],
)
def test_entry_is_merged_only_when_no_judgment_is_needed(upstream: str, local: str, expected: str | None) -> None:
    assert entry_merge.merge(_PATH, _BASE, upstream, local) == expected


@pytest.mark.parametrize("added", ["補足\n", "## 処理結果\n\n結果\n"])
@pytest.mark.parametrize("comment_first", [True, False])
@pytest.mark.parametrize("noted", [False, True])
def test_append_stays_out_of_a_user_comment(added: str, comment_first: bool, noted: bool) -> None:
    commented = user_comment.update_user_comment(f"{_BASE}\n前の補足\n" if noted else _BASE, "ユーザーの要求")
    appended = f"{_BASE}\n{added}"
    pair = (commented, appended) if comment_first else (appended, commented)
    merged = entry_merge.merge(_PATH, _BASE, *pair)
    assert merged is not None and user_comment.extract_user_comment(merged) == "ユーザーの要求"
    head, _ = user_comment.split_before_user_comment(merged)
    assert added in head and ("前の補足" in head) is noted


@pytest.mark.parametrize("comment_first", [True, False])
@pytest.mark.parametrize("unclosed", ["\n# 本文\n\n```text\nログ\n", "\n```text\n\n# 本文\n"], ids=["append", "rewrite"])
def test_user_comment_stays_readable_beside_an_unclosed_block(comment_first: bool, unclosed: str) -> None:
    pair = (user_comment.update_user_comment(_BASE, "ユーザーの要求"), _entry("state: inbox", unclosed))
    upstream, local = pair if comment_first else reversed(pair)
    assert entry_merge.merge(_PATH, _BASE, upstream, local) is None
    kept = conflict_copy.choose(_BASE.encode(), upstream.encode(), local.encode()).decode()
    assert user_comment.extract_user_comment(kept) == "ユーザーの要求"


def test_removed_user_comment_is_merged_with_a_change_elsewhere() -> None:
    base = user_comment.update_user_comment(_entry("state: inbox", "\n# 本文\n\n一\n\n二\n\n三\n"), "ユーザーの要求")
    removed = user_comment.update_user_comment(base, "")
    assert entry_merge.merge(_PATH, base, removed, base.replace("# 本文", "# 直した題")) == removed.replace(
        "# 本文", "# 直した題"
    )


@pytest.mark.parametrize("comment_first", [True, False])
@pytest.mark.parametrize(
    ("rewritten", "merged"),
    [("\n# 直した題\n\n末尾\n", True), ("\n# 本文\n\n直した末尾\n", False), ("\n# 本文\n", False)],
)
def test_rewrite_is_merged_only_apart_from_a_user_comment(rewritten: str, merged: bool, comment_first: bool) -> None:
    base = _entry("state: inbox", "\n# 本文\n\n末尾\n")
    pair = (user_comment.update_user_comment(base, "ユーザーの要求"), _entry("state: inbox", rewritten))
    result = entry_merge.merge(_PATH, base, *(pair if comment_first else reversed(pair)))
    expected = user_comment.update_user_comment(_entry("state: inbox", rewritten), "ユーザーの要求")
    assert result == (expected if merged else None)


def test_user_comments_on_both_sides_stop() -> None:
    pair = (user_comment.update_user_comment(_BASE, text) for text in ("甲", "乙"))
    assert entry_merge.merge(_PATH, _BASE, *pair) is None


@pytest.mark.parametrize("confirm_first", [True, False])
def test_reply_added_during_confirmation_stays_unconfirmed(confirm_first: bool) -> None:
    base = _entry("state: processing\nunconfirmed_reply: 'true'", "\n# 質問\n\n前の返事\n", kind="uwi")
    confirmed = _entry("state: processing", "\n# 質問\n\n前の返事\n", kind="uwi")
    replied = base + "\n次の返事\n"
    sides = (confirmed, replied) if confirm_first else (replied, confirmed)
    assert entry_merge.merge(_PATH, base, *sides) == replied
    held = base.replace("state: processing", "state: hold")
    assert entry_merge.merge(_PATH, base, confirmed, held) == confirmed.replace("state: processing", "state: hold")


def test_uwi_posts_stop_while_other_changes_are_merged() -> None:
    base, first, second = (
        _entry("state: inbox", body, kind="uwi") for body in ("\n問い\n", "\n問い\n\n回答\n", "\n問い\n\n返事\n")
    )
    assert entry_merge.merge(_PATH, base, first, second) is None
    cooled = _entry("state: inbox\ncooldown_until: '2027'", "\n問い\n", kind="uwi")
    assert entry_merge.merge(_PATH, base, first, cooled) == _entry(
        "state: inbox\ncooldown_until: '2027'", "\n問い\n\n回答\n", kind="uwi"
    )


@pytest.mark.parametrize(
    ("base", "upstream", "local", "expected"),
    [
        (None, "上流\n", "手元\n", "上流\n手元\n"),
        ("前\n", "前\n上流\n", "前\n手元\n", "前\n上流\n手元\n"),
        ("前\n", "前\n上流", "前\n手元\n", "前\n上流\n手元\n"),
        ("前", "前の続き\n", "前\n手元\n", None),
        ("前\n", "直した\n", "前\n手元\n", None),
    ],
)
def test_history_keeps_both_appended_records(base: str | None, upstream: str, local: str, expected: str | None) -> None:
    assert entry_merge.merge(_HISTORY, base, upstream, local) == expected


def test_other_files_are_not_merged() -> None:
    for path in ("plans/a.md", "attachments/20261125-101303-001/log.txt", "README.md"):
        assert entry_merge.merge(path, "", "上流\n", "手元\n") is None
    assert entry_merge.merge(_PATH, None, _BASE, _BASE.replace("本文", "別")) is None


class _Hosts:
    def __init__(self, root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self._root, self._monkeypatch, self._capsys = root, monkeypatch, capsys
        remote = git.init_bare_repository(root / "remote.git")
        self.a = git.init_repository(root / "a/notes", initial_branch="main", origin=str(remote))
        for name in (_FIRST, _SECOND):
            entry_path(self.a, name, state="inbox").write_text(
                "---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n# 題名\n\n本文。\n", encoding="utf-8"
            )
        question = uwi_thread.new_question_thread(
            uwi_thread.QuestionInput("進めてよいか", (uwi_thread.Choice("はい"), uwi_thread.Choice("いいえ")))
        )
        entry_path(self.a, _ANSWERED, state="inbox").write_text(
            "---\ntarget_repo: github.com/example/foo\ntype: uwi\nquestion_type: single-choice\nstate: inbox\n---\n"
            + question.render(),
            encoding="utf-8",
        )
        git.commit_all(self.a, "WI")
        git.run_git(self.a, "push", "--quiet", "-u", "origin", "main")
        project = git.init_repository(root / "project", initial_branch="main", origin="https://github.com/example/foo")
        monkeypatch.chdir(project)
        (root / "b").mkdir()
        git.run_git(root, "clone", "--quiet", str(remote), "b/notes")
        self.b = root / "b/notes"

    def run(self, notes: pathlib.Path, *args: str) -> tuple[int, str]:
        self._monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        self._capsys.readouterr()
        with pytest.raises(SystemExit) as exited:
            atk.main(["wi", *args], home=notes.parent)
        output = self._capsys.readouterr()
        assert exited.value.code is None or isinstance(exited.value.code, int)
        return exited.value.code or 0, output.out + output.err

    def ok(self, notes: pathlib.Path, *args: str) -> None:
        code, output = self.run(notes, *args)
        assert code == 0, output

    def append(self, notes: pathlib.Path, name: str, text: str) -> None:
        draft = self._root / "draft.md"
        draft.write_text(text, encoding="utf-8")
        self.ok(notes, "edit", name, "--append", "--body-file", str(draft))

    def sync(self) -> None:
        self.ok(self.a, "commit")
        self.ok(self.b, "commit")
        self.ok(self.a, "pull")
        assert git.git_output(self.a, "rev-parse", "HEAD") == git.git_output(self.b, "rev-parse", "HEAD")
        for notes in (self.a, self.b):
            self.append(notes, _SECOND, "次の操作\n")
            self.ok(notes, "commit")
        self.ok(self.a, "pull")

    def text(self, name: str) -> str:
        first, second = (entry_path(notes, name, state="inbox").read_text(encoding="utf-8") for notes in (self.a, self.b))
        assert first == second
        return first


@pytest.fixture(name="hosts")
def _hosts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Hosts:
    monkeypatch.setenv("AGENT_TOOLKIT_DISABLE_BACKGROUND_SYNC", "1")
    return _Hosts(tmp_path, monkeypatch, capsys)


_TWO_HOSTS = pytest.mark.cpu_limit(4.0, reason="2つのクローンでWIを変えて送り、取り込みと次の操作までを実Gitで通す。")


@_TWO_HOSTS
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("names", [(_FIRST, _SECOND), (_FIRST, _FIRST)], ids=["different", "same"])
def test_histories_added_on_two_hosts_are_kept(hosts: _Hosts, names: tuple[str, str], existing: bool) -> None:
    if existing:
        hosts.append(hosts.a, _FIRST, "## 経緯: 前\n\n前の記録\n")
        hosts.ok(hosts.a, "commit")
        hosts.ok(hosts.b, "pull")
    hosts.append(hosts.a, names[0], "## 経緯: 甲\n\n甲の記録\n")
    hosts.append(hosts.b, names[1], "## 経緯: 乙\n\n乙の記録\n")
    hosts.sync()
    for name, record in zip(names, ("甲の記録", "乙の記録"), strict=True):
        for notes in (hosts.a, hosts.b):
            assert record in attachments.read_attachment(notes, name, "history.md")[0].decode()
    assert not (hosts.a / "attachments/cumulative-bytes").exists()


@_TWO_HOSTS
def test_attachments_and_repeated_appends_on_two_hosts_are_kept(hosts: _Hosts, tmp_path: pathlib.Path) -> None:
    for notes, name in ((hosts.a, "a.txt"), (hosts.b, "b.txt")):
        (tmp_path / name).write_text(name, encoding="utf-8")
        for index in range(2):
            hosts.append(notes, _FIRST, f"{name}の補足{index}\n")
    hosts.sync()
    text = hosts.text(_FIRST)
    assert [text.index(f"{name}の補足{index}") for name in ("a.txt", "b.txt") for index in range(2)] == sorted(
        text.index(f"{name}の補足{index}") for name in ("a.txt", "b.txt") for index in range(2)
    )
    hosts.ok(hosts.a, "attach", _FIRST, str(tmp_path / "a.txt"))
    hosts.ok(hosts.b, "attach", _SECOND, str(tmp_path / "b.txt"))
    hosts.ok(hosts.a, "pull")
    assert [path.name for name in (_FIRST, _SECOND) for path in attachments.paths(hosts.a, name)] == ["a.txt", "b.txt"]


@_TWO_HOSTS
@pytest.mark.parametrize("change", ["cooldown", "append"])
def test_start_and_other_change_are_kept(hosts: _Hosts, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    if change == "cooldown":
        hosts.ok(hosts.b, "edit", _FIRST, "--cooldown-until=2027-06-01T00:00:00+09:00", "--cooldown-reason=根拠")
    else:
        hosts.append(hosts.b, _FIRST, "手元の補足\n")
    with monkeypatch.context() as patch:
        patch.setenv("AI_AGENT", "1")
        patch.setenv("CLAUDE_CODE_SESSION_ID", "11111111-1111-4111-8111-111111111111")
        hosts.ok(hosts.a, "start-processing", _FIRST)
    hosts.sync()
    parsed = frontmatter.parse_frontmatter(hosts.text(_FIRST))
    assert parsed is not None
    data, body = parsed
    assert data["state"] == "processing" and data["owner"]
    assert "cooldown_until" in data if change == "cooldown" else "手元の補足" in body


@_TWO_HOSTS
@pytest.mark.parametrize("case", ["state", "uwi"])
def test_changes_needing_judgment_keep_both_versions(hosts: _Hosts, tmp_path: pathlib.Path, case: str) -> None:
    if case == "state":
        hosts.ok(hosts.a, "hold", _FIRST)
        hosts.ok(hosts.b, "reject", _FIRST, "--note=不要", "--skip-push")
        name = _FIRST
    else:
        hosts.ok(hosts.a, "answer", _ANSWERED, "回答の本文")
        reply = tmp_path / "reply.md"
        reply.write_text("返事の本文\n", encoding="utf-8")
        hosts.ok(hosts.b, "reply", _ANSWERED, "--body-file", str(reply))
        name = _ANSWERED
    hosts.ok(hosts.a, "commit")
    code, output = hosts.run(hosts.b, "commit")
    assert code == 0 and name in output and "atk wi detach" in output
    hosts.sync()
    (copy,) = conflict_copy.pending(hosts.a, name)
    other = attachments.read_attachment(hosts.a, name, copy)[0].decode()
    if case == "state":
        assert "state: hold" in hosts.text(name) and "不要" in other
        code, output = hosts.run(hosts.a, "adopt", name, "--note=済み")
        assert code != 0 and copy in output and "atk wi detach" in output
        hosts.ok(hosts.a, "detach", name, copy)
        hosts.ok(hosts.a, "adopt", name, "--note=済み")
    else:
        assert "返事の本文" in other
        thread = uwi_thread.parse_or_none(uwi_thread.body_of(hosts.text(name)))
        assert thread is not None and [post.body.strip() for post in thread.pending_user_posts()] == ["回答の本文"]


@_TWO_HOSTS
def test_commit_saves_edited_file_over_diverged_history(hosts: _Hosts) -> None:
    hosts.append(hosts.a, _SECOND, "先に送った補足\n")
    hosts.append(hosts.b, _FIRST, "未送信の補足\n")
    hosts.ok(hosts.a, "commit")
    edited = entry_path(hosts.b, _FIRST, state="inbox")
    edited.write_text(edited.read_text(encoding="utf-8") + "\nエディターの補足\n", encoding="utf-8")
    code, output = hosts.run(hosts.b, "commit")
    assert code == 0 and "2件" in output, output
    hosts.ok(hosts.a, "pull")
    assert "エディターの補足" in hosts.text(_FIRST) and "先に送った補足" in hosts.text(_SECOND)
