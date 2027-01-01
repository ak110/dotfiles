import io
import zipfile
from types import SimpleNamespace
from typing import Any

import pytest
import session_ci_failure_evidence as evidence


def test_collect_matches_failures_to_the_first_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "a" * 40
    repo = "ak110/dotfiles"
    attempt = f"repos/{repo}/actions/runs/21/attempts/1"
    native = {
        "conclusion": "failure",
        "head_sha": sha,
        "id": 31,
        "name": "pytest-toolkit",
        "steps": [{"name": "pytest", "conclusion": "failure"}],
    }
    aggregate = {
        **native,
        "id": 32,
        "name": "required",
        "steps": [{"name": "必須checkの全実行結果確認", "conclusion": "failure"}],
    }
    lint = {
        **native,
        "id": 33,
        "name": "python-lint-other (3.15)",
        "steps": [{"name": "Python 3.15 pytest以外の検査", "conclusion": "failure"}],
    }

    def github(endpoint: str, *, paginate: bool = False) -> object:
        if endpoint == attempt:
            return {"id": 21, "head_sha": sha, "run_attempt": 1, "conclusion": "failure"}
        assert endpoint == f"{attempt}/jobs?per_page=100" and paginate
        return [
            {"total_count": 4, "jobs": [native, aggregate]},
            {"total_count": 4, "jobs": [lint, {"conclusion": "success"}]},
        ]

    seen = []

    def config(target: str, commit: str) -> dict[str, object]:
        seen.append((target, commit))
        return {"hooks": [{"id": "pyfltr", "files": r"\.py$", "stages": ["pre-commit"]}]}

    monkeypatch.setattr(evidence, "_github", github)
    monkeypatch.setattr(evidence, "_hook_configuration", config)
    result = evidence.collect(f"https://github.com/{repo}/actions/runs/21")
    assert seen == [(repo, sha)]
    assert result["commit"] == sha
    assert [(job["job"], job["steps"]) for job in result["jobs"]] == [
        ("pytest-toolkit", ["pytest"]),
        ("python-lint-other (3.15)", ["Python 3.15 pytest以外の検査"]),
    ]
    assert result["aggregation_jobs"] == ["required"]
    assert result["pre_commit"]["hooks"][0]["stages"] == ["pre-commit"]
    assert result["jobs"][0]["junit"] == {"missing": "このpytestジョブに対応するJUnitの名前が不明"}
    assert "junit" not in result["jobs"][1]


def test_supported_job_without_matching_artifact_reports_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    commit = "a" * 40
    job = {"id": 31, "name": "pytest-root", "head_sha": commit, "conclusion": "failure"}

    def github(endpoint: str, *, paginate: bool = False) -> Any:
        if endpoint.endswith("/attempts/1"):
            return {"id": 21, "head_sha": commit, "run_attempt": 1, "conclusion": "failure"}
        assert paginate
        if "/jobs?" in endpoint:
            return [{"total_count": 1, "jobs": [job]}]
        assert "/artifacts?" in endpoint
        return [{"total_count": 0, "artifacts": []}]

    monkeypatch.setattr(evidence, "_github", github)
    monkeypatch.setattr(evidence, "_hook_configuration", lambda *_: {})
    result = evidence.collect("https://github.com/owner/project/actions/runs/21")
    assert result["jobs"][0]["junit"] == {"missing": "JUnitの成果物が見つからない"}


def test_later_failure_is_not_counted_as_a_first_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def github(endpoint: str) -> dict[str, object]:
        assert endpoint.endswith("/attempts/1")
        return {"id": 21, "head_sha": "a" * 40, "run_attempt": 1, "conclusion": "success"}

    monkeypatch.setattr(evidence, "_github", github)
    result = evidence.collect("https://github.com/owner/project/actions/runs/21")
    assert result["excluded"] == "初回試行は失敗していない"
    assert "jobs" not in result


