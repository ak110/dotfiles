import json
import pathlib
import subprocess
import sys
from typing import Any

import check_file_lines
import pytest
from agent_toolkit._testing.git_repository import git_output, init_repository, run_git

_SKILL = "plugin/skills/sample"


def _budgets(
    repository: pathlib.Path,
    *,
    default: int = 100,
    allowances: dict[str, int] | None = None,
    body_allowances: dict[str, int] | None = None,
) -> None:
    path = repository / check_file_lines.BUDGETS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"default": default, "targets": {}, "allowances": allowances or {}, "body_default": 1000}
    if body_allowances is not None:
        data["body_allowances"] = body_allowances
    path.write_text(json.dumps(data), encoding="utf-8")


def _skill(repository: pathlib.Path, size: int, *, name: str = _SKILL) -> None:
    (repository / name / "references").mkdir(parents=True, exist_ok=True)
    (repository / name / "SKILL.md").write_bytes(b"x" * (size // 2))
    (repository / name / "references" / "detail.md").write_bytes(b"x" * (size - size // 2))


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("file.py", b"x\n" * 1000, 0),
        ("file.py", b"x\n" * 1001, 1),
        ("file.py", b"x\r\n" * 1001, 1),
        ("file.py", b"\0" + b"x\n" * 1001, 0),
        ("日本語 空白.py", b"x\n" * 1001, 1),
        ("notes.md", b"x\n" * 5000, 0),
    ],
)
def test_code_lines_and_markdown_outside_skills(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, content: bytes, expected: int
) -> None:
    repository = init_repository(tmp_path)
    (repository / name).write_bytes(content)
    run_git(repository, "add", "--", name)

    assert check_file_lines.check_repository(repository) == expected
    output = capsys.readouterr()
    assert not output.err
    assert output.out.startswith(f"{name}:1: error: ") == bool(expected)


@pytest.mark.parametrize(
    ("size", "expected", "severity"),
    [(99, 0, None), (100, 0, "warning"), (101, 0, "warning"), (200, 0, "warning"), (201, 1, "error")],
)
def test_skill_total_warns_above_target_and_fails_above_double(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], size: int, expected: int, severity: str | None
) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository)
    _skill(repository, size)
    (repository / _SKILL / "roles").mkdir()
    (repository / _SKILL / "roles" / "other.md").write_bytes(b"x" * 1000)
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository) == expected
    output = capsys.readouterr().out
    assert (f"{_SKILL}/SKILL.md:1: {severity}: スキルの文書量{size}バイト" in output) == bool(severity)
    if severity == "warning":
        assert f"比較元から+{size}バイト" in output
    if severity == "error":
        assert "ファイルを分けずに削除する" in output


@pytest.mark.parametrize(
    ("body", "allowance", "expected", "message"),
    [
        (1000, None, 0, ""),
        (1001, None, 1, "SKILL.md本体1001バイトが上限1000バイト"),
        (1200, 1200, 0, ""),
        (1201, 1200, 1, "SKILL.md本体1201バイトが上限1200バイト"),
        (900, 1200, 1, "本体の許容一覧からこのスキルを外す"),
    ],
)
def test_skill_body_has_its_own_limit(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: int, allowance: int | None, expected: int, message: str
) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository, default=5000, body_allowances={_SKILL: allowance} if allowance else {})
    (repository / _SKILL).mkdir(parents=True)
    (repository / _SKILL / "SKILL.md").write_bytes(b"x" * body)
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository) == expected
    output = capsys.readouterr().out
    assert (message in output) if message else "error" not in output


@pytest.mark.parametrize(
    ("committed", "staged", "size", "expected", "message"),
    [
        (250, 250, 250, 0, "目標100バイト以上（超過150バイト、比較元から+200バイト"),
        (250, 240, 240, 0, "目標100バイト以上（超過140バイト"),
        (250, 260, 250, 1, "許容一覧の"),
        (None, 250, 250, 1, "なしから250バイトへ増やしている"),
        (250, 250, 251, 1, "スキルの文書量251バイト"),
        (250, 250, 190, 1, "許容一覧からこのスキルを外す"),
    ],
)
def test_allowances_only_shrink(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    committed: int | None,
    staged: int,
    size: int,
    expected: int,
    message: str,
) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository, allowances={_SKILL: committed} if committed is not None else {})
    _skill(repository, 50)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "基点")
    _budgets(repository, allowances={_SKILL: staged})
    _skill(repository, size)
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository) == expected
    assert message in capsys.readouterr().out


