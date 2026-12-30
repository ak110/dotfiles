import collections
import json
import pathlib
import re

import pytest

from agent_toolkit import atk  # noqa: E402
from agent_toolkit._atk import output_file
from agent_toolkit.atk_test import (
    _FIXED_TIMESTAMP,
    _setup_notes,
    _write_awi_file,
    _write_uwi_file,
)  # noqa: E402


@pytest.fixture(autouse=True)
def _outside_worktree(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.chdir(tmp_path)


def _run_wi(
    argv: list[str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int | str | None, str, str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", argv[0], "--skip-pull", *argv[1:]], home=tmp_path)
    captured = capsys.readouterr()
    return exc_info.value.code, captured.out, captured.err


class TestGrepBasic:
    @pytest.mark.parametrize("output", [[], ["-c"], ["-l"], ["--summary-only"]])
    def test_since_filters_submission_date_in_every_output(
        self, output: list[str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for name in ("20261101-235959-001.md", "20261102-000000-001.md", "20261106-120000-001.md", "legacy.md"):
            _write_awi_file(notes, name, body="needle")
        code, text, _ = _run_wi(["grep", "needle", "--since", "2026-11-02", *output], tmp_path, capsys)
        assert code == 0
        assert "20261102-000000-001.md" in text
        assert "20261106-120000-001.md" in text
        assert "20261101-235959-001.md" not in text
        assert "legacy.md" not in text

    def test_since_rejects_invalid_date(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        code, _, err = _run_wi(["grep", "needle", "--since", "2026-02-30"], tmp_path, capsys)
        assert code == 2
        assert "--since" in err

    def test_explicit_regex_matches_default_and_excludes_fixed_search(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "regex.md", body="alpha")
        _write_awi_file(notes, "literal.md", body="alpha|beta")

        explicit_code, explicit_output, _ = _run_wi(["grep", "-E", "alpha|beta"], tmp_path, capsys)
        code, output, _ = _run_wi(["grep", "alpha|beta"], tmp_path, capsys)
        assert explicit_code == code == 0
        assert output == explicit_output
        assert "regex.md:" in output
        assert "literal.md:" in output

        code, output, _ = _run_wi(["grep", "-F", "alpha|beta"], tmp_path, capsys)
        assert code == 0
        assert "literal.md:" in output
        assert "regex.md:" not in output

        assert _run_wi(["grep", "-E", "-F", "alpha|beta"], tmp_path, capsys)[0] == 2

    @pytest.mark.parametrize("output", [[], ["-c"], ["-l"], ["--summary-only"]])
    @pytest.mark.parametrize("terms", [["none"], ["a.b"], ["common"], ["none", "zero"], ["a.b", "common"], ["common", "co"]])
    def test_fixed_search_matches_the_escaped_regex_search(
        self, terms: list[str], output: list[str], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="common a.b\ncommon\naxb")
        _write_awi_file(notes, "fb-002.md", body="common\ncommon")
        _write_awi_file(notes, "fb-003.md", body="axb")

        def search(kind: str, patterns: list[str]) -> tuple[int | str | None, str]:
            code, text, _ = _run_wi(["grep", kind, *(f"--regexp={item}" for item in patterns), *output], tmp_path, capsys)
            return code, text

        code, text = search("-F", terms)
        expected_code, expected = search("-E", [re.escape(term) for term in terms])
        assert (code, text) == (expected_code, expected.replace(r"a\\.b", "a.b"))
        assert ("fb-001.md" in text) == (terms[0] in {"a.b", "common"})

    def test_grep_matches_body_and_frontmatter_lines_and_succeeds_without_match(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="line1\nline2\nline3")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/searchword", body="body")

        assert _run_wi(["grep", "line2"], tmp_path, capsys)[:2] == (0, "fb-001.md:8:line2\n")
        code, out, _ = _run_wi(["grep", "searchword"], tmp_path, capsys)
        assert code == 0
        assert "fb-002.md" in out
        assert _run_wi(["grep", "nonexistent"], tmp_path, capsys)[:2] == (0, "")

    @pytest.mark.parametrize("extra", [0, 1])
    def test_default_line_budget_counts_utf8_prefix_and_newline(
        self, extra: int, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        row = "a.md:7:内容"
        monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", len((row + "\n").encode("utf-8")))
        _write_awi_file(notes, "a.md", body="内容" + "x" * extra)
        code, out, _ = _run_wi(["grep", "内容"], tmp_path, capsys)
        assert code == 0
        if extra:
            assert "1件のWIで1行" in out
            assert "内容" not in out
        else:
            assert out == row + "\n"

    def test_broad_default_returns_totals_and_retrieval_for_same_corpus(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        huge = "日" * 50000 + "needle"
        _write_awi_file(notes, "a.md", body="needle\n" + huge)
        _write_awi_file(notes, "b.md", body="needle")
        code, out, _ = _run_wi(["grep", "needle"], tmp_path, capsys)
        assert code == 0
        assert "2件のWIで3行" in out
        assert "--summary-only" in out and "--state=active" in out
        assert "具体的な検索語" in out and "--state=inbox" in out
        assert len(out.encode("utf-8")) < 1024 and "needle" not in out
        assert _run_wi(["grep", "needle", "--state=active"], tmp_path, capsys)[:2] == (
            0,
            f"a.md:7:needle\na.md:8:{huge}\nb.md:7:needle\n",
        )

    def test_all_states_returns_every_line(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "a.md", body="needle" + "x" * output_file.AUTO_SAVE_THRESHOLD_BYTES)
        everything = _run_wi(["grep", "needle", "--state=all"], tmp_path, capsys)
        assert everything[0] == 0 and everything[1].startswith("a.md:7:needle")
        assert _run_wi(["grep", "needle", "--all"], tmp_path, capsys) == everything

    @pytest.mark.parametrize("bound", ["--closed-since=2026-12-01T00:00:00+09:00", "--closed-until=2026-12-31T00:00:00+09:00"])
    def test_guidance_for_a_closed_period_retrieves_the_same_entries(
        self, bound: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        line = "needle" + "x" * output_file.AUTO_SAVE_THRESHOLD_BYTES
        for name, state in (("a.md", "adopted"), ("b.md", "rejected"), ("c.md", "inbox")):
            path = _write_awi_file(
                notes, name, body=f"{line}\n\n## 処理結果\n\n- 採否: {state}\n- 処理日時: 2026-12-14T00:00:00+09:00"
            )
            path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", f"state: {state}"), encoding="utf-8")
        code, out, _ = _run_wi(["grep", "needle", bound], tmp_path, capsys)
        assert code == 0 and "2件のWIで2行" in out and "active" not in out and "inbox" not in out
        guided = re.search(r"全件取得するには (--state=\S+)", out)
        assert guided is not None
        assert _run_wi(["grep", "needle", bound, guided[1]], tmp_path, capsys)[:2] == (0, f"a.md:7:{line}\nb.md:7:{line}\n")

    def test_ignore_case_option_decides_case_sensitivity(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="Uppercase")

        code, out, _ = _run_wi(["grep", "uppercase", "-i"], tmp_path, capsys)
        assert code == 0
        assert "fb-001.md" in out
        assert _run_wi(["grep", "uppercase"], tmp_path, capsys)[:2] == (0, "")


class TestGrepFilters:
    def test_adopted_session_review_search_limits_entries_before_matching(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for filename, source, repo in (
            ("matched.md", "session-review", "github.com/example/foo"),
            ("other-source.md", "manual", "github.com/example/foo"),
            ("other-repo.md", "session-review", "github.com/example/other"),
        ):
            path = _write_awi_file(notes, filename, target_repo=repo, body="shared phrase", source=source)
            path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        _write_awi_file(notes, "active.md", body="shared phrase", source="session-review")

        code, out, _ = _run_wi(
            ["grep", "shared phrase", "--state=adopted", "--source=session-review", "--target-repo=github.com/example/foo"],
            tmp_path,
            capsys,
        )

        assert code == 0
        assert out.strip() == "matched.md:8:shared phrase"

    @pytest.mark.parametrize(("entry_type", "expected"), [("awi", "fb-001.md"), ("uwi", f"{_FIXED_TIMESTAMP}-001.md")])
    def test_type_filter_limits_to_one_type(
        self, entry_type: str, expected: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="searchword")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="searchword")

        code, out, _ = _run_wi(["grep", "searchword", f"--type={entry_type}"], tmp_path, capsys)

        assert code == 0
        assert {name for name in ("fb-001.md", f"{_FIXED_TIMESTAMP}-001.md") if name in out} == {expected}

    def test_active_includes_hold_entries_of_both_types(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        hold_dir = notes / "2026" / "10"
        hold_dir.mkdir(parents=True, exist_ok=True)
        for entry_type in ("awi", "uwi"):
            (hold_dir / f"hold-{entry_type}.md").write_text(
                f"---\nstate: hold\ntype: {entry_type}\ntarget_repo: github.com/example/foo\n---\n\nsearchword\n",
                encoding="utf-8",
            )

        code, out, _ = _run_wi(["grep", "searchword"], tmp_path, capsys)

        assert code == 0
        assert "hold-awi.md" in out
        assert "hold-uwi.md" in out

    def test_answered_filter_limits_to_unanswered(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="searchword", answer="")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="other", answer="回答あり\n")

        code, out, _ = _run_wi(["grep", "searchword", "--type=uwi", "--answered=no"], tmp_path, capsys)

        assert code == 0
        assert f"{_FIXED_TIMESTAMP}-001.md" in out
        assert f"{_FIXED_TIMESTAMP}-002.md" not in out


class TestGrepInvalidRegex:
    def test_invalid_regex_exits_2(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="text")

        code, _, err = _run_wi(["grep", "[invalid(regex"], tmp_path, capsys)

        assert code == 2
        assert "正規表現が不正です" in err
        assert "エスケープして再実行する" in err.split("\n次の操作: ", 1)[1]

    def test_long_invalid_regex_keeps_cause_and_argparse_body_after_saving(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
            monkeypatch.delenv(name, raising=False)
        invalid = "(?P<" + "x-" * (26 * 1024) + ">a)"
        code, stdout, ordinary = _run_wi(["grep", invalid], tmp_path, capsys)
        assert (code, stdout) == (2, "")
        assert "使い方: atk wi grep" in ordinary

        monkeypatch.setenv("AI_AGENT", "1")
        code, stdout, rendered = _run_wi(["grep", invalid], tmp_path, capsys)
        assert (code, stdout) == (2, "")
        saved, *preview = rendered.splitlines()
        assert saved.startswith("標準エラー保存先: ")
        assert pathlib.Path(saved.removeprefix("標準エラー保存先: ")).read_bytes() == ordinary.encode("utf-8")
        assert preview[-2:] == ["失敗: 検索の正規表現が不正です", ordinary.splitlines()[-1]]


def _write_output_form_queue(tmp_path: pathlib.Path) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "multi.md", body="# 複数行の項目\n\nneedle first\nunrelated\nNeedle second\nneedle third")
    processing = _write_awi_file(notes, "single.md", body="# 1行の項目\n\nneedle only", source="session-review")
    processing.write_text(processing.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    _write_awi_file(notes, "none.md", body="# 一致しない項目\n\nbar")
    _write_awi_file(notes, "other-repo.md", target_repo="github.com/example/other", body="# 別リポジトリ\n\nneedle")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="needle unanswered")
    _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-002.md", question="needle answered", answer="回答あり\n")
    adopted = _write_awi_file(notes, "adopted.md", body="# 終了済み\n\nneedle")
    adopted.write_text(adopted.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")


class TestGrepOutputForms:
    @pytest.mark.parametrize(
        "condition",
        [
            ["needle", "--target-repo=all"],
            ["needle", "--target-repo=all", "--state=all"],
            ["needle", "--target-repo=all", "--type=awi"],
            ["needle", "--target-repo=all", "--type=uwi", "--answered=no"],
            ["needle", "--target-repo=all", "--source=session-review"],
            ["needle", "--target-repo=github.com/example/foo"],
            ["needle", "--target-repo=all", "--ignore-case"],
        ],
    )
    def test_grep_output_forms_match_default_selection(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        condition: list[str],
    ) -> None:
        _write_output_form_queue(tmp_path)

        code, default_out, _ = _run_wi(["grep", *condition], tmp_path, capsys)
        assert code == 0
        default_lines = default_out.splitlines()
        assert all(re.fullmatch(r"[^:]+\.md:\d+:.*", line) for line in default_lines)
        expected_counts = collections.Counter(line.split(":", 1)[0] for line in default_lines)
        expected_order = list(expected_counts)

        for option in ("-c", "--count"):
            code, out, _ = _run_wi(["grep", option, *condition], tmp_path, capsys)
            assert code == 0
            assert out.splitlines() == [f"{name}:{count}" for name, count in expected_counts.items()]

        for option in ("-l", "--files-with-matches"):
            code, out, _ = _run_wi(["grep", option, *condition], tmp_path, capsys)
            assert code == 0
            assert out.splitlines() == expected_order

        code, out, _ = _run_wi(["grep", "--summary-only", *condition], tmp_path, capsys)
        assert code == 0
        records = [json.loads(line) for line in out.splitlines()]
        assert [record["filename"] for record in records] == expected_order
        assert {record["filename"]: record["match_count"] for record in records} == dict(expected_counts)

        assert "needle first" not in out

    def test_grep_summary_and_state_match_list(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _write_output_form_queue(tmp_path)

        code, list_out, _ = _run_wi(["list", "--jsonl", "--state=all", "--target-repo=all"], tmp_path, capsys)
        assert code in (0, None)
        listed = {record["filename"]: record for record in map(json.loads, list_out.splitlines())}
        code, out, _ = _run_wi(["grep", "--summary-only", "needle", "--state=all", "--target-repo=all"], tmp_path, capsys)
        assert code == 0
        records = [json.loads(line) for line in out.splitlines()]
        assert len(records) == 6
        assert {"inbox", "processing", "adopted"} <= {record["state"] for record in records}
        for record in records:
            fields = {"filename", "summary", "match_count", "state"}
            if record["filename"] == "adopted.md":
                fields.add("outcome")
                assert record["outcome"] == ""
            assert set(record) == fields
            entry = listed[record["filename"]]
            assert record["summary"] == entry["summary"]
            assert record["state"] == entry["state"]

    def test_grep_repeated_state_searches_every_state(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _write_output_form_queue(tmp_path)

        results = []
        for states in (["--state=inbox", "--state=processing"], ["--state=inbox,processing"]):
            code, out, _ = _run_wi(
                ["grep", "--summary-only", "needle", "--target-repo=all", "--type=awi", *states], tmp_path, capsys
            )
            assert code == 0
            results.append({record["filename"]: record["state"] for record in map(json.loads, out.splitlines())})
        assert results[0] == results[1]
        assert set(results[0].values()) == {"inbox", "processing"}

        listed = []
        for filters in (["--type=awi", "--type=uwi"], [], ["--answered=yes", "--answered=no"], ["--type=uwi"]):
            code, out, _ = _run_wi(["grep", "-l", "needle", "--target-repo=all", *filters], tmp_path, capsys)
            assert code == 0
            listed.append(out.splitlines())
        assert listed[0] == listed[1]
        assert listed[2] == listed[3] and len(listed[3]) == 2

    @pytest.mark.parametrize("option", ["-c", "--count", "-l", "--files-with-matches", "--summary-only"])
    def test_grep_output_form_no_match_succeeds(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        option: str,
    ) -> None:
        _write_output_form_queue(tmp_path)

        code, out, err = _run_wi(["grep", option, "nonexistent", "--target-repo=all"], tmp_path, capsys)

        assert code == 0
        assert out == ""
        assert any(line.startswith("該当0件: ") for line in err.splitlines())
        assert not any(line.startswith("失敗: ") for line in err.splitlines())

    @pytest.mark.parametrize(
        "options",
        [["-c", "-l"], ["--count", "--summary-only"], ["--files-with-matches", "--summary-only"]],
    )
    def test_grep_output_forms_are_mutually_exclusive(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        options: list[str],
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "grep", *options, "needle", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 2
        assert "not allowed with argument" in capsys.readouterr().err


class TestGrepFixedStrings:
    @staticmethod
    def _write_queue(tmp_path: pathlib.Path) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "bracket.md", body="text[1] 文字\ntext1 文字")
        _write_awi_file(notes, "pipe.md", body="a|b\na only\nb only\nA|B")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="a|b in uwi")

    @pytest.mark.parametrize("option", ["-F", "--fixed-strings"])
    def test_grep_fixed_strings_matches_escaped_regex(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        option: str,
    ) -> None:
        self._write_queue(tmp_path)

        code, fixed_out, _ = _run_wi(["grep", option, "text[1] 文字"], tmp_path, capsys)
        assert code == 0
        escaped_code, escaped_out, _ = _run_wi(["grep", r"text\[1\] 文字"], tmp_path, capsys)
        assert escaped_code == 0
        assert fixed_out == escaped_out
        assert fixed_out.splitlines() == ["bracket.md:7:text[1] 文字"]

    def test_grep_fixed_strings_matches_literal(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._write_queue(tmp_path)

        code, out, _ = _run_wi(["grep", "-F", "a|b", "--type=awi"], tmp_path, capsys)
        assert code == 0
        assert out.splitlines() == ["pipe.md:7:a|b"]

        code, out, _ = _run_wi(["grep", "a|b", "--type=awi"], tmp_path, capsys)
        assert code == 0
        assert "pipe.md:8:a only" in out.splitlines()
        assert "pipe.md:9:b only" in out.splitlines()

    def test_grep_fixed_strings_with_ignore_case_and_filters(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._write_queue(tmp_path)

        code, out, _ = _run_wi(["grep", "-F", "-i", "a|b", "--type=awi"], tmp_path, capsys)
        assert code == 0
        assert out.splitlines() == ["pipe.md:7:a|b", "pipe.md:10:A|B"]

        code, out, _ = _run_wi(["grep", "-F", "-l", "a|b", "--type=uwi"], tmp_path, capsys)
        assert code == 0
        assert out.splitlines() == [f"{_FIXED_TIMESTAMP}-001.md"]

    def test_grep_fixed_strings_no_match_succeeds(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._write_queue(tmp_path)

        code, out, err = _run_wi(["grep", "-F", "[invalid(regex"], tmp_path, capsys)

        assert code == 0
        assert out == ""
        assert any(line.startswith("該当0件: ") for line in err.splitlines())


class TestGrepMultiplePatterns:
    def test_option_names_are_patterns(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "options.md", body="案内\n--help\n-n")
        args = ["grep", "--summary-only", "--state=all", "-F"]
        expected = _run_wi([*args, "-e=案内", "-e=--help", "--regexp=-n"], tmp_path, capsys)
        assert expected[0] == 0 and json.loads(expected[1])["match_count"] == 3
        assert _run_wi([*args, "-n", "-e", "案内", "-e", "--help", "--regexp", "-n"], tmp_path, capsys) == expected
        assert (
            _run_wi(["grep", "--summary-only", "--state=all", "-e案内", "-Fe", "--help", "-ne", "-n"], tmp_path, capsys)
            == expected
        )
        assert _run_wi(["grep", "-n", "案内"], tmp_path, capsys)[:2] == (0, "options.md:7:案内\n")

    @pytest.mark.parametrize("fixed", [False, True])
    @pytest.mark.parametrize("ignore_case", [False, True])
    def test_patterns_select_union_without_duplicate_lines(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        fixed: bool,
        ignore_case: bool,
    ) -> None:
        notes = _setup_notes(tmp_path)
        body = "alpha[1]\nbeta[2]\nalpha[1] beta[2]\nALPHA[1]\nBETA[2]\n対象外"
        _write_awi_file(notes, "union.md", body=body)
        _write_awi_file(notes, "none.md", body="対象外")
        _write_awi_file(notes, "other.md", body=body, target_repo="github.com/example/other")
        patterns = ["alpha[1]", "beta[2]"] if fixed else [r"alpha\[1\]", r"beta\[2\]"]
        condition = ["-e", patterns[0], "--regexp", patterns[1], "--target-repo=github.com/example/foo"]
        if fixed:
            condition.append("-F")
        if ignore_case:
            condition.append("-i")
        count = 5 if ignore_case else 3
        code, output, error = _run_wi(["grep", *condition], tmp_path, capsys)
        assert code == 0 and not error
        assert output.splitlines() == [f"union.md:{number}:{line}" for number, line in enumerate(body.splitlines()[:count], 7)]
        code, output, _ = _run_wi(["grep", *condition, "--count"], tmp_path, capsys)
        assert code == 0 and output == f"union.md:{count}\n"
        code, output, _ = _run_wi(["grep", *condition, "--files-with-matches"], tmp_path, capsys)
        assert code == 0 and output == "union.md\n"
        code, output, _ = _run_wi(["grep", *condition, "--summary-only"], tmp_path, capsys)
        assert code == 0
        assert [(record["filename"], record["match_count"]) for record in map(json.loads, output.splitlines())] == [
            ("union.md", count)
        ]

    @pytest.mark.parametrize("patterns", [["(?i)alpha", r"(beta)\1"], [r"(alpha)\1", r"(beta)\1"]])
    def test_regex_patterns_compile_independently(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        patterns: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "independent.md", body="ALPHA\nalphaalpha\nbetabeta")
        code, output, _ = _run_wi(["grep", "-e", patterns[0], "-e", patterns[1]], tmp_path, capsys)
        assert code == 0
        expected = ["independent.md:7:ALPHA", "independent.md:8:alphaalpha", "independent.md:9:betabeta"]
        assert output.splitlines() == (expected if patterns[0] == "(?i)alpha" else expected[1:])

    @pytest.mark.parametrize("arguments", [[], ["-e"], ["-e", "alpha", "beta"], ["alpha", "-e", "beta"]])
    def test_invalid_pattern_arguments_exit_2(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
    ) -> None:
        code, output, error = _run_wi(["grep", *arguments], tmp_path, capsys)
        assert code == 2 and not output
        if len(arguments) > 1:
            assert "すべての検索語を-e PATTERNで反復指定する" in error

    @pytest.mark.parametrize("option", [[], ["--count"], ["--files-with-matches"], ["--summary-only"]])
    @pytest.mark.parametrize("patterns", [["alpha", "["], ["[", "alpha"], ["absent", "missing"]])
    def test_invalid_regex_and_no_match_are_distinct_in_all_forms(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        option: list[str],
        patterns: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "match.md", body="alpha")
        code, output, error = _run_wi(["grep", "-e", patterns[0], "-e", patterns[1], *option], tmp_path, capsys)
        assert code == (2 if "[" in patterns else 0)
        assert not output
        assert ("正規表現が不正です" if code == 2 else "該当0件: ") in error

    @pytest.mark.parametrize("arguments", [[""], ["-e", "absent", "-e", ""]])
    def test_empty_pattern_matches_every_line(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        arguments: list[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "empty.md", body="alpha\n\nbeta")
        code, output, _ = _run_wi(["grep", *arguments, "--count"], tmp_path, capsys)
        assert code == 0
        assert output == f"empty.md:{len(path.read_text(encoding='utf-8').splitlines())}\n"


@pytest.mark.parametrize("command", ["list", "show", "grep"])
def test_public_read_commands_tolerate_legacy_important_and_priority_metadata(
    command: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    marked = _write_awi_file(notes, "legacy.md", body="needle legacy")
    marked.write_text(
        marked.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nimportant: true\npriority: urgent\n"),
        encoding="utf-8",
    )
    _write_awi_file(notes, "ordinary.md", body="needle ordinary")
    argv = [command, "--target-repo=all"]
    if command == "show":
        argv.append("--all")
    elif command == "grep":
        argv.append("needle")

    code, output, error = _run_wi(argv, tmp_path, capsys)

    assert code == 0
    assert not error
    assert {name for name in ("legacy.md", "ordinary.md") if name in output} == {"legacy.md", "ordinary.md"}


def test_saved_summary_preserves_all_rows_and_displays_active_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    for i in range(25):
        path = _write_awi_file(notes, f"20261219-100000-{i:03d}.md", body=f"# needle {i}")
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
    _write_awi_file(notes, "20261219-100001-001.md", body="# needle active")
    args = ["grep", "--summary-only", "needle", "--state=all"]
    code, original, _ = _run_wi(args, tmp_path, capsys)
    assert code == 0
    monkeypatch.setattr(atk, "is_agent_environment", lambda: True)
    monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 1024)
    code, out, _ = _run_wi(args, tmp_path, capsys)
    assert code == 0 and "未終了: 1件" in out
    assert "20261219-100001-001.md [inbox] # needle active" in out and "adopted" not in out
    assert pathlib.Path(out.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8") == original
    assert "未終了: 0件" in _run_wi([*args[:-1], "--state=adopted"], tmp_path, capsys)[1]


class TestGrepSummaryPerPattern:
    @staticmethod
    def _write_queue(tmp_path: pathlib.Path, common: int) -> None:
        notes = _setup_notes(tmp_path)
        for i in range(common):
            path = _write_awi_file(notes, f"20261219-100000-{i:03d}.md", body=f"# 項目{i}\n\ncommon")
            if i % 2:
                path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        rare = _write_awi_file(notes, "20261219-100001-001.md", body="# 珍しい項目\n\nrare\ncommon rare")
        rare.write_text(rare.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")

    def test_each_pattern_yields_same_entries_as_separate_searches(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._write_queue(tmp_path, 4)
        words = ["common", "rare", "項目1", "absent"]
        options = ["--summary-only", "-F", "--state=all"]
        separate = {}
        for word in words:
            _, output, _ = _run_wi(["grep", *options, word], tmp_path, capsys)
            records = [json.loads(line) for line in output.splitlines()]
            assert all("patterns" not in record for record in records)
            separate[word] = {record["filename"] for record in records}

        code, output, error = _run_wi(["grep", *options, *(f"--regexp={word}" for word in words)], tmp_path, capsys)

        assert code == 0
        records = [json.loads(line) for line in output.splitlines()]
        assert {word: {record["filename"] for record in records if word in record["patterns"]} for word in words} == separate
        assert separate["absent"] == set()
        counts = json.loads(error.split("語ごとの該当WI数: ", 1)[1].splitlines()[0])
        assert counts == {word: len(names) for word, names in separate.items()}
        assert records[-1]["patterns"] == ["common"]

    def test_repeated_same_pattern_keeps_single_pattern_output(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._write_queue(tmp_path, 2)
        single = _run_wi(["grep", "--summary-only", "common"], tmp_path, capsys)
        assert _run_wi(["grep", "--summary-only", "-e", "common", "-e", "common"], tmp_path, capsys) == single

    def test_saved_output_shows_rare_closed_entry_and_active_entries(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._write_queue(tmp_path, 60)
        monkeypatch.setattr(atk, "is_agent_environment", lambda: True)
        monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 2048)

        code, output, _ = _run_wi(["grep", "--summary-only", "--state=all", "-e", "common", "-e", "rare"], tmp_path, capsys)

        assert code == 0
        assert len(output.encode()) <= 2048
        shown = [line for line in output.splitlines() if ".md [" in line]
        assert shown[0] == '20261219-100001-001.md [adopted] # 珍しい項目 ["common","rare"]'
        saved = pathlib.Path(output.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8").splitlines()
        assert len(saved) == 61
        assert f"該当の少ない語から: 61件（ほか{61 - len(shown)}件は保存先" in output
        active_shown = sum("[inbox]" in line for line in shown)
        assert f"うち未終了{30 - active_shown}件" in output
        assert active_shown == len(shown) - 1 > 0
        assert f'語ごとの省略数: {{"common":{61 - len(shown)}}}' in output

    def test_saved_output_uses_room_left_by_few_active_entries(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for i in range(120):
            word = "middle" if i < 30 else "common"
            path = _write_awi_file(notes, f"20261219-100000-{i:03d}.md", body=f"# 項目{i}\n\n{word}")
            path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        monkeypatch.setattr(atk, "is_agent_environment", lambda: True)
        monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 3072)

        _, output, _ = _run_wi(["grep", "--summary-only", "--state=all", "-e", "common", "-e", "middle"], tmp_path, capsys)

        assert output.count('["middle"]') == 30
        assert '語ごとの省略数: {"common":90}' in output

    @pytest.mark.parametrize("host", ["CLAUDECODE", "CODEX_CI", "ANTIGRAVITY_CONVERSATION_ID"])
    def test_all_agents_save_and_limit_closed_groups(
        self, host: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for i in range(90):
            word = "middle" if i < 40 else "common"
            path = _write_awi_file(notes, f"20261219-100000-{i:03d}.md", body=f"# {word} {i} " + "題" * 25)
            state = "adopted" if i < 40 else "rejected"
            path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", f"state: {state}"), encoding="utf-8")
        _write_awi_file(notes, "20261219-100001-001.md", body="# common active")
        args = ["grep", "--summary-only", "--state=all", "-e", "common", "-e", "middle"]
        code, original, _ = _run_wi(args, tmp_path, capsys)
        assert code == 0 and 10240 < len(original.encode()) < 49152
        monkeypatch.setenv(host, "1")
        code, output, counts = _run_wi(args, tmp_path, capsys)
        assert code == 0 and len((output + counts).encode()) <= 10240
        assert pathlib.Path(output.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8") == original
        assert '{"common":51,"middle":40}' in counts
        assert "[inbox] # common active" in output
        assert '語ごとの省略数: {"middle":40,"common":50}' in output

    @pytest.mark.parametrize("count", [1, 30])
    def test_single_pattern_saves_only_large_closed_results(
        self, count: int, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        for i in range(count):
            path = _write_awi_file(notes, f"20261219-100000-{i:03d}.md", body=f"# common {i}")
            path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        for i in range(50):
            _write_awi_file(notes, f"20261219-100001-{i:03d}.md", body=f"# common active {i}")
        args = ["grep", "--summary-only", "--state=all", "common"]
        code, original, _ = _run_wi(args, tmp_path, capsys)
        assert code == 0 and 2048 < len(original.encode()) < 49152
        monkeypatch.setenv("CODEX_CI", "1")
        code, output, _ = _run_wi(args, tmp_path, capsys)
        assert code == 0 and output.count("common active") == 50
        if count == 1:
            assert output == original
        else:
            assert pathlib.Path(output.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8") == original
            assert "終了済み: 30件は保存先。未終了: 50件" in output
