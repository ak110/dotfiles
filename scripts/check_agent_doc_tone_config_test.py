from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tomllib

import check_agent_doc_tone
import pyfltr.command.targets
import pyfltr.config.config
import pytest
from _scripts_test_helpers import _DENSITY_BODY, _write


def test_project_checks_keep_external_norm_links(tmp_path: pathlib.Path) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    config = pyfltr.config.config.load_config(repository, global_config_path=tmp_path / "absent.toml")
    external = pathlib.Path(".chezmoi-source/dot_gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md")
    assert pyfltr.command.targets.excluded(external, config) is None
    assert pyfltr.command.targets.matches_exclude_patterns(external, config["lychee-exclude"], base_dir=repository) is None
    for command in ("textlint", "colloquial-check"):
        assert pyfltr.command.targets.matches_exclude_patterns(external, config[f"{command}-exclude"], base_dir=repository)


def test_project_checks_include_extensionless_shell_targets(tmp_path: pathlib.Path) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    config = pyfltr.config.config.load_config(repository, global_config_path=tmp_path / "absent.toml")
    bash_paths = [path.relative_to(repository) for path in (repository / "bin").iterdir() if not path.suffix]
    assert bash_paths
    for command in ("shellcheck", "shfmt"):
        candidates = [*bash_paths, pathlib.Path("bin/new-cli"), pathlib.Path("bin/script.py"), pathlib.Path("bin/cli.cmd")]
        globs = [config[f"{command}-targets"], *config[f"{command}-extend-targets"]]
        selected = pyfltr.command.targets.filter_by_globs(candidates, globs)
        selected = [
            path
            for path in selected
            if pyfltr.command.targets.matches_exclude_patterns(path, config[f"{command}-exclude"], base_dir=repository) is None
        ]
        assert set(selected) == {*bash_paths, pathlib.Path("bin/new-cli")}


def test_tone_check_selects_antigravity_documents() -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    config = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["pyfltr"]["custom-commands"]["agent-doc-tone"]["targets"]
    paths = [path.relative_to(repository) for path in (repository / ".chezmoi-source/dot_gemini").rglob("*.md")]
    assert paths
    assert pyfltr.command.targets.filter_by_globs(paths, targets) == paths


def test_version_lint_selects_nested_scripts_and_installers() -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    with (repository / "pyproject.toml").open("rb") as stream:
        config = tomllib.load(stream)
    tone = config["tool"]["pyfltr"]["custom-commands"]["agent-doc-tone"]
    paths = [
        pathlib.Path("scripts/review_eval_materials/session-behavior/harness/trial.py"),
        pathlib.Path("install.sh"),
        pathlib.Path("install.ps1"),
    ]
    assert pyfltr.command.targets.filter_by_globs(paths, tone["targets"]) == paths
    roots = [
        pathlib.Path(value)
        for flag, value in zip(tone["args"], tone["args"][1:], strict=False)
        if flag == "--version-only-root"
    ]
    assert all(any(path.is_relative_to(root) for root in roots) for path in paths)


@pytest.mark.parametrize(
    ("directory", "warned"),
    [
        ("docs", True),
        (".claude/skills/a", True),
        (".chezmoi-source/dot_agents/rules", True),
        (".chezmoi-source/dot_gemini", True),
        ("pytools", False),
    ],
)
def test_original_words_are_warned_only_in_documents_of_this_repository(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    directory: str,
    warned: bool,
) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    with (repository / "pyproject.toml").open("rb") as stream:
        args = tomllib.load(stream)["tool"]["pyfltr"]["custom-commands"]["agent-doc-tone"]["args"]
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path(directory)
    path.mkdir(parents=True)
    document = _write(path, "原本を読む。\n正本を直す。\n受け口を使う。\n再試行は失敗に数えない。\n")

    assert check_agent_doc_tone.main([*args[args.index("scripts/check_agent_doc_tone.py") + 1 :], str(document)]) == 0

    warnings = [line for line in capsys.readouterr().err.splitlines() if ": warning: " in line]
    assert ["「原本」" in "".join(warnings), "「正本」" in "".join(warnings)] == [warned, warned]
    assert ("「に数える」" in "".join(warnings)) is warned
    assert not any("受け口" in line for line in warnings)
    assert all(
        "物の名前" in line and "食い違った時の扱い" in line for line in warnings if "「原本」" in line or "「正本」" in line
    )


def test_project_textlint_runs_current_rules(tmp_path: pathlib.Path) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    config = pyfltr.config.config.load_config(repository, global_config_path=tmp_path / "absent.toml")
    assert "--cache" not in config["textlint-args"]


