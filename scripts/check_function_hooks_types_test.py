"""型検査の全件選択と失敗終了を検証する。"""

import json
import pathlib
import subprocess

import check_function_hooks_types
import pytest


@pytest.mark.parametrize("cli", [False, True])
def test_explicit_types_priority(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, cli: bool) -> None:
    environment = tmp_path / "environment.d.ts"
    argument = tmp_path / "argument.d.ts"
    for path in (environment, argument):
        path.write_text("export {};", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FUNCTION_HOOKS_TYPES", str(environment))
    monkeypatch.setattr("sys.argv", ["check", *(["--types", str(argument)] if cli else [])])

    def bundled() -> tuple[list[pathlib.Path], str]:
        pytest.fail("明示指定で自動探索が呼ばれた")

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        config = json.loads(pathlib.Path(command[6]).read_text(encoding="utf-8"))
        assert config["files"] == [str(argument if cli else environment)]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(check_function_hooks_types, "_bundled_types", bundled)
    monkeypatch.setattr(check_function_hooks_types, "_claude_version", lambda: None)
    monkeypatch.setattr(check_function_hooks_types, "run_subprocess", run)
    assert check_function_hooks_types.main() == 0


@pytest.mark.parametrize("error", [PermissionError("read denied"), UnicodeError("invalid UTF-8")])
def test_unreadable_bundled_types_have_actionable_diagnostic(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    """読取失敗はトレースバックにせず、指定方法を案内して失敗する。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    monkeypatch.setattr("sys.argv", ["check"])

    def bundled() -> tuple[list[pathlib.Path], str]:
        raise error

    monkeypatch.setattr(check_function_hooks_types, "_bundled_types", bundled)
    assert check_function_hooks_types.main() == 2
    diagnostic = capsys.readouterr().err
    assert str(error) in diagnostic
    assert "--types" in diagnostic and "FUNCTION_HOOKS_TYPES" in diagnostic


@pytest.mark.parametrize("header_version", ["2.1.312", "2.1.310"])
@pytest.mark.parametrize("host_directory", ["", "claude-23456"])
@pytest.mark.parametrize("status", [0, 1])
def test_bundled_types_match_version_and_deduplicate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    header_version: str,
    host_directory: str,
    status: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    monkeypatch.setattr("sys.argv", ["check"])
    monkeypatch.setattr(check_function_hooks_types.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(check_function_hooks_types.shutil, "which", lambda name: name)
    source = tmp_path / "agent-toolkit/hooks/example.ts"
    source.parent.mkdir(parents=True)
    source.write_text("export {};", encoding="utf-8")
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command == ["claude", "--version"]:
            return subprocess.CompletedProcess(command, 0, "2.1.312 (Claude Code)", "")
        assert header_version == "2.1.312"
        assert command[:5] == ["npx", "--yes", "-p", "typescript@5.9.3", "tsc"]
        config = json.loads(pathlib.Path(command[6]).read_text(encoding="utf-8"))
        definition = tmp_path / host_directory / "bundled-skills/2.1.312/first/plugin-authoring/types/claude-code.d.ts"
        assert config["files"] == [str(definition), str(source)]
        return subprocess.CompletedProcess(command, status, "compiler output", "")

    monkeypatch.setattr(check_function_hooks_types, "run_subprocess", run)
    for version in ("2.1.310", "2.1.312"):
        for session in ("first", "second"):
            path = tmp_path / host_directory / "bundled-skills" / version / session / "plugin-authoring/types/claude-code.d.ts"
            path.parent.mkdir(parents=True)
            path.write_text(f"// Written by Claude Code {header_version}.\n", encoding="utf-8")
    assert check_function_hooks_types.main() == (status if header_version == "2.1.312" else 2)
    captured = capsys.readouterr()
    assert calls[0] == ["claude", "--version"]
    if header_version == "2.1.312":
        assert len(calls) == 2
        assert captured.out == (
            "一時領域の同梱型: 2.1.312、PATH上のClaude Code: 2.1.312\n"
            f"{check_function_hooks_types.MATCH_LABEL}2.1.312\ncompiler output"
        )
    else:
        assert len(calls) == 1
        assert "対象バージョン: 2.1.312" in captured.err


@pytest.mark.parametrize("status", [0, 2])
@pytest.mark.parametrize("explicit", [False, True])
def test_checks_all_modules_and_propagates_status(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status: int, explicit: bool
) -> None:
    hooks = tmp_path / "agent-toolkit/hooks"
    hooks.mkdir(parents=True)
    for name in ("old.ts", "new.tsx", "new.test.tsx"):
        (hooks / name).write_text("export {};", encoding="utf-8")
    definition = tmp_path / "types/claude-code.d.ts"
    definition.parent.mkdir()
    definition.write_text("declare module 'claude-code' {}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    monkeypatch.setattr("sys.argv", ["check", *(["--types", str(definition)] if explicit else [])])
    monkeypatch.setenv("NPM_CONFIG_MINIMUM_RELEASE_AGE", "1440")
    monkeypatch.setenv("npm_config_minimum_release_age", "1440")
    monkeypatch.setenv("npm_config_min_release_age", "1")
    settings: list[pathlib.Path] = []

    def run(command: list[str], *, env: dict[str, str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert not {key for key in env if key.upper() == "NPM_CONFIG_MINIMUM_RELEASE_AGE"}
        assert env["npm_config_min_release_age"] == "1"
        assert pathlib.Path(command[0]).name in {"npx", "npx.cmd"}
        assert command[1:5] == ["--yes", "-p", "typescript@5.9.3", "tsc"]
        setting = pathlib.Path(command[6])
        settings.append(setting)
        config = json.loads(setting.read_text(encoding="utf-8"))
        assert set(config["files"]) == {str(definition), *(str(path) for path in hooks.iterdir())}
        assert config["compilerOptions"]["allowImportingTsExtensions"]
        assert config["compilerOptions"]["strict"] is True
        assert config["compilerOptions"]["skipLibCheck"] is False
        return subprocess.CompletedProcess(command, status, "", "")

    monkeypatch.setattr(check_function_hooks_types, "_claude_version", lambda: None)
    monkeypatch.setattr(check_function_hooks_types, "run_subprocess", run)
    assert check_function_hooks_types.main() == status
    assert all(not path.exists() for path in settings)


@pytest.mark.parametrize(
    ("version", "expected", "warning"),
    [("2.1.310", "2.1.310", True), ("2.1.312", "2.1.312", False), (None, "バージョン不明", True)],
)
def test_explicit_types_report_version_without_changing_compiler_status(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str | None,
    expected: str,
    warning: bool,
) -> None:
    definition = tmp_path / "claude-code.d.ts"
    definition.write_text(f"// Written by Claude Code {version}.\n" if version else "export {};", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["check", "--types", str(definition)])
    monkeypatch.setattr(check_function_hooks_types, "_claude_version", lambda: "2.1.312")
    monkeypatch.setattr(
        check_function_hooks_types, "run_subprocess", lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, "", "")
    )
    assert check_function_hooks_types.main() == 1
    captured = capsys.readouterr()
    assert f"明示した型: {expected}" in captured.out
    assert "PATH上のClaude Code: 2.1.312" in captured.out
    assert ("警告" in captured.err) is warning
    if warning:
        assert "結果は暫定である" in captured.err
        assert "--types" in captured.err


@pytest.mark.parametrize(("version", "warning"), [("2.1.310", True), ("2.1.312", False)])
def test_worktree_types_take_priority_and_report_whether_they_match_claude(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str,
    warning: bool,
) -> None:
    """worktree内の旧い生成型が同梱型より優先される時も、使った型の版を示し、異なれば暫定と警告する。  pyfltr: allow-comment"""
    definition = tmp_path / "agent-toolkit/.claude-plugin/types/claude-code.d.ts"
    definition.parent.mkdir(parents=True)
    definition.write_text(f"// Written by Claude Code {version}.\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    monkeypatch.setattr("sys.argv", ["check"])
    monkeypatch.setattr(check_function_hooks_types, "_claude_version", lambda: "2.1.312")
    monkeypatch.setattr(
        check_function_hooks_types, "_bundled_types", lambda: pytest.fail("worktree内の型があるのに同梱型を探した")
    )
    monkeypatch.setattr(
        check_function_hooks_types, "run_subprocess", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", "")
    )
    assert check_function_hooks_types.main() == 0
    captured = capsys.readouterr()
    assert f"worktree内の生成型: {version}、PATH上のClaude Code: 2.1.312" in captured.out
    assert ("結果は暫定である" in captured.err) is warning
    assert (check_function_hooks_types.MATCH_LABEL in captured.out) is not warning


@pytest.mark.parametrize(
    ("headers", "match"),
    [(["2.1.312", "2.1.310"], False), (["2.1.312", None], False), (["2.1.312", "2.1.312"], True)],
    ids=["mixed-old", "mixed-unknown", "all-current"],
)
def test_every_used_type_must_match_claude_for_a_formal_success(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], headers: list, match: bool
) -> None:
    """同版と旧版・版不明の型が混在すれば、tscの終了値を保ったまま一致を出さずに暫定と警告する。  pyfltr: allow-comment"""
    directory = tmp_path / "agent-toolkit/.claude-plugin/types"
    directory.mkdir(parents=True)
    for name, header in zip(("a.d.ts", "b.d.ts"), headers, strict=True):
        (directory / name).write_text(f"// Written by Claude Code {header}.\n" if header else "export {};", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    monkeypatch.setattr("sys.argv", ["check"])
    monkeypatch.setattr(check_function_hooks_types, "_claude_version", lambda: "2.1.312")
    monkeypatch.setattr(
        check_function_hooks_types, "run_subprocess", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", "")
    )
    assert check_function_hooks_types.main() == 0
    captured = capsys.readouterr()
    assert (check_function_hooks_types.MATCH_LABEL in captured.out) is match
    assert ("結果は暫定である" in captured.err) is not match


def _write_bundled(root: pathlib.Path, version: str, header: str | None = None, base: str = "claude-1000") -> pathlib.Path:
    path = root / base / "bundled-skills" / version / "session/plugin-authoring/types/claude-code.d.ts"
    path.parent.mkdir(parents=True)
    path.write_text(f"// Written by Claude Code {header or version}.\n", encoding="utf-8")
    return path


def _missing_types_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    running: str | None,
    version: str = "2.1.312",
    argv: tuple[str, ...] = (),
) -> str:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FUNCTION_HOOKS_TYPES", raising=False)
    if running is None:
        monkeypatch.delenv("AI_AGENT", raising=False)
    else:
        monkeypatch.setenv("AI_AGENT", running)
    monkeypatch.setattr(check_function_hooks_types.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(check_function_hooks_types, "_bundled_types", lambda: ([], version))
    monkeypatch.setattr("sys.argv", ["check", *argv])
    assert check_function_hooks_types.main() == 2
    error = capsys.readouterr().err
    assert "開発担当へ報告" in error
    return error


def test_missing_explicit_types_names_the_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.d.ts"
    error = _missing_types_error(tmp_path, monkeypatch, capsys, running=None, argv=("--types", str(missing)))
    assert f"明示した型が見つからない: {missing}" in error
    assert "plugin-authoring" not in error


def test_missing_types_in_the_same_version_session_guides_skill_without_explicit_types(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_bundled(tmp_path, "2.1.310")
    error = _missing_types_error(tmp_path, monkeypatch, capsys, running="claude-code_2-1-312_agent")
    assert "対象バージョン: 2.1.312" in error
    assert "ツールSkillでplugin-authoringを起動" in error and "型の指定は不要" in error
    assert "FUNCTION_HOOKS_TYPES" not in error and "2.1.310" not in error


def test_missing_types_in_another_version_session_lists_matching_other_types_newest_first(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = {version: _write_bundled(tmp_path, version) for version in ("2.1.9", "2.1.310", "2.1.311", "2.1.299")}
    _write_bundled(tmp_path, "2.1.400", header="2.1.311", base="claude-2000")
    error = _missing_types_error(tmp_path, monkeypatch, capsys, running="claude-code_2-1-311_agent")
    assert "実行中のClaude Codeが2.1.311のため" in error
    assert "PATH上のclaude（2.1.312）で新しく起動したClaude Codeの担当" in error
    assert "FUNCTION_HOOKS_TYPES=<下のパス> uv run --frozen pyfltr run --commands=function-hooks-types" in error
    assert "--types <下のパス>" in error
    listed = [line.strip() for line in error.splitlines() if line.startswith("  ")]
    assert listed == [f"{version}: {paths[version]}" for version in ("2.1.311", "2.1.310", "2.1.299")]


def test_missing_types_outside_claude_code_without_other_types_points_to_a_claude_session(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = _missing_types_error(tmp_path, monkeypatch, capsys, running=None)
    assert "Claude Codeの外（Codexなど）で実行している" in error
    assert "一時領域に別バージョンの型も無いため、(1)を取る" in error


def test_missing_types_without_claude_on_path_guides_both_entrypoints(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    version = "取得不能（PATH上のclaude --versionを確認）"
    error = _missing_types_error(tmp_path, monkeypatch, capsys, running="claude-code_2-1-312_agent", version=version)
    assert f"対象バージョンを決められない（{version}）" in error
    assert "FUNCTION_HOOKS_TYPES=" in error and "--types" in error


def test_compiler_start_failure_guides_preparation_and_report(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """コンパイラー起動失敗は準備の確認と解消不能時の報告先を示して非0で終了する。"""
    definition = tmp_path / "claude-code.d.ts"
    definition.write_text("export {};", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["check", "--types", str(definition)])
    monkeypatch.setattr(check_function_hooks_types, "run_subprocess", lambda *_a, **_k: None)
    assert check_function_hooks_types.main() == 2
    error = capsys.readouterr().err
    assert "Node.js・npm" in error and "開発担当へ報告" in error