@pytest.mark.parametrize(
    ("job_name", "expected_name"),
    [
        ("pytest-toolkit (3.15, 1/8)", "pytest-toolkit-junit-1-of-8"),
        ("common-checks / pytest-linux (3.15, 6/6)", "pytest-linux-junit-6-of-6"),
        ("common-checks / pytest-toolkit (3.15, 1/5)", "pytest-toolkit-junit-1-of-5"),
        ("test-windows (tests, 2/2)", "pytest-windows-junit-2-of-2-1"),
        ("pytest (3.15, 2/2)", "pytest-root-junit-2-of-2"),
        ("pytest (3.15)", "pytest-root-junit"),
        ("browser-e2e (1/2)", "browser-e2e-junit-1-of-2"),
        ("browser-e2e (1/3)", "browser-e2e-junit-1-of-3"),
        ("browser-e2e", "browser-e2e-junit"),
    ],
)
def test_junit_reports_only_failed_nodes_with_explicit_identity(
    monkeypatch: pytest.MonkeyPatch, job_name: str, expected_name: str
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "report.xml",
            """<testsuite>
                <testcase name="ok">
                    <properties><property name="nodeid" value="commands_test.py::test_ok"/></properties>
                </testcase>
                <testcase name="bad"><failure>CPU上限: commands_test.py::test_bad[two]: diagnostic</failure></testcase>
                <testcase name="unclear"><error>diagnostic without the node ID</error></testcase>
            </testsuite>""",
        )
    sha = "a" * 40
    run_url = "https://github.com/ak110/dotfiles/actions/runs/21"

    def github(endpoint: str, *, paginate: bool = False) -> object:
        if endpoint.endswith("/attempts/1"):
            return {"id": 21, "head_sha": sha, "run_attempt": 1, "conclusion": "failure"}
        assert paginate
        if "/jobs?" in endpoint:
            return [
                {
                    "total_count": 1,
                    "jobs": [
                        {
                            "conclusion": "failure",
                            "head_sha": sha,
                            "id": 31,
                            "name": job_name,
                            "started_at": "2026-11-29T03:00:00Z",
                            "completed_at": "2026-11-29T03:01:00Z",
                        }
                    ],
                }
            ]
        assert "/artifacts?" in endpoint
        return [
            {
                "total_count": 2,
                "artifacts": [
                    {
                        "id": 41,
                        "name": expected_name,
                        "size_in_bytes": len(buffer.getvalue()),
                        "expired": False,
                        "created_at": "2026-11-29T03:00:30Z",
                    },
                    {
                        "id": 42,
                        "name": expected_name,
                        "size_in_bytes": len(buffer.getvalue()),
                        "expired": False,
                        "created_at": "2026-11-29T03:02:00Z",
                    },
                ],
            }
        ]

    def download(args: list[str], **_kwargs: object) -> SimpleNamespace:
        assert args[-1].endswith("/artifacts/41/zip")
        return SimpleNamespace(stdout=buffer.getvalue())

    monkeypatch.setattr(evidence, "_github", github)
    monkeypatch.setattr(evidence, "_hook_configuration", lambda *_: {})
    monkeypatch.setattr(evidence.process_tree, "run_with_timeout", download)
    assert evidence.collect(run_url)["jobs"][0]["junit"] == {
        "artifact_id": 41,
        "node_ids": ["commands_test.py::test_bad[two]"],
        "unresolved_node_count": 1,
    }


