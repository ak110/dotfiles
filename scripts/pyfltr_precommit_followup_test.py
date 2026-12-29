import pathlib

import pyfltr_precommit
import pytest
import verification_records
from _pyfltr_precommit_test_support import _record_pyfltr as _record_pyfltr
from _pyfltr_precommit_test_support import _repository as _repository
from _pyfltr_precommit_test_support import slot_events as slot_events
from agent_toolkit._testing.git_repository import commit_all, git_output, run_git
from pyfltr.command.targets import filter_by_globs
from pyfltr.config.config import load_config
from pyfltr.config.model import command_setting

_TEST = "def test_it():\n    assert {value}\n"


def _reviewed_lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, str]:
    """統合先`develop`から分かれたレーンで、最初のレビュー前チェックに成功した状態。 pyfltr: allow-comment(判断の理由)"""
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text(_TEST.format(value=1), encoding="utf-8")
    base = commit_all(repo, "統合先")
    run_git(repo, "branch", "-M", "develop")
    run_git(repo, "checkout", "--quiet", "-b", "lane")
    for name in ("first_test.py", "second_test.py"):
        (repo / name).write_text(_TEST.format(value=1), encoding="utf-8")
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repo, "レーンの変更")
    monkeypatch.chdir(repo)
    with monkeypatch.context() as patch:
        _record_pyfltr(patch)
        assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert not verification_records.needs_review_static(repo, git_output(repo, "rev-parse", "HEAD"))
    return repo, base


def _targets(repo: pathlib.Path, argv: list[str]) -> list[str]:
    return [pathlib.Path(path).relative_to(repo).as_posix() for path in argv if path.startswith(str(repo))]