def test_project_pytest_reports_skip_reasons(tmp_path: pathlib.Path) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    sample = _write(
        tmp_path,
        'import pytest\n\ndef test_sample():\n    pytest.skip("G6 skip evidence")\n',
        name="sample_test.py",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-c",
            str(repository / "pyproject.toml"),
            "--noconftest",
            "-n",
            "0",
            str(sample),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIPPED [1]" in result.stdout
    assert "G6 skip evidence" in result.stdout


_EXAMPLE = "agent-basics/skills/writing-standards/references/tone-examples.md"
_APPLICATION = "agent-toolkit/agent_toolkit/new_module.py"
_HELPER = "agent-toolkit/agent_toolkit/_testing/helper.py"
_CONFIG = "agent-toolkit/config.json"
_DENSITY = "agent-toolkit/skills/sample/roles/density.md"
_REPEATED = "agent-toolkit/skills/sample/roles/repeated.md"


@pytest.mark.parametrize(
    ("inputs", "expected_rc", "expected"),
    [
        pytest.param(
            {
                _EXAMPLE: "```text\n例文: 正本を読む。\n```\n",
                _APPLICATION: '# 失効が効く。\nprint("足すものがない")\n',
                _HELPER: '# agent-doc-tone: test-data\nsample = "既定の値を照合する。"\nraise RuntimeError("正本を読めない")\n',
            },
            1,
            {_EXAMPLE: ["正本"], _APPLICATION: ["失効が効く", "足すものがない"], _HELPER: ["正本"]},
            id="violations",
        ),
        pytest.param(
            {
                _EXAMPLE: "```text\n例文: 記録した値を読む。\n```\n",
                _APPLICATION: 'from pathlib import Path\npath = Path("正本.md")\nprint("是正本文")\n',
                _CONFIG: '{"input_path": "正本.md"}',
            },
            0,
            {},
            id="compliant",
        ),
        pytest.param(
            {
                _APPLICATION: "# 入力の受け口を記録する。\nprint(1)\n",
                _REPEATED: "APIの受け口を確認しない。" * 20,
                _DENSITY: _DENSITY_BODY,
            },
            0,
            {
                _APPLICATION: ["警告: 「受け口」"],
                _REPEATED: ["警告: 「受け口」", "警告: 否定形終端率"],
                _DENSITY: ["警告: 否定形終端率 26.1%", "「値は書かない。」", "警告: 「当該」の出現率 8.7%"],
            },
            id="warnings",
        ),
        pytest.param({_CONFIG: '{"正本":\n'}, 2, {_CONFIG: ["入力の構文を読み取れない"]}, id="parse-error"),
        pytest.param({_APPLICATION: b"\xff"}, 2, {_APPLICATION: ["入力を読み取れない"]}, id="read-error"),
    ],
)
@pytest.mark.timeout(180)
def test_registered_pyfltr_check_reaches_examples_and_code(
    tmp_path: pathlib.Path, inputs: dict[str, str | bytes], expected_rc: int, expected: dict[str, list[str]]
) -> None:
    repository = pathlib.Path(__file__).resolve().parents[1]
    settings = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pyfltr"]
    command = settings["custom-commands"]["agent-doc-tone"]
    arguments_for_check = [
        str(repository / "scripts/check_agent_doc_tone.py"),
        "--term-root",
        str(tmp_path / "agent-toolkit"),
        "--term-root",
        str(tmp_path / "agent-basics"),
    ]
    config = (
        "[tool.pyfltr]\nagent-doc-tone-subproject-aware = false\n"
        f"extend-exclude = {json.dumps(settings['extend-exclude'])}\n"
        "[tool.pyfltr.custom-commands.agent-doc-tone]\ntype = 'linter'\n"
        f"path = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps(arguments_for_check)}\n"
        f"targets = {json.dumps(command['targets'])}\n"
        f"error-pattern = {json.dumps(command['error-pattern'])}\n"
    )
    (tmp_path / "pyproject.toml").write_text(config, encoding="utf-8")
    for name, body in inputs.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    arguments = [
        sys.executable,
        "-m",
        "pyfltr",
        "run",
        "--commands=agent-doc-tone",
        "--no-fix",
        "--no-cache",
        "--output-format=jsonl",
        "--work-dir",
        str(tmp_path),
        *(str(tmp_path / name) for name in inputs),
    ]
    result = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    assert result.returncode == int(expected_rc != 0), result.stdout + result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(record.get("rc") == expected_rc for record in records), records
    diagnostics = {
        pathlib.Path(record["file"]).name: record["messages"] for record in records if record["kind"] == "diagnostic"
    }
    assert diagnostics.keys() == {pathlib.Path(name).name for name in expected}
    for name, terms in expected.items():
        messages = diagnostics[pathlib.Path(name).name]
        for term in terms:
            assert any(term in message["msg"] for message in messages), (name, term, messages)
        for message in messages:
            assert message["severity"] == ("error" if expected_rc else "warning"), message
        if name in {_REPEATED, _DENSITY}:
            lines = [
                message["line"]
                for message in messages
                if "否定形で終わる文: " in message["msg"] or "数えた「当該」: " in message["msg"]
            ]
            assert lines == ([1] * 20 if name == _REPEATED else [7, 7, 7, 9, 10, 10, 11, 11])
        elif name in {_CONFIG, _APPLICATION} and expected_rc != 1:
            assert messages[0]["line"] == (2 if name == _CONFIG else 1)