def _archive(xml: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.xml", xml)
    return buffer.getvalue()


def test_large_junit_uses_the_test_frame_and_preserves_classes_and_parameters() -> None:
    xml = (
        "<testsuite>"
        + ("<testcase><system-out>" + "x" * 8192 + "</system-out></testcase>") * 1024
        + r"""
      <testcase classname="agent-toolkit.pkg.wi_test.TestAppendEdit" name="test_append[a]">
        <failure>agent-toolkit/pkg/wi_test.py:420:
content.py:574: TypeError</failure>
      </testcase>
      <testcase classname="agent-toolkit.pkg.sweep_test" name="test_remove">
        <error>agent-toolkit\pkg\sweep_test.py:189: AssertionError</error>
      </testcase>
      <testcase name="test_other"><failure>FAILED pkg\other.py::test_other[x]</failure></testcase>
    </testsuite>"""
    )
    assert len(xml) > 8 * 1024 * 1024
    assert evidence._junit_nodes(_archive(xml)) == (
        [
            "agent-toolkit/pkg/sweep_test.py::test_remove",
            "agent-toolkit/pkg/wi_test.py::TestAppendEdit::test_append[a]",
            "pkg/other.py::test_other[x]",
        ],
        0,
    )


def test_junit_names_identify_tests_without_a_frame_in_the_test_file() -> None:
    xml = """
    <testsuite>
      <testcase classname="scripts.entry_test" name="test_load">
        <error message="failed on teardown">CPU gross上限: scripts/entry_test.py::test_load: 12秒</error>
      </testcase>
      <testcase classname="" name="pytools._internal.install_test">
        <error message="collection failure">pytools\\_internal\\install_test.py:11: in &lt;module&gt;</error>
      </testcase>
      <testcase classname="agent-toolkit.serve.browser_test.TestPage" name="test_reload[a.b]">
        <failure message="TimeoutError">page = 1</failure>
      </testcase>
      <testcase classname="agent-toolkit.serve.browser_test.TestPage" name="test_reload[a.b]">
        <error message="failed on teardown">item = 1</error>
      </testcase>
      <testcase classname=".claude.skills.test_sample" name="test_hidden"><failure>E</failure></testcase>
    </testsuite>"""
    assert evidence._junit_nodes(_archive(xml)) == (
        [
            ".claude/skills/test_sample.py::test_hidden",
            "agent-toolkit/serve/browser_test.py::TestPage::test_reload[a.b]",
            "pytools/_internal/install_test.py",
            "scripts/entry_test.py::test_load",
        ],
        0,
    )


def test_exception_group_uses_only_frames_matching_the_module() -> None:
    xml = """
    <testsuite>
      <testcase classname="agent-toolkit.pkg.sample.TestMove" name="test_move[a]">
        <failure>  |   File "/__w/repo/repo/agent-toolkit/pkg/sample.py", line 126, in test_move
      |   File "/__w/repo/repo/agent-toolkit/pkg/sample.py", line 149, in test_move</failure>
      </testcase>
      <testcase classname="pkg.other" name="test_other">
        <error>  |   File "/__w/repo/repo/other.py", line 10, in test_other</error>
      </testcase>
    </testsuite>"""
    assert evidence._junit_nodes(_archive(xml)) == (["agent-toolkit/pkg/sample.py::TestMove::test_move[a]"], 1)


@pytest.mark.parametrize("declaration", ["<!DOCTYPE testsuite>", '<!ENTITY x "y">'])
def test_junit_disallows_declarations_across_chunks(declaration: str) -> None:
    with pytest.raises(ValueError, match="DTD"):
        evidence._junit_nodes(_archive(" " * (65536 - 3) + declaration + "<testsuite/>"))


@pytest.mark.parametrize(("expired", "created", "reason"), [(True, "02", "期限切れ"), (False, "04", "時刻")])
def test_windows_missing_reason(monkeypatch: pytest.MonkeyPatch, expired: bool, created: str, reason: str) -> None:
    artifact = {"id": 42, "name": "pytest-windows-junit-1", "expired": expired, "created_at": created, "size_in_bytes": 1}
    monkeypatch.setattr(evidence, "_github", lambda *_args, **_kwargs: [{"total_count": 1, "artifacts": [artifact]}])
    job: dict[str, Any] = {"job": "test-windows (tests)", "started_at": "01", "completed_at": "03"}
    evidence._add_junit("ak110/dotfiles", "21", [job])
    assert reason in job["junit"]["missing"]
