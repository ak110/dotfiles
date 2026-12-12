# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""WIのlisting: outputのテスト。"""

import json
import os
import pathlib
import shutil
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_listing_support import _AGENT_ENVIRONMENT_VARIABLES
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _FIXED_TIMESTAMP, _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "real_git" not in request.fixturenames:
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


@pytest.fixture
def real_git() -> None:
    """実Gitを使う試験が要求し、Gitを成功させる既定の代役を外す。 pyfltr: allow-comment"""


class TestListCount:
    """listサブコマンド: --count指定時は種別ヘッダ・エントリ行を抑制し件数のみ出力する。"""

    def test_count_outputs_total_after_filters(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        """--countはAWIとUWIの合計を、フィルター適用後の整数1行で出力する。 pyfltr: allow-comment"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md")
        _write_awi_file(notes, "fb-002.md")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="q2", answer="回答あり\n")

        assert _run_wi(capsys, tmp_path, 0, ["wi", "list", "--count", "--status=all"]).out == "4\n"
        assert _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=uwi", "--answered=yes", "--count"]).out == "1\n"

    def test_count_empty_inbox_outputs_zero(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """inbox空時は0を出力する。"""
        _setup_notes(tmp_path)

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--count"])
        assert captured.out == "0\n"


class TestListJson:
    """listサブコマンド: --jsonは端末幅によらず同じ形式のJSON Linesを返す。"""

    def test_json_preserves_long_fields_and_reports_readiness(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """狭い端末でも本文要約・target_repo・blocked理由を切り詰めず出力する。"""
        notes = _setup_notes(tmp_path)
        long_repo = "github.com/example/" + "repository-" * 12
        body = "本文の長い要約 " + "長文" * 100
        path = _write_awi_file(notes, "json.md", target_repo=long_repo, body=body)
        path.write_text(
            path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [missing.md]\n"),
            encoding="utf-8",
        )

        def get_terminal_size(*args: object, **kwargs: object) -> os.terminal_size:
            del args, kwargs
            return os.terminal_size((40, 24))

        monkeypatch.setattr(shutil, "get_terminal_size", get_terminal_size)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--jsonl"], home=tmp_path)

        assert exc_info.value.code == 0
        record = json.loads(capsys.readouterr().out)
        assert record["filename"] == "json.md"
        assert record["type"] == "awi"
        assert record["target_repo"] == long_repo
        assert record["summary"] == body
        assert record["ready"] is False
        assert record["blocked_reason"] == "missing-dependency"

    def test_json_marks_merge_awi_regardless_of_source(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for name, source, merge_branch in [
            ("merge-other.md", "add-awi-by-user", "feature/done"),
            ("merge-implement.md", "implement", "feature/done-2"),
            ("regular-implement.md", "implement", None),
            ("regular-other.md", "session-review", None),
            ("blank-branch.md", "agent", '""'),
        ]:
            path = _write_awi_file(notes, name, source=source)
            if merge_branch is not None:
                text = path.read_text(encoding="utf-8")
                path.write_text(text.replace("type: awi\n", f"type: awi\nmerge_branch: {merge_branch}\n"), encoding="utf-8")

        out = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--jsonl"]).out
        marks = {record["filename"]: record["has_merge_branch"] for record in map(json.loads, out.splitlines())}
        assert marks == {
            "merge-other.md": True,
            "merge-implement.md": True,
            "regular-implement.md": False,
            "regular-other.md": False,
            "blank-branch.md": False,
        }

    @pytest.mark.parametrize("initial", [False, True])
    @pytest.mark.usefixtures("real_git")
    def test_json_splits_dependency_unmet_by_candidate_set(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        initial: bool,
    ) -> None:
        """依存の未充足を、未終了の依存先が同じ出力へ現れるかで2値へ分けて報告する。"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "leader.md")
        _write_awi_file(notes, "external.md", target_repo="github.com/example/bar")
        inner = _write_awi_file(notes, "inner.md")
        outer = _write_awi_file(notes, "outer.md")
        inner.write_text(
            inner.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [leader.md]\n"),
            encoding="utf-8",
        )
        outer.write_text(
            outer.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [external.md]\n"),
            encoding="utf-8",
        )
        repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
        args = [
            "wi",
            "list",
            "--jsonl",
            "--status=processable",
            f"--target-repo={repo}",
            "--target-branch=auto",
            "--with-staleness",
        ]
        if initial:
            args.extend(["--skip-pull", "--snapshot-output", str(tmp_path / "initial.json")])

        with pytest.raises(SystemExit) as exc_info:
            atk.main(args, home=tmp_path)

        assert exc_info.value.code == 0
        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert all(record["state"] == "inbox" and isinstance(record["staleness"], dict) for record in records)
        incoming = {
            record["filename"]
            for record in records
            if record["ready"] is True or record["blocked_reason"] == "dependency-unmet-internal"
        }
        assert incoming == {"inner.md", "leader.md"}
        reasons = {record["filename"]: record["blocked_reason"] for record in records}
        assert reasons == {
            "inner.md": "dependency-unmet-internal",
            "leader.md": None,
            "outer.md": "dependency-unmet-external",
        }

    def test_text_output_shows_unmet_dependencies_as_blocked(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "leader.md")
        _write_awi_file(notes, "external.md", target_repo="github.com/example/bar")
        for name, dependency in (("inner.md", "[leader.md]"), ("outer.md", "[external.md]"), ("broken.md", "invalid")):
            path = _write_awi_file(notes, name)
            path.write_text(
                path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\ndepends_on: {dependency}\n"),
                encoding="utf-8",
            )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--no-jsonl", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 0
        lines = {line.split(":", 1)[0]: line for line in capsys.readouterr().out.splitlines() if ".md:" in line}
        assert " blocked_reason=blocked " in lines["inner.md"]
        assert " blocked_reason=blocked " in lines["outer.md"]
        assert " blocked_reason=invalid-dependency " in lines["broken.md"]
        assert "dependency-unmet" not in "\n".join(lines.values())

    @pytest.mark.parametrize("environment_name", _AGENT_ENVIRONMENT_VARIABLES)
    def test_agent_environment_defaults_to_json_lines(
        self,
        environment_name: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """各エージェント環境変数で明示指定なしの出力をJSON Linesにする。"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "awi.md", body="全文")
        monkeypatch.setenv(environment_name, "1")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list"], home=tmp_path)

        assert exc_info.value.code == 0
        assert json.loads(capsys.readouterr().out)["filename"] == "awi.md"

    def test_no_json_overrides_agent_default_and_count_keeps_integer(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """エージェント環境でも明示テキストと件数形式を優先する。"""
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "awi.md", body="全文")
        monkeypatch.setenv("CODEX_CI", "1")

        with pytest.raises(SystemExit) as text_exit:
            atk.main(["wi", "list", "--no-jsonl"], home=tmp_path)
        assert text_exit.value.code == 0
        assert capsys.readouterr().out.startswith("# awi\n")

        with pytest.raises(SystemExit) as count_exit:
            atk.main(["wi", "list", "--count"], home=tmp_path)
        assert count_exit.value.code == 0
        assert capsys.readouterr().out == "1\n"


def test_list_summary_only_outputs_filename_and_summary(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """要約出力はAWIとUWIをファイル名順の最小JSONへ変換する。"""
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "z-awi.md", body="AWIの要約")
    _write_uwi_file(notes, "a-uwi.md", question="UWIの質問", answer="")

    captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--summary-only", "--skip-pull"])
    assert [json.loads(line) for line in captured.out.splitlines()] == [
        {"filename": "a-uwi.md", "summary": "UWIの質問"},
        {"filename": "z-awi.md", "summary": "AWIの要約"},
    ]
    assert not captured.err


def test_list_warns_about_undecodable_entry_and_lists_the_rest(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """UTF-8として読めない項目が1件あっても警告して残りを一覧し、終了コードは0のまま。  pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "z-awi.md", body="AWIの要約")
    broken = wi_entry_files.entry_path(notes, "broken.md")
    broken.write_bytes(b"\xff")

    captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--summary-only", "--skip-pull"])
    assert [json.loads(line) for line in captured.out.splitlines()] == [{"filename": "z-awi.md", "summary": "AWIの要約"}]
    assert f"一覧から除外したファイル: UTF-8として読み取れません: {broken}" in captured.err


@pytest.mark.parametrize("options", [["--jsonl", "--count"], ["--summary-only", "--count"], ["--summary-only", "--jsonl"]])
def test_list_output_options_are_mutually_exclusive(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    """出力形式の同時指定を引数解析で拒否する。 pyfltr: allow-comment"""
    captured = _run_wi(capsys, tmp_path, 2, ["wi", "list", *options])

    assert "not allowed with argument" in captured.err


@pytest.mark.parametrize("legacy_option", ["--json", "--no-json"])
def test_list_rejects_legacy_json_option_names(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    legacy_option: str,
) -> None:
    """旧名は出力形式を誤読させるため、新名の省略形としても受理しない。"""
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "list", legacy_option], home=tmp_path)

    assert exc_info.value.code == 2
    assert legacy_option in capsys.readouterr().err


@pytest.mark.parametrize("command", [["list"], ["grep", "共通"]])
def test_summary_only_shows_latest_outcome_for_closed_items(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    notes = _setup_notes(tmp_path)
    for state, note in (("adopted", "採った理由"), ("rejected", "長" * 121), ("inbox", "以前の結果")):
        body = f"# 共通\n\n## 処理結果\n- メモ: 旧\n- 採否: 判断\n- メモ: {note}\n続き\n## 別の節\n- メモ: 別件"
        path = _write_awi_file(notes, f"{state}.md", body=body)
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", f"state: {state}"), encoding="utf-8")
    result = _run_wi(capsys, tmp_path, 0, ["wi", *command, "--summary-only", "--state=all", "--skip-pull"])
    rows = {row["filename"]: row for row in map(json.loads, result.out.splitlines())}
    assert rows["adopted.md"]["outcome"] == "採った理由"
    assert rows["rejected.md"]["outcome"] == "長" * 120
    assert "outcome" not in rows["inbox.md"]
