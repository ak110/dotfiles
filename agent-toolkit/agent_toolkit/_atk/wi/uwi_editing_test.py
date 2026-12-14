# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_uwi_support import _body_file_args, _invoke_uwi_add, _make_uwi_add_fake
from agent_toolkit._testing.wi_uwi_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import (
    _FIXED_TIMESTAMP,
    _GitCall,
    _make_subprocess_fake,
    _setup_notes,
    _write_awi_file,
    _write_uwi_file,
)


class TestUwiMutationTargetRepoVerification:
    """UWIのedit・adopt・rm: `--target-repo`指定時のfrontmatter一致検証を検証する。

    テストの準備で書くfrontmatterの`target_repo`は`github.com/example/foo`（`_write_uwi_file`で指定を省いた場合の値）。
    """

    def test_uwi_edit_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q")
        monkeypatch.setenv("EDITOR", "fake-editor")
        editor_calls: list[list[str]] = []

        def fake_run(cmd: list[str], *_a: object, **_kw: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "fake-editor":
                editor_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "edit", f"{_FIXED_TIMESTAMP}-001.md", "--target-repo", "github.com/other/repo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert not editor_calls

    def test_uwi_adopt_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "adopt", f"{_FIXED_TIMESTAMP}-001.md", "--target-repo", "github.com/other/repo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert "state: inbox\n" in _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")

    def test_uwi_adopt_match_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q", answer="はい")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "adopt", f"{_FIXED_TIMESTAMP}-001.md", "--target-repo", "github.com/example/foo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        assert "state: adopted\n" in _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")

    def test_uwi_rm_mismatch_exits_2(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "rm", f"{_FIXED_TIMESTAMP}-001.md", "--target-repo", "github.com/other/repo"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        assert "state: inbox\n" in _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("skip_pull", [False, True])
def test_uwi_list_filters_answers_and_honors_sync_option(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    skip_pull: bool,
) -> None:
    """回答済みUWIとAWIを除外し、同期省略時も同じ未回答本文を表示する。"""
    notes = _setup_notes(tmp_path)
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり\n")
    _write_awi_file(notes, "awi.md")
    calls: list[_GitCall] = []
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(calls))
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "list", "--type=uwi", "--answered=no", "--no-jsonl", *(["--skip-pull"] if skip_pull else ["--pull"])],
            home=tmp_path,
        )
    assert result.value.code == 0
    assert capsys.readouterr().out == f"# uwi\n{_FIXED_TIMESTAMP}-001.md: github.com/example/foo [inbox/unanswered] q1\n"
    synchronized = any(call["cmd"][:2] == ["git", "fetch"] for call in calls)
    assert synchronized is not skip_pull


class TestUwiEdit:
    @pytest.mark.usefixtures("_clear_agent_environment")
    @pytest.mark.parametrize("interactive", [False, True])
    @pytest.mark.parametrize(
        ("grounds", "accepted"),
        [
            ("", False),
            ("\n\n## 判断材料\n\nユーザーにしか決められない点: ", False),
            (f"\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}", True),
        ],
        ids=["missing", "empty", "present"],
    )
    def test_unanswered_question_grounds_are_checked_on_both_edit_paths(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        interactive: bool,
        grounds: str,
        accepted: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        git_run = _make_uwi_add_fake(myrepo)
        changed_question = f"更新した方針を採用しますか？{grounds}"

        def run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] != "fake-editor":
                return git_run(cmd, *args, **kwargs)
            edited = pathlib.Path(cmd[1])
            text = edited.read_text(encoding="utf-8")
            edited.write_text(
                text[: text.index("## 質問")] + f"## 質問\n\n{changed_question}\n\n" + text[text.rindex("## 回答") :],
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", run)
        # 本文の編集で問いを変えられるのは旧形式のUWIだけのため、旧形式の未回答の質問で確かめる。  # pyfltr: allow-comment
        path = _fixed_path(notes, f"{_FIXED_TIMESTAMP}-001.md")
        path.write_text(
            "---\ntarget_repo: github.com/example/myrepo\ntype: uwi\nstate: inbox\nsource: agent\n"
            "question_type: yes-no\n---\n\n"
            f"## 質問\n\nこの方針を採用しますか？\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}\n\n"
            f"## 回答\n\n{uwi_module.ANSWER_MARKER}\n",
            encoding="utf-8",
        )
        before = path.read_bytes()
        capsys.readouterr()
        if interactive:
            monkeypatch.setenv("EDITOR", "fake-editor")
        edit_args = [] if interactive else _body_file_args(tmp_path, changed_question)
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "edit", path.name, *edit_args], home=tmp_path)
        assert result.value.code == (0 if accepted else 1)
        if accepted:
            assert "更新した方針を採用しますか？" in path.read_text(encoding="utf-8")
        else:
            assert "判断材料に値がある行が必要です" in capsys.readouterr().err
            assert path.read_bytes() == before

    def test_show_body_can_be_reused_without_duplicate_headings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        myrepo = tmp_path / "myrepo"
        myrepo.mkdir()
        monkeypatch.setattr(subprocess, "run", _make_uwi_add_fake(myrepo))
        assert (
            _invoke_uwi_add(
                tmp_path, str(myrepo), body=f"この方針を採用しますか？\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
            ).code
            == 0
        )
        filename = f"{_FIXED_TIMESTAMP}-001.md"
        capsys.readouterr()
        with pytest.raises(SystemExit) as shown:
            atk.main(["wi", "show", filename, "--skip-pull"], home=tmp_path)
        assert shown.value.code == 0
        shown_text = capsys.readouterr().out
        # スレッド形式の本文は表題から始まる。表示した本文をそのまま渡しても投稿は書き換わらない。  # pyfltr: allow-comment
        question_body = shown_text[shown_text.index("\n# ") + 1 :]
        with pytest.raises(SystemExit) as edited:
            atk.main(["wi", "edit", filename, *_body_file_args(tmp_path, question_body)], home=tmp_path)
        assert edited.value.code == 0
        assert "差分なし" in capsys.readouterr().out

    def test_rejects_traversal(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setenv("EDITOR", "vi")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit", "../escape.md"], home=tmp_path)
        assert exc_info.value.code == 2

    def test_no_diff_skips_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q")
        monkeypatch.setenv("EDITOR", "vi")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "edit", f"{_FIXED_TIMESTAMP}-001.md"], home=tmp_path)
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "成功: 差分なし（変更は無い）" in captured.out
        commit_calls = [c for c in git_calls if c["cmd"][:2] == ["git", "commit"]]
        assert commit_calls == []