def test_selected_files_check_only_their_skill_unless_policy_changes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository)
    _skill(repository, 500)
    _skill(repository, 10, name="plugin/skills/small")
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository, [repository / "plugin/skills/small/SKILL.md"]) == 0
    assert check_file_lines.check_repository(repository, [repository / _SKILL / "references/detail.md"]) == 1
    assert check_file_lines.check_repository(repository, [repository / check_file_lines.BUDGETS_PATH]) == 1
    capsys.readouterr()


@pytest.mark.parametrize(
    ("attribute", "expected"),
    [("linguist-generated", 0), ("linguist-vendored", 0), ("-linguist-generated", 1), ("linguist-generated=false", 1)],
)
def test_attributes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], attribute: str, expected: int) -> None:
    repository = init_repository(
        tmp_path, files={".gitattributes": f"generated.py {attribute}\n", "generated.py": "x\n" * 1001}
    )
    run_git(repository, "add", ".")
    assert check_file_lines.check_repository(repository) == expected
    assert capsys.readouterr().out.startswith("generated.py:1:") == bool(expected)


@pytest.mark.parametrize("query", ["rev-parse", "ls-files", "check-attr"])
def test_git_query_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], query: str
) -> None:
    """Gitの各照会失敗は理由・復旧操作を示して終了2になる。"""
    repository = init_repository(tmp_path)
    original = subprocess.run

    def fail_query(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if query in command:
            return subprocess.CompletedProcess(command, 128, b"", b"query failed")
        return original(command, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_query)
    assert check_file_lines.check_repository(repository) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "query failed" in output.err
    assert "次の操作:" in output.err


def test_cli_from_subdirectory(tmp_path: pathlib.Path) -> None:
    repository = init_repository(tmp_path, files={"root.py": "x\n" * 1001})
    run_git(repository, "add", ".")
    directory = repository / "nested"
    directory.mkdir()
    result = subprocess.run(
        [sys.executable, str(pathlib.Path(check_file_lines.__file__).resolve())],
        cwd=directory,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 1
    assert result.stdout.startswith("root.py:1: error: 1001行が上限1000行")
    assert not result.stderr


def test_main_outside_git(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Git作業ツリー外の公開入口は検査失敗として終了2を返す。"""
    monkeypatch.setattr(pathlib.Path, "cwd", lambda: tmp_path)
    assert check_file_lines.main([]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "次の操作:" in output.err


@pytest.mark.parametrize("case", ["unrelated", "skill-changed", "code-worsened", "unknown-base"])
def test_integration_only_exempts_unchanged_overages(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repository = init_repository(tmp_path, files={"known.py": "x\n" * 1001})
    _budgets(repository)
    _skill(repository, 500)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "統合前")
    base = git_output(repository, "rev-parse", "HEAD")
    if case == "skill-changed":
        (repository / _SKILL / "references" / "detail.md").write_bytes(b"y" * 300)
    elif case == "code-worsened":
        (repository / "known.py").write_bytes(b"x\n" * 1002)
    else:
        (repository / "unrelated.md").write_bytes(b"x\n")
    run_git(repository, "add", "-A")
    if case == "unknown-base":
        base = "a" * len(base)
    expected = {"unrelated": 0, "unknown-base": 2}.get(case, 1)
    assert check_file_lines.check_repository(repository, integration_base=base) == expected
    output = capsys.readouterr().out
    if case == "unrelated":
        assert f"{_SKILL}: 統合前から変わらない文書量の上限超過" in output
        assert "known.py: 統合前から変わらない行数上限超過" in output
    elif case == "skill-changed":
        assert f"{_SKILL}/SKILL.md:1: error:" in output
    elif case == "code-worsened":
        assert "known.py:1: error: 1002行" in output


def _commit_budget_change(repository: pathlib.Path, allowance: int | None, size: int) -> str:
    _budgets(repository, allowances={_SKILL: allowance} if allowance is not None else {})
    _skill(repository, size)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "予算を変える")
    return git_output(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("base_allowance", "base_has_budgets", "expected", "message"),
    [
        (250, True, 1, "許容一覧のplugin/skills/sampleを250から260バイトへ増やしている"),
        (270, True, 0, "目標100バイト以上（超過160バイト、比較元から+210バイト"),
        (None, False, 1, "初回に260バイトとしているが、比較元"),
        (260, False, 0, "比較元から増減なし"),
    ],
)
def test_committed_allowance_increase_is_checked_against_ci_base(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    base_allowance: int | None,
    base_has_budgets: bool,
    expected: int,
    message: str,
) -> None:
    repository = init_repository(tmp_path, files={"README.md": "x\n"})
    if base_has_budgets:
        _commit_budget_change(repository, base_allowance, 50)
    else:
        if base_allowance is not None:
            _skill(repository, base_allowance)
        run_git(repository, "add", ".")
        run_git(repository, "commit", "-m", "予算の導入前")
    base = git_output(repository, "rev-parse", "HEAD")
    _commit_budget_change(repository, 260, 260)
    monkeypatch.setattr(pathlib.Path, "cwd", lambda: repository)

    assert check_file_lines.main([]) == 0
    capsys.readouterr()
    monkeypatch.setenv(check_file_lines.BUDGET_BASE_ENV, base)
    assert check_file_lines.main([]) == expected
    assert message in capsys.readouterr().out


def test_unknown_budget_base_fails(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = init_repository(tmp_path, files={"README.md": "x\n"})
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "基点")
    assert check_file_lines.check_repository(repository, budget_base="a" * 40) == 2
    assert "次の操作:" in capsys.readouterr().err


@pytest.mark.parametrize("allowance_left", [True, False])
def test_allowance_for_removed_skill_is_reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], allowance_left: bool
) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository, allowances={_SKILL: 150})
    _skill(repository, 150)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "基点")
    run_git(repository, "rm", "-r", "--quiet", "--", _SKILL)
    if not allowance_left:
        _budgets(repository, allowances={})
        run_git(repository, "add", ".")
    assert check_file_lines.check_repository(repository) == int(allowance_left)
    assert (f"許容一覧の{_SKILL}に対応するスキル" in capsys.readouterr().out) is allowance_left


@pytest.mark.parametrize(
    ("base_declares", "base_value", "base_body", "expected"),
    [(False, None, 1200, 0), (False, None, 8, 1), (True, 1200, 1200, 0), (True, 1100, 1200, 1), (True, None, 1200, 1)],
)
def test_body_allowance_increase_is_checked_once_declared(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    base_declares: bool,
    base_value: int | None,
    base_body: int,
    expected: int,
) -> None:
    """初回（比較元に本体の許容一覧が無い）は比較元の実測まで、宣言後は増額を止める。"""
    repository = init_repository(tmp_path)
    _budgets(repository, default=5000, body_allowances=({_SKILL: base_value} if base_value else {}) if base_declares else None)
    (repository / _SKILL).mkdir(parents=True)
    (repository / _SKILL / "SKILL.md").write_bytes(b"x" * base_body)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "基点")
    _budgets(repository, default=5000, body_allowances={_SKILL: 1200})
    (repository / _SKILL / "SKILL.md").write_bytes(b"x" * 1200)
    run_git(repository, "add", ".")

    assert check_file_lines.check_repository(repository) == expected
    assert ("本体の許容一覧の" in capsys.readouterr().out) == bool(expected)


def test_unchanged_skill_over_target_is_not_warned(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = init_repository(tmp_path)
    _budgets(repository)
    _skill(repository, 150)
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", "基点")

    assert check_file_lines.check_repository(repository) == 0
    output = capsys.readouterr().out
    assert "warning" not in output
    assert "比較元から増減なし" in output
    (repository / _SKILL / "references" / "detail.md").write_bytes(b"x" * 60)
    run_git(repository, "add", ".")
    assert check_file_lines.check_repository(repository) == 0
    assert "比較元から-15バイト" in capsys.readouterr().out
