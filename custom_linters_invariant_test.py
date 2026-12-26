from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path, PurePosixPath

import pyfltr.command.targets
import pyfltr.config.config
import pytest

from scripts.verification_scan_rules import scan_files

REPO_ROOT = Path(__file__).resolve().parent


def test_custom_linter_paths_and_filename_contracts() -> None:
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    commands = config["tool"]["pyfltr"]["custom-commands"]

    expected = {
        "check-cmd-encoding": False,
        "check-templates": True,
        "require-ps1-bom": True,
        "powershell-analyzer": True,
        "claude-plugin-validate": True,
        "agent-doc-tone": True,
    }
    for name, pass_filenames in expected.items():
        definition = commands[name]
        assert definition["type"] == "linter"
        assert definition.get("pass-filenames", True) is pass_filenames
        executable = definition["path"]
        if executable.startswith("scripts/"):
            path = REPO_ROOT / executable
            assert path.is_file()
            assert os.access(path, os.X_OK)


def test_custom_commands_declare_fast() -> None:

    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    commands = config["tool"]["pyfltr"]["custom-commands"]

    undecided = sorted(name for name, definition in commands.items() if not isinstance(definition.get("fast"), bool))
    assert not undecided, (
        f"pyproject.tomlのカスタムコマンド{undecided}が`fast`を真偽値で明示していない。"
        "変更したファイルだけで判定でき数秒以内で終わるチェックは`fast = true`とし、コミット時のpre-commitで実行する。"
        "全体を走査するチェックや、途中のコミットを止めてはならない事情があるチェックは`fast = false`とし、"
        "その理由をコメントに書く。"
    )


def test_custom_commands_run_from_repository_root() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    commands = pyproject["tool"]["pyfltr"]["custom-commands"]
    config = pyfltr.config.config.load_config(config_dir=REPO_ROOT)
    assert commands
    split = [name for name in commands if config.values[f"{name}-subproject-aware"] is not False]
    assert not split, f"[tool.pyfltr]で各コマンドの<name>-subproject-aware = falseを指定する: {split}"


def test_custom_command_error_patterns_capture_severity() -> None:
    # JSONL・SARIF・GitHub Actionsの注釈は重大度の無い診断を各自の省略時の値で分類するため、終了コードに影響しない警告
    # と失敗の原因を本文の文言でしか区別できなくなる。 pyfltr: allow-comment(外部制約)
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    commands = config["tool"]["pyfltr"]["custom-commands"]

    missing = sorted(
        name
        for name, definition in commands.items()
        if "error-pattern" in definition and "severity" not in re.compile(definition["error-pattern"]).groupindex
    )
    assert not missing, (
        f"pyproject.tomlのカスタムコマンド{missing}の`error-pattern`が名前付きグループ`severity`を持たない。"
        "検査器の診断の各行へpyfltrが解釈する重大度の語（`error`・`warning`・`info`など）を含めて出力し、"
        "`error-pattern`の`(?P<severity>...)`で取り出す。"
    )


# pyfltrはtargetsとパスの一致をpathlib.Path.matchで判定して`**`を任意階層として扱わず、サブプロジェクト配下を別設定で実
# 行し、シンボリックリンク越しに同一実体へ到達する2つのパスのうち片方だけを残す。 pyfltr: allow-comment(外部制約)
AGENT_DOC_TONE_SHAPES = (
    "AGENTS.md",
    "agent-toolkit/skills/*/roles/*.parent.md",
    "agent-toolkit/skills/*/SKILL.md",
    "agent-toolkit/skills/*/references/*.md",
    ".chezmoi-source/dot_claude/docs/*.md",
    ".chezmoi-source/dot_claude/skills/*/SKILL.md",
    ".chezmoi-source/dot_claude/skills/*/references/*.md",
    ".claude/skills/*/SKILL.md",
    ".claude/skills/*/references/*.md",
    "agent-toolkit/*_test.py",
    "agent-toolkit/skills/*_test.py",
    "agent-toolkit/skills/*/references/*_test.py",
    "agent-toolkit/hooks/*_test.py",
)


def _agent_doc_tone_representatives() -> list[str]:
    scanned = [*scan_files(__file__, "root"), *scan_files(__file__)]
    tracked = [path.relative_to(REPO_ROOT).as_posix() for path in scanned]
    representatives = []
    for shape in AGENT_DOC_TONE_SHAPES:
        depth = len(PurePosixPath(shape).parts)
        matches = [path for path in tracked if len(PurePosixPath(path).parts) == depth and PurePosixPath(path).match(shape)]
        assert matches, f"形に合う追跡ファイルが無い: {shape}"
        representatives.append(matches[0])
    return representatives


@pytest.mark.cpu_limit(
    5.75, reason="実効pyfltr設定から全追跡ファイルの対象展開とシンボリックリンク解決を確認する境界が必要（Linux CI CPU2.642秒）"
)
def test_agent_doc_tone_covers_every_population_root() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    globs = pyproject["tool"]["pyfltr"]["custom-commands"]["agent-doc-tone"]["targets"]
    config = pyfltr.config.config.load_config(config_dir=REPO_ROOT)

    relatives = _agent_doc_tone_representatives()
    representatives = [Path(relative) for relative in relatives]
    all_files = pyfltr.command.targets.expand_all_files(representatives, config=config, start_cwd=REPO_ROOT)
    reached = {(REPO_ROOT / path).resolve() for path in pyfltr.command.targets.filter_by_globs(all_files, globs)}

    for relative in relatives:
        path = REPO_ROOT / relative
        assert path.is_file(), relative
        assert path.resolve() in reached, relative
