# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import datetime
import json
import pathlib
import shlex
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.wi import filters, listing
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_entry_files import HELD_LEASE
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _FIXED_TIMESTAMP, _setup_notes, _write_awi_file, _write_uwi_file


def set_process_loop_repositories(monkeypatch: pytest.MonkeyPatch, paths: list[pathlib.Path]) -> None:
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({str(path): {"edit": "allow", "process_loop": True} for path in paths}),
    )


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


@pytest.mark.parametrize(
    ("user_comment", "expected"),
    [
        ("all", {"commented.md", "plain.md", "fenced.md", "empty.md"}),
        ("yes", {"commented.md"}),
        ("no", {"plain.md", "fenced.md", "empty.md"}),
    ],
)
def test_list_filters_entries_with_user_comment(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    user_comment: str,
    expected: set[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "commented.md", body="本文\n\n## ユーザーコメント\n\n指摘")
    _write_awi_file(notes, "plain.md", body="本文")
    _write_awi_file(notes, "fenced.md", body="本文\n\n```text\n## ユーザーコメント\n指摘\n```")
    _write_awi_file(notes, "empty.md", body="本文\n\n## ユーザーコメント\n")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--jsonl", "--skip-pull", f"--user-comment={user_comment}"], home=tmp_path)
    assert result.value.code == 0
    assert {json.loads(line)["filename"] for line in capsys.readouterr().out.splitlines()} == expected


def _write_merge_entries(notes: pathlib.Path) -> None:
    entries = {
        "20261206-120000-001.md": ("inbox", "source: add-awi-by-user\nmerge_branch: feat/pending\n"),
        "20261206-120000-002.md": ("inbox", "source: implement\nmerge_branch: feat/implemented\n"),
        "20261206-120000-003.md": ("adopted", "source: implement\nmerge_branch: feat/adopted\n"),
        "20261206-120000-004.md": ("rejected", "merge_branch: feat/rejected\n"),
        "20261206-120000-005.md": ("inbox", "source: implement\nmerge_branch: ''\n"),
    }
    for filename, (state, extra) in entries.items():
        entry_path(notes, filename).parent.mkdir(parents=True, exist_ok=True)
        entry_path(notes, filename).write_text(
            f"---\nstate: {state}\ntarget_repo: github.com/example/foo\ntype: awi\n{extra}---\n\n本文\n", encoding="utf-8"
        )
    _write_uwi_file(notes, "20261206-120000-006.md")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], {"20261206-120000-001.md", "20261206-120000-002.md", "20261206-120000-005.md", "20261206-120000-006.md"}),
        (["--merge-branch=yes"], {"20261206-120000-001.md", "20261206-120000-002.md"}),
        (["--merge-branch=no"], {"20261206-120000-005.md", "20261206-120000-006.md"}),
        (
            ["--merge-branch=yes", "--state=all"],
            {"20261206-120000-001.md", "20261206-120000-002.md", "20261206-120000-003.md", "20261206-120000-004.md"},
        ),
        (["--merge-branch=no", "--state=all"], {"20261206-120000-005.md", "20261206-120000-006.md"}),
        (["--merge-branch=yes", "--source=implement"], {"20261206-120000-002.md"}),
    ],
)
def test_list_filters_merge_awi_by_merge_branch_not_source(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str], expected: set[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _write_merge_entries(notes)
    records = [
        json.loads(line)
        for line in _run_wi(capsys, tmp_path, 0, ["wi", "list", "--jsonl", "--skip-pull", *argv]).out.splitlines()
    ]
    assert {record["filename"] for record in records} == expected


def test_list_jsonl_reports_merge_branch_for_every_row(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = _setup_notes(tmp_path)
    _write_merge_entries(notes)
    out = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--jsonl", "--skip-pull", "--state=all"]).out
    assert {record["filename"]: record["merge_branch"] for record in map(json.loads, out.splitlines())} == {
        "20261206-120000-001.md": "feat/pending",
        "20261206-120000-002.md": "feat/implemented",
        "20261206-120000-003.md": "feat/adopted",
        "20261206-120000-004.md": "feat/rejected",
        "20261206-120000-005.md": None,
        "20261206-120000-006.md": None,
    }


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize(
    ("merge_branch", "expected"),
    [
        ("all", {"20261206-120000-001.md", "20261206-120000-002.md", "20261206-120000-005.md"}),
        ("yes", {"20261206-120000-001.md", "20261206-120000-002.md"}),
        ("no", {"20261206-120000-005.md"}),
    ],
)
def test_list_parses_merge_branch_only_when_filtering(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: bool,
    merge_branch: str,
    expected: set[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_merge_entries(notes)
    parsed: list[str] = []
    original = filters.merge_branch_of_text
    monkeypatch.setattr(filters, "merge_branch_of_text", lambda kind, text: parsed.append(text) or original(kind, text))
    target = ["--configured-repos"] if configured else ["--target-repo=github.com/example/foo"]
    if configured:
        repository = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
        monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    out = _run_wi(
        capsys,
        tmp_path,
        0,
        ["wi", "list", "--jsonl", "--skip-pull", "--type=awi", f"--merge-branch={merge_branch}", *target],
    ).out
    assert {json.loads(line)["filename"] for line in out.splitlines()} == expected
    assert bool(parsed) == (merge_branch != "all")


@pytest.mark.parametrize(
    "argv",
    [
        ["--state=processable", "--selection-candidates", "--target-repo=github.com/example/foo"],
        ["--staleness-for=20261206-000000-001.md"],
    ],
)
def test_list_rejects_merge_branch_with_restricted_modes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    _setup_notes(tmp_path)
    err = _run_wi(capsys, tmp_path, 2, ["wi", "list", "--skip-pull", "--merge-branch=yes", *argv]).err
    assert "併用できない" in err or "省略値にしてください" in err


@pytest.mark.usefixtures("real_git")
def test_candidate_records_match_filtered_candidates(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    set_process_loop_repositories(monkeypatch, [repo])
    _write_awi_file(notes, "ready.md")
    blocked = _write_awi_file(notes, "blocked.md", body="候補外の依存待ち")
    blocked.write_text(
        blocked.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [missing.md]\n"), encoding="utf-8"
    )
    _write_uwi_file(notes, "unanswered.md", question="候補外の未回答", answer="")
    report = _write_uwi_file(notes, "run-skill.md", question="回答済みの報告", answer="回答", source="run-skill")
    report.write_text(
        report.read_text(encoding="utf-8").replace("type: uwi\n", "type: uwi\nrun_skill_report: true\n"), encoding="utf-8"
    )
    snapshot = listing.configured_repo_snapshot(notes, config.resolve_configured_repositories())[0]
    records = snapshot.candidate_records()
    assert {record["filename"] for record in records} == {"ready.md", "run-skill.md"}
    assert len(records) == len(snapshot.candidates) and snapshot.lane_limit == 1
    ready = next(record for record in records if record["filename"] == "ready.md")
    assert ready["body"] == entry_path(notes, "ready.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("output", ["--jsonl", "--no-jsonl", "--summary-only", "--count"])
def test_list_output_preserves_source_matches(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], output: str) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "first.md", source="session-review", body="要約")
    _write_uwi_file(notes, "second.md", source="session-review", question="質問", answer="回答")
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "list", "--skip-pull", "--source=session-review", output],
            home=tmp_path,
            _output_capture_active=True,
        )
    assert result.value.code == 0
    captured = capsys.readouterr()
    assert not captured.err
    if output == "--count":
        assert captured.out == "2\n"
    else:
        assert "first.md" in captured.out and "second.md" in captured.out
        assert "要約" in captured.out and "質問" in captured.out


def test_repeatable_filters_use_or_within_kind_and_and_across_kinds(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, "foo.md", target_repo="github.com/example/foo", source="agent")
    held = _write_uwi_file(
        notes,
        "bar.md",
        target_repo="github.com/example/bar",
        answer="承認する",
        source="human",
    )
    held.write_text(held.read_text(encoding="utf-8").replace("state: inbox", "state: hold"), encoding="utf-8")
    _write_awi_file(notes, "excluded.md", target_repo="github.com/example/baz", source="agent")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "list",
                "--skip-pull",
                "--target-repo=github.com/example/foo",
                "--target-repo=github.com/example/bar",
                "--target-repo=github.com/example/foo",
                "--type=awi",
                "--type=uwi",
                "--status=inbox",
                "--status=hold",
                "--answered=all",
                "--answered=yes",
                "--source=agent",
                "--source=human",
                "--no-jsonl",
            ],
            home=tmp_path,
        )

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert output.count("foo.md:") == 1
    assert output.count("bar.md:") == 1
    assert "excluded.md:" not in output


