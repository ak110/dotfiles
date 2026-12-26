import json
import pathlib
import re
import tomllib

import check_file_lines
import ci_annotations
import golden_paths
import pytest
from agent_toolkit._testing.git_repository import init_repository, run_git


def _jsonl(*records: dict[str, object]) -> str:
    return "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"


def _command(command: str, status: str, **extra: object) -> dict[str, object]:
    return {"kind": "command", "command": command, "status": status, "rc": 1, **extra}


def test_failed_command_summary_precedes_errors_and_warnings_are_dropped() -> None:
    text = _jsonl(
        {"kind": "header", "commands": ["colloquial-check", "ruff-check"]},
        _command("colloquial-check", "warning"),
        {
            "kind": "diagnostic",
            "command": "colloquial-check",
            "file": "a.md",
            "messages": [{"line": 1, "severity": "warning", "msg": "口語"}],
        },
        _command("ruff-check", "failed"),
        {
            "kind": "diagnostic",
            "command": "ruff-check",
            "file": "b.py",
            "messages": [
                {"line": 2, "col": 3, "rule": "W1", "severity": "warning", "msg": "警告相当"},
                {"line": 5, "col": 1, "rule": "F401", "severity": "error", "msg": "未使用のインポート"},
            ],
        },
        {"kind": "summary", "exit": 1},
    )

    lines = ci_annotations.from_pyfltr_jsonl(text)

    assert lines == [
        "::error title=pyfltr ruff-check::ruff-checkが失敗した（終了コード1、診断1件）。",
        "::error file=b.py,line=5,col=1,title=ruff-check%3A F401::未使用のインポート",
    ]


def test_command_failed_only_by_warnings_keeps_their_locations() -> None:
    warning = {"line": 2, "severity": "warning", "msg": "警告"}
    text = _jsonl(
        _command("warns", "failed"),
        {"kind": "diagnostic", "command": "warns", "file": "a.py", "messages": [warning]},
        _command("mixed", "failed"),
        {
            "kind": "diagnostic",
            "command": "mixed",
            "file": "b.py",
            "messages": [{"line": 5, "severity": "error", "msg": "誤り"}],
        },
        {"kind": "diagnostic", "command": "mixed", "file": "c.py", "messages": [warning]},
    )

    assert ci_annotations.from_pyfltr_jsonl(text) == [
        "::error title=pyfltr warns::warnsが失敗した（終了コード1、診断1件）。",
        "::error title=pyfltr mixed::mixedが失敗した（終了コード1、診断1件）。",
        "::error file=b.py,line=5,title=mixed::誤り",
        "::error file=a.py,line=2,title=warns::警告",
    ]


def test_failed_command_without_diagnostics_carries_output_head() -> None:
    message = "\n".join(f"行{index}" for index in range(8))
    lines = ci_annotations.from_pyfltr_jsonl(_jsonl(_command("file-lines", "failed", message=message)))

    assert len(lines) == 1
    assert lines[0].startswith("::error title=pyfltr file-lines::file-linesが失敗した（終了コード1、診断0件）。%0A行0%0A")
    assert "行4%0A（以下省略" in lines[0]
    assert "行5" not in lines[0]


def test_summaries_of_all_failed_commands_survive_the_annotation_limit() -> None:
    records: list[dict[str, object]] = []
    for name in ("mypy", "pyright"):
        records.append(_command(name, "failed"))
        records.append(
            {
                "kind": "diagnostic",
                "command": name,
                "file": "x.py",
                "messages": [{"line": index + 1, "severity": "error", "msg": "型"} for index in range(20)],
            }
        )

    lines = ci_annotations.from_pyfltr_jsonl(_jsonl(*records))

    assert len(lines) == ci_annotations.MAX_ANNOTATIONS
    assert lines[0].startswith("::error title=pyfltr mypy::")
    assert lines[1].startswith("::error title=pyfltr pyright::")
    assert all("file=x.py" in line for line in lines[2:])


def test_properties_and_messages_are_escaped() -> None:
    line = ci_annotations.annotation("a:b,c", "50%\r\nnext", file="d,e:f.py", line=1)

    assert line == "::error file=d%2Ce%3Af.py,line=1,title=a%3Ab%2Cc::50%25%0D%0Anext"


def test_junit_failures_and_errors() -> None:
    text = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
<testcase classname="pkg.mod_test" name="test_ok" time="0.1" />
<testcase classname="pkg.mod_test" name="test_ng" file="pkg/mod_test.py" line="9" time="0.1">
<failure message="assert 1 == 2">traceback</failure></testcase>
<testcase classname="pkg.other_test" name="test_setup" time="0.1"><error message="fixture">tb</error></testcase>
<testcase classname="" name="pkg.broken_test" time="0.0"><error message="collection failure">pkg/broken_test.py:3: in load
    load(None)
E   TypeError: argument 1 must be str, not None</error></testcase>
</testsuite></testsuites>
"""
    lines = ci_annotations.from_junit(text)

    assert lines == [
        "::error title=pytest::pytestで3件の試験が失敗した。各試験の注釈とジョブのログを確認する。",
        "::error file=pkg/mod_test.py,line=10,title=pytest failure%3A pkg.mod_test%3A%3Atest_ng::"
        "pkg.mod_test::test_ng%0Aassert 1 == 2",
        "::error title=pytest error%3A pkg.other_test%3A%3Atest_setup::pkg.other_test::test_setup%0Afixture",
        "::error title=pytest error%3A pkg.broken_test::"
        "pkg.broken_test%0A収集のエラー%0ATypeError: argument 1 must be str, not None",
    ]


@pytest.mark.parametrize("content", [None, "{broken", ""])
def test_unreadable_or_empty_input_still_reports(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    path = tmp_path / "pyfltr.jsonl"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    assert ci_annotations.main(["pyfltr", str(path)]) == 0

    output = capsys.readouterr().out.splitlines()
    assert len(output) == 1
    assert output[0].startswith("::error title=pyfltr::")


def test_file_lines_error_pattern_parses_the_diagnostic(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = init_repository(tmp_path)
    (repository / "big.py").write_bytes(b"x\n" * 1001)
    run_git(repository, "add", "--", "big.py")
    assert check_file_lines.check_repository(repository) == 1
    output = capsys.readouterr().out.splitlines()

    pyproject = tomllib.loads((pathlib.Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    pattern = pyproject["tool"]["pyfltr"]["custom-commands"]["file-lines"]["error-pattern"]

    match = re.match(pattern, output[0])
    assert match is not None
    assert (match["file"], match["line"]) == ("big.py", "1")


@pytest.mark.parametrize("skipped", [True, False])
def test_skipped_golden_path_is_named_instead_of_a_startup_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], skipped: bool
) -> None:
    ledger = {"paths": {"loop": {"owners": ["loop/**"], "tests": ["loop/run_test.py::test_run"]}}}
    (tmp_path / "scripts").mkdir()
    (tmp_path / golden_paths.LEDGER_PATH).write_text(json.dumps(ledger), encoding="utf-8")
    junit = tmp_path / "junit.xml"
    result = "<skipped />" if skipped else ""
    junit.write_text(
        '<testsuites><testsuite><testcase classname="loop.run_test" name="test_run">'
        f"{result}</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    assert ci_annotations.main(["junit", str(junit)]) == 0

    output = capsys.readouterr().out
    assert output.count("::error") == 1
    assert ("検査の起動前の失敗など" in output) is not skipped
    assert ("流れloopの試験loop/run_test.py::test_runがスキップされた" in output) is skipped
