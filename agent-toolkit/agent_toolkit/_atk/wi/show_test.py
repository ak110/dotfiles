import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk.wi.batch import parse_show_batch
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.atk_support import _mark_fetched
from agent_toolkit._testing.git_fakes import make_current_worktree_fake as _make_current_worktree_fake
from agent_toolkit._testing.git_fakes import make_git_remote_fake as _make_git_remote_fake
from agent_toolkit._testing.git_repository import leaf_git_commands as leaf_git_commands
from agent_toolkit._testing.wi_show_support import _SUMMARY_AWI, _SUMMARY_TITLE, _SUMMARY_UWI, _write_awi_state_file
from agent_toolkit.atk_test import _GitCall, _make_subprocess_fake, _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


class TestShowSingleFile:
    def test_compact_display_is_not_a_transfer_copy(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_file(notes, "old.md", question="question_review: 本文", answer="はい")
        stored = (
            path.read_text(encoding="utf-8").replace(
                "state: inbox",
                "state: processing\nowner:\n  id: private-id\n  kind: conversation\n  host: elsewhere\n"
                "  acquired: '2026-12-01T00:00:00+00:00'\nsubmitter_session: original\nuser_rating: good 2026-12-31T20:00:00+09:00\nrun_skill_run_id: run\n"
                "question_review:\n  reason: 旧記録\nadopted_components: [example]\nadopted_at: yesterday",
            )
            + "\n"
        )
        path.write_text(stored, encoding="utf-8")
        args = ["wi", "show", path.name]
        compact = _run_wi(capsys, tmp_path, 0, args).out
        header, body = compact.split("\n---\n")[1:]
        assert "owner: conversation@elsewhere" in header and "private-id" not in header
        assert "question_type: free-form" in header and "question_review: 本文" in body
        assert all(
            key not in header
            for key in (
                "submitter_session",
                "user_rating",
                "run_skill_run_id",
                "question_review",
                "adopted_components",
                "adopted_at",
                "旧記録",
            )
        )
        assert "type: uwi" in header
        with pytest.raises(WebInputError, match="type"):
            parse_show_batch(compact.replace("#全項目: --full", "#"))
        with pytest.raises(WebInputError, match="frontmatter"):
            parse_show_batch(compact)
        full = _run_wi(capsys, tmp_path, 0, [*args, "--full"]).out
        assert parse_show_batch(full)[0].raw_text == stored
        assert path.read_text(encoding="utf-8") == stored

    def test_single_file_shows_only_that_entry(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/bar", body="本文2")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "fb-001.md"])
        assert "## target_repo: github.com/example/foo" in captured.out
        assert "### fb-001.md" in captured.out
        assert "本文1" in captured.out
        assert "fb-002.md" not in captured.out
        assert "本文2" not in captured.out

    def test_target_repo_mismatch_reports_both_identifiers(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "show", "fb-001.md", "--target-repo=github.com/example/bar"],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "対象リポジトリが一致しない: fb-001.md" in captured.err
        assert "指定値: github.com/example/bar" in captured.err
        assert "保存値: github.com/example/foo" in captured.err
        assert "--target-repoを指定し直す" in captured.err
        assert "年月配置に存在しない" not in captured.err

    def test_filename_lookup_ignores_the_current_repository_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "myrepo"
        local_repo.mkdir()
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/other", body="別リポジトリ本文")
        monkeypatch.setattr(subprocess, "run", _make_current_worktree_fake(local_repo))

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "fb-001.md", "--skip-pull"])
        assert "### fb-001.md" in captured.out
        assert "別リポジトリ本文" in captured.out

    @pytest.mark.usefixtures("leaf_git_commands")
    @pytest.mark.parametrize("command", [["show", "legacy.md"], ["grep", "旧形式"]], ids=["show", "grep"])
    def test_target_repo_filter_matches_legacy_local_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        command: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "myrepo"
        local_repo.mkdir()
        _write_awi_file(notes, "legacy.md", target_repo=str(local_repo), body="旧形式")
        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(local_repo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", *command, "--target-repo=github.com/example/myrepo", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "旧形式" in capsys.readouterr().out


class TestShowMultipleFiles:
    def test_multiple_files_preserve_order_and_pull_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="本文1")
        second = _write_awi_file(notes, "fb-002.md", body="本文2")
        second.write_text(second.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--pull", "fb-002.md", "fb-001.md"])
        assert captured.out.index("### fb-002.md") < captured.out.index("### fb-001.md")
        assert "本文2\n\n## target_repo" in captured.out
        fetches = [call for call in git_calls if call["cmd"][:2] == ["git", "fetch"]]
        assert len(fetches) == 1

    def test_multiple_files_filter_same_target_repo_without_extra_pull(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/foo", body="本文2")
        _write_awi_file(notes, "other.md", target_repo="github.com/example/bar", body="対象外")
        git_calls: list[_GitCall] = []
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake(git_calls))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "show",
                    "fb-001.md",
                    "fb-002.md",
                    "--target-repo=github.com/example/foo",
                    "--skip-pull",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "### fb-001.md" in captured.out
        assert "### fb-002.md" in captured.out
        assert "対象外" not in captured.out
        assert not [call for call in git_calls if call["cmd"][:2] == ["git", "fetch"]]

    @pytest.mark.parametrize("filenames", [["fb-001.md"], ["fb-001.md", "fb-002.md"], ["--all"]])
    def test_show_keeps_entry_separators(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        filenames: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="本文1")
        _write_awi_file(notes, "fb-002.md", body="本文2")

        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "show", *filenames, "--target-repo=github.com/example/foo"], home=tmp_path)
        assert result.value.code == 0
        output = capsys.readouterr().out
        assert output.endswith("本文1\n\n" if len(filenames) == 1 and filenames != ["--all"] else "本文2\n\n\n")
        assert output.count("### fb-") == (1 if filenames == ["fb-001.md"] else 2)

    def test_normalized_duplicates_are_shown_once_without_warning(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="本文1")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "fb-001", "fb-001.md"])
        assert captured.out.count("### fb-001.md") == 1
        assert "showの引数リストに重複" not in captured.err

    def test_any_missing_or_filter_mismatch_suppresses_all_stdout(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-ok.md", target_repo="github.com/example/foo", body="表示しない本文")
        _write_awi_file(notes, "fb-mismatch.md", target_repo="github.com/example/bar", body="不一致本文")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "show",
                    "fb-ok.md",
                    "fb-mismatch.md",
                    "fb-missing.md",
                    "--target-repo=github.com/example/foo",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "fb-mismatch.md" in captured.err
        assert "fb-missing.md" in captured.err


class TestShowAll:
    def test_all_filter_matches_legacy_local_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "myrepo"
        local_repo.mkdir()
        _write_awi_file(notes, "legacy.md", target_repo=str(local_repo), body="旧形式")
        _write_awi_file(notes, "current.md", target_repo="github.com/example/myrepo", body="現行形式")
        _write_awi_file(notes, "missing.md", target_repo=str(tmp_path / "missing"), body="対象外")
        monkeypatch.setattr(subprocess, "run", _make_git_remote_fake(local_repo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                ["wi", "show", "--all", "--target-repo=github.com/example/myrepo", "--skip-pull"],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "legacy.md" in output
        assert "current.md" in output
        assert "missing.md" not in output

    def test_all_keeps_the_current_repository_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        local_repo = tmp_path / "myrepo"
        local_repo.mkdir()
        _write_awi_file(notes, "current.md", target_repo="github.com/example/myrepo", body="現行リポジトリ本文")
        _write_awi_file(notes, "other.md", target_repo="github.com/example/other", body="別リポジトリ本文")
        monkeypatch.setattr(subprocess, "run", _make_current_worktree_fake(local_repo))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "show", "--all", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "current.md" in output
        assert "other.md" not in output

    def test_all_shows_every_entry_grouped(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/bar", body="本文2")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--all"])
        assert "## target_repo: github.com/example/foo" in captured.out
        assert "### fb-001.md [inbox]" in captured.out
        assert "本文1" in captured.out
        assert "## target_repo: github.com/example/bar" in captured.out
        assert "### fb-002.md [inbox]" in captured.out
        assert "本文2" in captured.out


class TestShowSummary:
    @pytest.mark.parametrize(
        ("selection", "expected"),
        [
            (["fb-001.md"], _SUMMARY_AWI),
            (["uwi-001.md", "fb-001.md"], [*_SUMMARY_UWI, *_SUMMARY_AWI]),
            (["--all"], [*_SUMMARY_AWI, *_SUMMARY_UWI]),
        ],
    )
    @pytest.mark.parametrize("agent_environment", [False, True])
    def test_state_only_lookup_uses_direct_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        selection: list[str],
        expected: list[str],
        agent_environment: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _mark_fetched(notes)
        _write_awi_file(notes, "fb-001.md", body=f"# {_SUMMARY_TITLE}\n\n表示を省くAWI本文")
        _write_uwi_file(notes, "uwi-001.md", question="表示する質問の先頭行\n表示を省く質問の続き", answer="表示を省く回答")
        if agent_environment:
            monkeypatch.setenv("CLAUDECODE", "1")
        captured = _run_wi(
            capsys, tmp_path, 0, ["wi", "show", *selection, "--summary-only", "--target-repo=all", "--skip-pull"]
        )
        output = captured.out
        assert not output.startswith("保存先: ")
        lines = output.splitlines()
        assert [
            line for index, line in enumerate(lines) if line.startswith("### ") or lines[index - 1].startswith("### ")
        ] == expected
        assert "## target_repo:" in output
        assert "表示を省く" not in output
        assert "---" not in output
        assert not captured.err


class TestShowOutputSaving:
    @pytest.mark.parametrize(
        ("selection", "saved"),
        [
            (["fb-001.md"], False),
            (["fb-001.md", "fb-002.md"], True),
            (["--all"], True),
        ],
    )
    def test_single_show_is_direct_and_multiple_show_is_saved(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        selection: list[str],
        saved: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="# 表題1\n\n本文1")
        _write_awi_file(notes, "fb-002.md", body="# 表題2\n\n本文2")
        monkeypatch.setenv("CLAUDECODE", "1")
        with pytest.raises(SystemExit) as exit_info:
            atk.main(["wi", "show", *selection, "--target-repo=all", "--skip-pull"], home=tmp_path)
        assert exit_info.value.code == 0
        output = capsys.readouterr().out
        assert output.startswith("保存先: ") is saved
        if saved:
            output = pathlib.Path(output.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8")
        bodies = {"fb-001.md": "本文1", "fb-002.md": "本文2"} if saved else {"fb-001.md": "本文1"}
        assert [line for line in output.splitlines() if line.startswith("### ")] == [f"### {name} [inbox]" for name in bodies]
        assert all(body in output for body in bodies.values())


class TestShowStatusAll:
    def test_all_status_all_includes_every_state(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-inbox.md", target_repo="github.com/example/foo", body="inbox本文")
        _write_awi_state_file(notes, "processing", "fb-processing.md", body="processing本文")
        _write_awi_state_file(notes, "hold", "fb-hold.md", body="hold本文")
        _write_awi_state_file(notes, "adopted", "fb-adopted.md", body="adopted本文")
        _write_awi_state_file(notes, "rejected", "fb-rejected.md", body="rejected本文")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "show", "--all", "--status=all"])
        assert "### fb-inbox.md [inbox]" in captured.out
        assert "### fb-processing.md [processing]" in captured.out
        assert "### fb-hold.md [hold]" in captured.out
        assert "### fb-adopted.md [adopted]" in captured.out
        assert "### fb-rejected.md [rejected]" in captured.out