class TestListSourceFilter:
    @pytest.mark.parametrize(
        ("source_filter", "expected_filename", "excluded_filename"),
        [
            ("session-review", "fb-001.md", "fb-002.md"),
            ("!session-review", "fb-002.md", "fb-001.md"),
        ],
    )
    def test_source_filter(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        source_filter: str,
        expected_filename: str,
        excluded_filename: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", source="session-review")
        _write_awi_file(notes, "fb-002.md", source=None)

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", f"--source={source_filter}"])
        assert expected_filename in captured.out
        assert excluded_filename not in captured.out

    @pytest.mark.parametrize(
        ("filters", "expected"),
        [
            (["--source=human"], {"unset.md", "empty.md"}),
            (["--source=agent"], {"review.md", "agent.md", "human-literal.md"}),
            (["--source=all"], {"unset.md", "empty.md", "review.md", "agent.md", "human-literal.md"}),
            (
                ["--source=session-review", "--source=all"],
                {"unset.md", "empty.md", "review.md", "agent.md", "human-literal.md"},
            ),
            (["--source=session-review", "--source=human"], {"unset.md", "empty.md", "review.md"}),
            (["--source=!session-review"], {"unset.md", "empty.md", "agent.md", "human-literal.md"}),
        ],
    )
    def test_source_categories_split_human_and_agent_entries(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        filters: list[str],
        expected: set[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "unset.md", source=None)
        _write_awi_file(notes, "empty.md", source="''")
        _write_awi_file(notes, "review.md", source="session-review")
        _write_awi_file(notes, "agent.md", source="agent")
        _write_awi_file(notes, "human-literal.md", source="human")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--skip-pull", "--jsonl", *filters])
        assert {json.loads(line)["filename"] for line in captured.out.splitlines()} == expected

    @pytest.mark.parametrize("value", ["--source=", "--source=!", "--source=!human", "--source=!agent", "--source=!all"])
    def test_invalid_source_value_rejected(
        self,
        tmp_path: pathlib.Path,
        value: str,
    ) -> None:
        _setup_notes(tmp_path)

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", value], home=tmp_path)

        assert exc_info.value.code == 2

    def test_filter_matches_exact_source_for_uwi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, "uwi-001.md", source="session-review")
        _write_uwi_file(notes, "uwi-002.md", source=None)

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=uwi", "--status=all", "--source=session-review"])
        assert "uwi-001.md" in captured.out
        assert "uwi-002.md" not in captured.out


class TestListLegacyTypeValues:
    def test_legacy_type_values_are_listed_as_current_types(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "fb-001.md")
        path.write_text(
            "---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: feedback\n---\n\n本文1\n",
            encoding="utf-8",
        )
        path = _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md")
        path.write_text(
            "---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: tbd\n---\n\nq1\n",
            encoding="utf-8",
        )

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list"])
        assert captured.out == (
            "# awi\nfb-001.md: github.com/example/foo [inbox/normal/ready] 本文1\n"
            f"# uwi\n{_FIXED_TIMESTAMP}-001.md: github.com/example/foo [inbox/unanswered] q1\n"
        )

        with pytest.raises(SystemExit) as uwi_info:
            atk.main(["wi", "list", "--type=uwi"], home=tmp_path)
        assert uwi_info.value.code == 0
        assert capsys.readouterr().out.splitlines()[0] == "# uwi"

        with pytest.raises(SystemExit) as legacy_info:
            atk.main(["wi", "list", "--type=tbd"], home=tmp_path)
        assert legacy_info.value.code == 2


class TestListTypeFilter:
    def test_type_awi_outputs_only_awi_section(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=awi"])
        assert captured.out == "# awi\nfb-001.md: github.com/example/foo [inbox/normal/ready] 本文1\n"

    def test_type_uwi_outputs_status_label(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--type=uwi", "--answered=no"])
        assert captured.out == f"# uwi\n{_FIXED_TIMESTAMP}-001.md: github.com/example/foo [inbox/unanswered] q1\n"

    @pytest.mark.parametrize(
        ("depends", "label"), [("", "[inbox/answered]"), ("depends_on: [missing.md]\n", "[inbox/answered/blocked]")]
    )
    def test_answered_uwi_status_label_omits_type_and_shows_blocked_reason(
        self, depends: str, label: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_uwi_file(notes, f"{_FIXED_TIMESTAMP}-001.md", question="q1", answer="回答済み")
        path.write_text(path.read_text(encoding="utf-8").replace("type: uwi\n", f"type: uwi\n{depends}"), encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--type=uwi", "--answered=yes"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert f"{_FIXED_TIMESTAMP}-001.md: github.com/example/foo {label}" in output
        assert "[uwi/" not in output
        assert ("blocked_reason=missing-dependency" in output) == bool(depends)

    def test_type_all_omits_empty_section_header(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", body="本文1")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list"])
        assert "# awi" in captured.out
        assert "# uwi" not in captured.out


class TestMultipleFiltersCombinedAsAnd:
    """target-repo・source・type・status・answeredの同時指定がAND条件で対象を限定する。

    `--answered`はAWIを無条件除外する仕様（`_answered_matches`が`entry_type != WI_TYPE_UWI`時に
    `False`を返す）のため、`--answered=no`とtype不一致（awi）を1回の呼び出しで同時に指定すると
    type条件の除外効果がanswered条件の除外効果と区別できなくなる。
    target-repo・source・type・statusの4条件は`--answered=all`（無効化）の下で検証し、
    answered条件は同一の4条件（uwiのみ）を満たすエントリ同士の回答有無差分で別途検証する。
    """

    def test_target_repo_source_type_status_combined_narrows_to_intersection(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        matching_repo = "github.com/example/matching"
        notes = _setup_notes(tmp_path)

        _write_uwi_file(notes, "uwi-matching.md", target_repo=matching_repo, source="session-review")

        _write_uwi_file(
            notes,
            "uwi-other-repo.md",
            target_repo="github.com/example/other",
            source="session-review",
        )

        _write_uwi_file(notes, "uwi-other-source.md", target_repo=matching_repo, source="user-issue")

        _write_awi_file(notes, "fb-other-type.md", target_repo=matching_repo, source="session-review")

        processing_dir = entry_path(notes, "uwi-other-status.md", fallback_date=datetime.date(2026, 10, 1)).parent
        processing_dir.mkdir(parents=True, exist_ok=True)
        (processing_dir / "uwi-other-status.md").write_text(
            f"---\nstate: processing\n{HELD_LEASE}target_repo: {matching_repo}\ntype: uwi\nquestion_type: free-form\n"
            "source: session-review\n---\n\n## 質問\n\n本文\n\n## 回答\n\n",
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "list",
                    f"--target-repo={matching_repo}",
                    "--source=session-review",
                    "--type=uwi",
                    "--status=inbox",
                    "--answered=all",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "uwi-matching.md" in captured.out
        assert "uwi-other-repo.md" not in captured.out
        assert "uwi-other-source.md" not in captured.out
        assert "fb-other-type.md" not in captured.out
        assert "uwi-other-status.md" not in captured.out

    def test_answered_narrows_within_already_matching_four_conditions(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        matching_repo = "github.com/example/matching"
        notes = _setup_notes(tmp_path)
        _write_uwi_file(notes, "uwi-unanswered.md", target_repo=matching_repo, source="session-review", answer="")
        _write_uwi_file(
            notes,
            "uwi-answered.md",
            target_repo=matching_repo,
            source="session-review",
            answer="回答済み",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(
                [
                    "wi",
                    "list",
                    f"--target-repo={matching_repo}",
                    "--source=session-review",
                    "--type=uwi",
                    "--status=inbox",
                    "--answered=no",
                ],
                home=tmp_path,
            )

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "uwi-unanswered.md" in captured.out
        assert "uwi-answered.md" not in captured.out


@pytest.mark.usefixtures("real_git")
@pytest.mark.parametrize(
    ("registered", "branch", "stored_branch", "code", "has_candidate"),
    [
        (False, None, "main", 0, True),
        (False, "auto", "main", 0, True),
        (False, "main", "main", 1, False),
        (True, "main", "main", 0, True),
        (True, "main", "release", 0, False),
        (True, "auto", "release", 0, False),
        (True, "typo", "main", 1, False),
        (False, None, None, 0, False),
        (False, "auto", None, 0, False),
    ],
)
def test_selection_candidates_distinguish_empty_and_invalid_branch(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registered: bool,
    branch: str | None,
    stored_branch: str | None,
    code: int,
    has_candidate: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", origin="https://github.com/example/foo.git", commit_message="基点"
    )
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git_repository.run_git(repo, "branch", "--set-upstream-to=origin/main", "main")
    settings = {"branches": ["main", "release"], "default_branch": "main"} if registered else {}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", **settings}}))
    name = "20261211-000000-001.md"
    if stored_branch is not None:
        _write_awi_file(notes, name)
        if registered:
            path = entry_path(notes, name)
            path.write_text(
                path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\ntarget_branch: {stored_branch}\n"),
                encoding="utf-8",
            )
    args = ["wi", "list", "--jsonl", "--state=processable", "--skip-pull", f"--target-repo={repo}"]
    if branch is not None:
        args.append(f"--target-branch={branch}")
    result = _run_wi(capsys, tmp_path, code, [*args, "--selection-candidates"])
    if has_candidate:
        assert [json.loads(line)["filename"] for line in result.out.splitlines()] == [name]
        assert not result.err
    else:
        assert not result.out
        if code:
            assert branch is not None and branch in result.err and "次の操作:" in result.err
            normal = _run_wi(capsys, tmp_path, 0, args)
            assert not normal.out and not normal.err
        else:
            assert "選定候補は0件" in result.err


@pytest.mark.usefixtures("real_git")
def test_queue_candidate_recheck_includes_old_ready_before_new(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    old, recent, cooled = ("20261210-000000-001.md", "20261211-000000-001.md", "20261209-000000-001.md")
    _write_awi_file(notes, old)
    baseline = tmp_path / "start.json"
    common = ["wi", "list", "--jsonl", "--state=processable", f"--target-repo={repo}", "--skip-pull"]
    _run_wi(capsys, tmp_path, 0, [*common, "--selection-candidates", "--snapshot-output", str(baseline)])
    _write_awi_file(notes, recent)
    _write_awi_file(notes, cooled)
    path = entry_path(notes, cooled)
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ncooldown_until: '2099-01-01T00:00:00+00:00'\n"),
        encoding="utf-8",
    )
    diff = _run_wi(capsys, tmp_path, 0, [*common, "--new-since", str(baseline)])
    assert old not in diff.out and recent in diff.out
    candidates = _run_wi(capsys, tmp_path, 0, [*common, "--selection-candidates"])
    assert [json.loads(line)["filename"] for line in candidates.out.splitlines()] == [old, recent]
    assert not candidates.err


@pytest.mark.usefixtures("real_git")
@pytest.mark.parametrize("branch", ["auto", "main"])
def test_candidate_branch_registry_read_failure_is_not_a_valid_empty_target(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    branch: str,
) -> None:
    _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "[]")
    args = ["wi", "list", "--state=processable", "--jsonl", "--skip-pull", f"--target-repo={repo}", f"--target-branch={branch}"]
    result = _run_wi(capsys, tmp_path, 1, [*args, "--selection-candidates"])
    assert not result.out and "系統登録を確認できない" in result.err and "次の操作:" in result.err
    ordinary = _run_wi(capsys, tmp_path, 0, args)
    assert not ordinary.out and "登録を読めない" in ordinary.err


@pytest.mark.usefixtures("real_git")
def test_candidate_order_does_not_mean_every_candidate_is_ready(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    waiting, prerequisite = "20261210-000000-001.md", "20261211-000000-001.md"
    processing = "20261210-010000-001.md"
    owned = _write_awi_file(notes, processing)
    owned.write_text(
        owned.read_text(encoding="utf-8").replace("state: inbox\n", f"state: processing\n{HELD_LEASE}"),
        encoding="utf-8",
    )
    path = _write_awi_file(notes, waiting)
    _write_awi_file(notes, prerequisite)
    path.write_text(
        path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\ndepends_on: [{prerequisite}]\n"),
        encoding="utf-8",
    )
    args = ["wi", "list", "--state=processable", "--selection-candidates", f"--target-repo={repo}", "--skip-pull"]
    output = _run_wi(capsys, tmp_path, 0, [*args, "--target-branch=auto"])
    rows = [json.loads(line) for line in output.out.splitlines()]
    assert [(row["filename"], row["state"], row["ready"], row["prerequisites"]) for row in rows] == [
        (waiting, "inbox", False, [prerequisite]),
        (processing, "processing", True, []),
        (prerequisite, "inbox", True, []),
    ]


@pytest.mark.usefixtures("real_git")
def test_candidate_examples_pass_paths_with_spaces_as_single_arguments(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    repo = git_repository.init_repository(tmp_path / "repo with spaces", origin="https://github.com/example/foo.git")
    name = "20261211-000000-001.md"
    _write_awi_file(notes, name)
    snapshot_path = tmp_path / "snapshot with spaces.json"
    help_output = _run_wi(capsys, tmp_path, 0, ["wi", "list", "--help"]).out
    examples = [
        line.strip()
        for line in help_output.splitlines()
        if line.strip().startswith("atk wi list --jsonl --state=processable --selection-candidates")
    ]
    guide = pathlib.Path(__file__).resolve().parents[4] / "docs/guide/claude-code-wi.md"
    (guide_example,) = [
        segment
        for segment in guide.read_text(encoding="utf-8").split("`")
        if segment.startswith("atk wi list --state=processable --selection-candidates")
    ]
    assert len(examples) == 2
    for example in (*examples, guide_example):
        expanded = example.replace("<対象worktreeの絶対パス>", str(repo)).replace(
            "<開始時集合JSONの絶対パス>", str(snapshot_path)
        )
        args = [arg for arg in shlex.split(expanded)[1:] if arg != "--pull"]
        result = _run_wi(capsys, tmp_path, 0, [*args, "--skip-pull"])
        assert [json.loads(line)["filename"] for line in result.out.splitlines()] == [name]
    assert snapshot_path.is_file()
