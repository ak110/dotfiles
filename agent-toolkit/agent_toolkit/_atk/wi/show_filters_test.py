import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk.wi.batch import parse_show_batch
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit.atk_test import _FIXED_TIMESTAMP, _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


class TestShowRequiresFilenameOrAll:
    def test_neither_specified_exits(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)

        captured = _run_wi(capsys, tmp_path, 2, ["wi", "show"])
        assert "使い方: atk wi show" in captured.err
        assert "FILENAME" in captured.err
        assert "--all" in captured.err
        error_line = captured.err.rstrip("\n").splitlines()[-1]
        assert "表示するファイル名または--allを指定してください" in error_line


class TestShowTypeFilter:
    @pytest.mark.parametrize("type_args", [["--type=uwi"], []])
    def test_uwi_entry_found_with_type_uwi_or_default(
        self,
        type_args: list[str],
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", f"{_FIXED_TIMESTAMP}-001.md", *type_args])
        assert f"### {_FIXED_TIMESTAMP}-001.md [inbox/unanswered]" in captured.out

    def test_type_awi_excludes_uwi_entry(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1")

        captured = _run_wi(capsys, tmp_path, 2, ["wi", "show", f"{_FIXED_TIMESTAMP}-001.md", "--type=awi"])
        assert "年月配置に存在しない" in captured.err


class TestShowSourceFilter:
    def test_all_filter_matches_exact_source(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1", source="session-review")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/foo", body="本文2", source=None)

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--all", "--source=session-review"])
        assert "本文1" in captured.out
        assert "本文2" not in captured.out

    def test_filename_filter_negation_excludes_matching_source(
        self,
        tmp_path: pathlib.Path,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", source="session-review")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "show", "fb-001.md", "--source=!session-review"], home=tmp_path)

        assert exc_info.value.code == 2

    def test_all_filter_matches_exact_source_for_uwi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, "uwi-001.md", question="質問1", source="session-review")
        _write_uwi_file(notes, "uwi-002.md", question="質問2", source=None)

        captured = _run_wi(
            capsys, tmp_path, 0, ["wi", "show", "--all", "--type=uwi", "--status=all", "--source=session-review"]
        )
        assert "質問1" in captured.out
        assert "質問2" not in captured.out


class TestShowStatusFilter:
    def test_all_answered_excludes_unanswered_uwi_and_awi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--all", "--answered=yes"])
        assert "### fb-001.md" not in captured.out
        assert f"### {_FIXED_TIMESTAMP}-002.md [inbox/answered]" in captured.out
        assert f"{_FIXED_TIMESTAMP}-001.md" not in captured.out

    def test_filename_bypasses_answered_filter(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "show", f"{_FIXED_TIMESTAMP}-001.md", "--answered=yes"],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert f"### {_FIXED_TIMESTAMP}-001.md [inbox/unanswered]" in captured.out


class TestShowUnansweredNextAction:
    _NAME = f"{_FIXED_TIMESTAMP}-001.md"

    @pytest.mark.parametrize(
        ("options", "next_action"),
        [
            ([], f"次の操作: ユーザーから回答済みと告げられた場合は、尋ね直さず`atk wi show {_NAME} --pull`で取り直す"),
            (
                ["--skip-pull"],
                f"次の操作: ユーザーから回答済みと告げられた場合は、尋ね直さず`atk wi show {_NAME} --pull`で取り直す",
            ),
            (
                ["--pull"],
                f"次の操作: ユーザーから回答済みと告げられた場合は、尋ね直さず、"
                f"次の`atk wi wait`が返った時に`atk wi show {_NAME} --pull`で取り直す",
            ),
        ],
    )
    def test_named_unanswered_uwi_warns_on_stderr_without_changing_body(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: list[str], next_action: str
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, self._NAME, question="q1", answer="")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", self._NAME, *options])

        assert f"警告: {self._NAME}は回答待ち" in captured.err
        assert "送信が終わっていない" not in captured.err
        assert next_action in captured.err.splitlines()
        assert "警告:" not in captured.out
        assert "次の操作:" not in captured.out
        entries = parse_show_batch(captured.out)
        assert [entry.original_name for entry in entries] == [self._NAME]
        assert "警告:" not in entries[0].raw_text

    @pytest.mark.parametrize(
        ("state", "warns"),
        [
            ("inbox", True),
            ("processing", True),
            ("hold", True),
            ("adopted", False),
            ("rejected", False),
        ],
    )
    def test_unanswered_uwi_warning_only_for_active_states(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], state: str, warns: bool
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_file(notes, self._NAME, question="q1", answer="")
        if state != "inbox":
            target = notes / state / self._NAME
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(path.read_text(encoding="utf-8").replace("state: inbox\n", f"state: {state}\n"), encoding="utf-8")
            path.unlink()

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", self._NAME])

        assert (f"警告: {self._NAME}は回答待ち" in captured.err) is warns
        assert f"### {self._NAME} [{state}/unanswered]" in captured.out

    @pytest.mark.parametrize("kind", ["answered", "awi", "all"])
    def test_answered_awi_and_all_listing_do_not_warn(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, self._NAME, question="q1", answer="回答あり" if kind == "answered" else "")
        _write_awi_file(notes, "fb-001.md", body="本文1")
        argv = {"answered": [self._NAME], "awi": ["fb-001.md"], "all": ["--all"]}[kind]

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", *argv])

        assert "は回答待ち" not in captured.err

    @pytest.mark.parametrize(
        ("frontmatter", "options", "warns"),
        [
            pytest.param("run_skill_report: 'true'\nsubmitter_session: sess-own\n", [], False, id="own-run-skill-report"),
            pytest.param("", ["--summary-only"], False, id="summary-only"),
            pytest.param("run_skill_report: 'true'\nsubmitter_session: sess-other\n", [], True, id="other-session-report"),
            pytest.param("submitter_session: sess-own\n", [], True, id="own-confirmation-not-run-skill"),
        ],
    )
    def test_warning_depends_on_whether_an_answer_is_expected(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        frontmatter: str,
        options: list[str],
        warns: bool,
    ) -> None:
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-own")
        notes = _setup_notes(tmp_path)
        path = _write_uwi_file(notes, self._NAME, question="q1", answer="")
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace("question_type: free-form\n", f"question_type: post-approval\n{frontmatter}"), encoding="utf-8"
        )

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", self._NAME, *options])

        assert ("は回答待ち" in captured.err) is warns