@pytest.mark.parametrize("amend", [False, True])
def test_after_a_success_only_the_fixed_files_are_checked(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    slot_events: list[str],
    *,
    amend: bool,
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    (repo / "first_test.py").write_text(_TEST.format(value=2), encoding="utf-8")
    run_git(repo, "add", "--all")
    run_git(repo, "commit", "--quiet", *(["--amend", "--no-edit"] if amend else ["-m", "指摘の修正"]))
    run_git(repo, "checkout", "--quiet", "develop")
    (repo / "upstream_test.py").write_text(_TEST.format(value=1), encoding="utf-8")
    commit_all(repo, "ほかのレーンの変更")
    run_git(repo, "checkout", "--quiet", "lane")
    run_git(repo, "merge", "--quiet", "--no-edit", "develop")
    whole: list[list[str]] = []
    launched = _record_pyfltr(monkeypatch, whole=whole)
    slot_events.clear()
    capsys.readouterr()

    assert pyfltr_precommit.main(["--review-static", base]) == 0

    [lint] = launched
    assert whole == []
    assert not slot_events, "少数の試験だけの再レビューが、ほかのレーンの重い検証を待つ"
    assert _targets(repo, lint) == ["first_test.py"]
    disabled = lint[3].split(",")
    assert "ty" not in disabled and {"arid", "pytest"} <= set(disabled)
    out = capsys.readouterr().out
    assert "再レビュー" in out
    assert "first_test.py 1件" in out and "second_test.py" not in out
    head = git_output(repo, "rev-parse", "HEAD")
    assert verification_records.needs_review_static(repo, head), "絞った実行を、全部の成功として扱わせない"
    assert not verification_records.review_static_unfinished(repo, head), "再レビューを頼める"

    launched.clear()
    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 0
    assert len(whole) == 1 and "scan_invariant_test.py" in _targets(repo, launched[-1])
    assert slot_events == ["acquire", "release"]
    assert not verification_records.needs_review_static(repo, head)


@pytest.mark.parametrize("name", ["a.md", "a.py", "a_test.py"])
def test_no_check_of_a_fixed_document_or_module_waits_for_the_shared_slot(name: str) -> None:
    config = load_config(config_dir=pathlib.Path(__file__).parents[1])
    waiting = [
        command
        for command, tool in config.commands.items()
        if tool.type == "linter"
        and config.values.get(command)
        and command != "arid"
        and filter_by_globs([pathlib.Path(name)], tool.target_globs())
        and not command_setting(config.values, command, "short-static", tool.short_static)
    ]
    assert not waiting, "外側の枠を外しても、pyfltrがこの検査のために共有実行枠を待つ"


def test_failure_in_the_fixed_files_is_returned(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    (repo / "first_test.py").write_text(_TEST.format(value=0), encoding="utf-8")
    commit_all(repo, "誤った修正")
    _record_pyfltr(monkeypatch)
    assert pyfltr_precommit.main(["--review-static", base]) == 1
    assert verification_records.review_static_unfinished(repo, git_output(repo, "rev-parse", "HEAD"))
    out = capsys.readouterr().out
    assert "first_test.py::test_it" in out and "assert 0" in out
    log = pathlib.Path(out.rpartition("詳細ログ: ")[2].strip())
    assert "first_test.py" in log.read_text(encoding="utf-8")


def test_followup_without_own_changes_is_finished(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    run_git(repo, "commit", "--quiet", "--allow-empty", "-m", "差分なし")
    _record_pyfltr(monkeypatch)
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert not verification_records.review_static_unfinished(repo, git_output(repo, "rev-parse", "HEAD"))


def test_every_run_names_the_interleaving_skills_of_the_whole_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    skill = ".claude/skills/lane-allocation-interleavings/SKILL.md"
    assert skill not in capsys.readouterr().out
    target = repo / "agent-toolkit/agent_toolkit/_atk/lane_records.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    commit_all(repo, "対象の変更")
    _record_pyfltr(monkeypatch)
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert skill in capsys.readouterr().out
    (repo / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
    commit_all(repo, "対象外の修正")
    _record_pyfltr(monkeypatch, pytest_code=1)
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert skill in capsys.readouterr().out


@pytest.mark.parametrize("case", ["other-branch", "integrated", "failed"])
def test_first_check_of_a_change_covers_everything(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    if case == "other-branch":
        run_git(repo, "checkout", "--quiet", "-b", "another")
    elif case == "integrated":
        run_git(repo, "branch", "--force", "develop", "lane")
        base = git_output(repo, "rev-parse", "develop")
    else:
        directory = verification_records.records_dir(repo)
        assert directory is not None
        (directory / "review-static.json").unlink()
        with monkeypatch.context() as patch:
            _record_pyfltr(patch, pytest_code=1)
            assert pyfltr_precommit.main(["--review-static", base]) == 1
    (repo / "first_test.py").write_text(_TEST.format(value=2), encoding="utf-8")
    commit_all(repo, "次の変更")
    whole: list[list[str]] = []
    launched = _record_pyfltr(monkeypatch, whole=whole)
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert len(whole) == 1 and "scan_invariant_test.py" in _targets(repo, launched[-1])


@pytest.mark.parametrize("base_kind", ["same", "later", "earlier"])
def test_followup_from_unintegrated_base(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, base_kind: str) -> None:
    repo, integrated = _reviewed_lane(tmp_path, monkeypatch)
    run_git(repo, "checkout", "--quiet", "-b", "next")
    base = git_output(repo, "rev-parse", "HEAD")
    (repo / "second_test.py").write_text(_TEST.format(value=2), encoding="utf-8")
    head = commit_all(repo, "次のWI")
    whole: list[list[str]] = []
    launched = _record_pyfltr(monkeypatch, whole=whole)
    assert pyfltr_precommit.main(["--review-static", base, "--whole"]) == 0
    assert verification_records.needs_review_static(repo, head)
    whole.clear()
    launched.clear()
    (repo / "first_test.py").write_text(_TEST.format(value=3), encoding="utf-8")
    commit_all(repo, "手直し")
    current = {"same": base, "later": head, "earlier": integrated}[base_kind]
    assert pyfltr_precommit.main(["--review-static", current]) == 0
    if base_kind == "earlier":
        assert len(whole) == 1 and "scan_invariant_test.py" in _targets(repo, launched[-1])
    else:
        assert not whole
        assert _targets(repo, launched[-1]) == ["first_test.py"]
