import json
import pathlib
import subprocess
from typing import Any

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
    head = git_output(repo, "rev-parse", "HEAD")
    assert not verification_records.needs_review_static(repo, head)
    assert verification_records.passed_all_cross_file_tests(repo, head)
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


@pytest.mark.parametrize("change", ["added", "deleted", "merged"])
def test_after_a_success_a_change_that_can_break_other_files_is_checked_with_everything(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    if change == "added":
        (repo / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
        commit_all(repo, "ファイルの追加")
    elif change == "deleted":
        (repo / "second_test.py").unlink()
        commit_all(repo, "ファイルの削除")
    else:
        run_git(repo, "checkout", "--quiet", "develop")
        (repo / "src" / "upstream.py").write_text("x = 1\n", encoding="utf-8")
        commit_all(repo, "ほかのレーンの変更")
        run_git(repo, "checkout", "--quiet", "lane")
        run_git(repo, "merge", "--quiet", "--no-edit", "develop")
    whole: list[list[str]] = []
    launched = _record_pyfltr(monkeypatch, whole=whole)

    assert pyfltr_precommit.main(["--review-static", base]) == 0

    assert len(whole) == 1 and "scan_invariant_test.py" in _targets(repo, launched[-1])
    checked = git_output(repo, "rev-parse", "HEAD")
    assert verification_records.matching_review_static_bases(repo, checked) == [base]

    whole.clear()
    launched.clear()
    (repo / "first_test.py").write_text(_TEST.format(value=2), encoding="utf-8")
    commit_all(repo, "手直し")
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert not whole
    assert _targets(repo, launched[-1]) == ["first_test.py"]


def _reporting_pyfltr(
    monkeypatch: pytest.MonkeyPatch, *, lint: int = 0, failed: tuple[str, ...] = (), short: bool = False
) -> list[list[str]]:
    """実物のpyfltrと同じ形の記録を、渡された出力先へ書く。`short`では、少数の試験を実物のpytestで直接動かす。
    pyfltr: allow-comment(外部制約)
    """
    launched: list[list[str]] = []
    actual = subprocess.run

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if args[0] != "test-pyfltr":
            if any(arg.startswith("--junitxml=") for arg in args):
                launched.append(args)
            return actual(args, check=kwargs.pop("check", False), **kwargs)
        launched.append(args)
        tests = "pytest" not in args[args.index("--disable") + 1].split(",")
        code = int(bool(failed)) if tests else lint
        rows: list[dict[str, Any]] = [{"kind": "header", "commands": ["pytest"] if tests else ["ruff-check"], "run_id": "RUN"}]
        if tests:
            rows += [{"kind": "diagnostic", "command": "pytest", "file": name, "messages": [{"line": 1}]} for name in failed]
            rows.append({"kind": "command", "command": "pytest", "status": "failed" if failed else "succeeded", "rc": code})
        rows.append({"kind": "summary", "exit": code, "completion": "completed"})
        kwargs["stdout"].write("".join(json.dumps(row) + "\n" for row in rows).encode())
        kwargs["stdout"].flush()
        return subprocess.CompletedProcess(args, code)

    which = pyfltr_precommit.shutil.which
    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kw: "test-pyfltr" if name == "pyfltr" else which(name, **kw)
    )
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    monkeypatch.setattr(pyfltr_precommit.short_pytest, "targets_are_short", lambda *_args: short)
    return launched


@pytest.mark.parametrize(
    "case", ["fixed", "amended", "same-head", "whole", "premise", "deleted", "added", "maxfail", "lint", "other-base"]
)
def test_after_only_tests_failed_the_rest_is_not_repeated(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    directory = verification_records.records_dir(repo)
    assert directory is not None
    (directory / "review-static.json").unlink()
    many = tuple(f"n{number}_test.py" for number in range(5))
    with monkeypatch.context() as patch:
        _reporting_pyfltr(patch, lint=int(case == "lint"), failed=many if case == "maxfail" else ("scan_invariant_test.py",))
        if case == "maxfail":
            patch.setattr("_pyfltr_precommit_rerun._maxfail", lambda _root: 5)
        assert pyfltr_precommit.main(["--review-static", base]) == 1
        if case == "maxfail":
            assert not verification_records.needs_review_static(repo, base)
    if case != "same-head":
        (repo / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
    if case == "premise":
        (repo / "pyproject.toml").write_text(
            '[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n# 変更\n', encoding="utf-8"
        )
    elif case == "deleted":
        (repo / "second_test.py").unlink()
    elif case == "added":
        (repo / "src" / "new.py").write_text("x = 1\n", encoding="utf-8")
    if case == "amended":
        run_git(repo, "commit", "--quiet", "--all", "--amend", "--no-edit")
    elif case != "same-head":
        commit_all(repo, "修正")
    if case == "other-base":
        base = git_output(repo, "rev-parse", "HEAD^")
    launched = _reporting_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--review-static", base, *(["--whole"] if case == "whole" else [])]) == 0

    targets = [_targets(repo, argv) for argv in launched]
    if case in {"fixed", "amended"}:
        assert targets == [["src/a.py"], ["scan_invariant_test.py"]]
    elif case == "same-head":
        assert targets == [["scan_invariant_test.py"]]
    else:
        assert [] in targets, "リポジトリ全体の型検査と重複検査を動かす"
        assert "scan_invariant_test.py" in targets[-1]
        if case != "other-base":
            assert "first_test.py" in targets[-1]
    head = git_output(repo, "rev-parse", "HEAD")
    assert verification_records.matching_review_static_bases(repo, head) == [base]
    if case != "other-base":
        narrowed = case in {"fixed", "amended", "same-head"}
        assert verification_records.passed_all_cross_file_tests(repo, head) is not narrowed
    assert not verification_records.review_static_unfinished(repo, head)


@pytest.mark.parametrize("short", [True, False])
def test_failures_that_remain_after_a_fix_stay_in_the_next_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, short: bool
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    directory = verification_records.records_dir(repo)
    assert directory is not None
    (directory / "review-static.json").unlink()
    names = ("first_test.py", "second_test.py", "scan_invariant_test.py")
    for name in names:
        (repo / name).write_text(
            f"import pathlib\n\n\ndef test_it():\n    assert {name!r} not in pathlib.Path('src/a.py').read_text()\n",
            encoding="utf-8",
        )
    first_failure = (repo / "second_test.py").read_text(encoding="utf-8")

    def check(message: str, *, failed: tuple[str, ...] = (), lint: int = 0) -> tuple[int, list[str]]:
        (repo / "src" / "a.py").write_text(f"x = {[message, *failed]}\n", encoding="utf-8")
        commit_all(repo, message)
        with monkeypatch.context() as patch:
            launched = _reporting_pyfltr(patch, lint=lint, failed=failed, short=short)
            return pyfltr_precommit.main(["--review-static", base]), sorted(_targets(repo, launched[-1]))

    assert check("最初の失敗", failed=("scan_invariant_test.py", "first_test.py"))[0] == 1
    assert check("lintの失敗", lint=1) == (1, ["src/a.py"])
    (repo / "second_test.py").write_text(f"{first_failure}\n# 変更\n", encoding="utf-8")
    assert check("新しい失敗", failed=("second_test.py",)) == (1, sorted(names))
    (repo / "second_test.py").write_text(first_failure, encoding="utf-8")
    assert check("残る失敗", failed=("second_test.py",)) == (1, ["second_test.py"])
    assert check("修正") == (0, ["second_test.py"])
    assert not verification_records.needs_review_static(repo, git_output(repo, "rev-parse", "HEAD"))


@pytest.mark.parametrize("broken", ["collection", "maxfail"])
def test_a_short_run_that_did_not_finish_every_test_keeps_the_previous_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    directory = verification_records.records_dir(repo)
    assert directory is not None
    (directory / "review-static.json").unlink()
    with monkeypatch.context() as patch:
        _reporting_pyfltr(patch, failed=("scan_invariant_test.py",))
        assert pyfltr_precommit.main(["--review-static", base]) == 1
    content = (
        "import missing_module\n" if broken == "collection" else _TEST.format(value=0) + "\n\ndef test_other():\n    assert 0\n"
    )
    (repo / "first_test.py").write_text(content, encoding="utf-8")
    commit_all(repo, "誤った修正")
    with monkeypatch.context() as patch:
        if broken == "maxfail":
            patch.setenv("PYTEST_ADDOPTS", "--maxfail=2")
        _reporting_pyfltr(patch, short=True)
        assert pyfltr_precommit.main(["--review-static", base]) == (2 if broken == "collection" else 1)
    (repo / "first_test.py").write_text(_TEST.format(value=1), encoding="utf-8")
    (repo / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
    commit_all(repo, "修正")
    launched = _reporting_pyfltr(monkeypatch, short=True)
    assert pyfltr_precommit.main(["--review-static", base]) == 0
    assert _targets(repo, launched[-1]) == ["scan_invariant_test.py"]


@pytest.mark.parametrize("case", ["fixed", "disabled", "upstream", "no-agent"])
def test_commit_message_format_is_checked_before_the_slow_checks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repo, base = _reviewed_lane(tmp_path, monkeypatch)
    trailers = "Co-Authored-By: Claude <noreply@anthropic.com>"
    message = "fix: 直す\n\n20260101-000000-001.mdの再発を防ぐ。\n"
    if case != "no-agent":
        message += f"\nWI: 20260101-000000-002.md\n{trailers}\n"
    if case == "upstream":
        run_git(repo, "checkout", "--quiet", "develop")
    (repo / "src" / "a.py").write_text("x = 1\n\n", encoding="utf-8")
    run_git(repo, "commit", "--quiet", "--all", "-m", message)
    if case == "upstream":
        run_git(repo, "checkout", "--quiet", "lane")
        run_git(repo, "merge", "--quiet", "--no-edit", "-X", "ours", "develop")
    if case == "disabled":
        run_git(repo, "config", "agent-toolkit.pushFormatCheck", "false")
    launched = _record_pyfltr(monkeypatch)
    capsys.readouterr()

    code = pyfltr_precommit.main(["--review-static", base])

    if case != "fixed":
        assert code == 0
        return
    assert code == 1
    assert not launched
    out = capsys.readouterr().out
    assert git_output(repo, "rev-parse", "HEAD")[:12] in out
    assert "20260101-000000-001.md" in out and "git commit --amend" in out
    fixed = f"fix: 直す\n\n再発を防ぐ。\n\nWI: 20260101-000000-002.md\n{trailers}\n"
    run_git(repo, "commit", "--quiet", "--amend", "-m", fixed)
    assert pyfltr_precommit.main(["--review-static", base]) == 0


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
