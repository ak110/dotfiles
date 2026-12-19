# agent-doc-tone: test-data

import json
import pathlib
import subprocess
import sys

import pytest

pytestmark = pytest.mark.usefixtures("share_package_caches")

_PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[3]
_REPOSITORY_MARKDOWN = _PROJECT_ROOT / "agent-basics/skills/writing-standards/references/textlint-violations.md"
_REPOSITORY_PYTHON = pathlib.Path(__file__).resolve()


def _commands_for(target: pathlib.Path) -> list[str]:
    return ["textlint", "colloquial-check", "writing-check-dash"] if target.suffix == ".md" else ["colloquial-check"]


def _is_completed(result: dict[str, object], commands: list[str], *, target_count: int = 1) -> bool:
    completed_commands = result["completed_commands"]
    assert isinstance(completed_commands, list)
    return (
        result["completion"] == "completed"
        and result["files_reached"] == target_count
        and all(command in completed_commands for command in commands)
        and not result["incomplete_commands"]
        and not result.get("missing_targets")
        and not result.get("fully_excluded_files")
    )


def _external_markdown(tmp_path: pathlib.Path) -> pathlib.Path:
    target = tmp_path / "external-target.md"
    target.write_text("# 外部対象\n\n検査対象の文書である。\n", encoding="utf-8")
    return target


@pytest.mark.parametrize(("allow_external_paths", "expected"), [(True, True), (False, False)])
@pytest.mark.timeout(20)
def test_cli_summary_alone_decides_completion(tmp_path: pathlib.Path, allow_external_paths: bool, expected: bool) -> None:
    targets = [_external_markdown(tmp_path), _REPOSITORY_PYTHON]
    commands = ["textlint", "colloquial-check", "writing-check-dash"]
    command = [
        sys.executable,
        "-m",
        "pyfltr",
        "run",
        f"--commands={','.join(commands)}",
        "--enable=colloquial-check",
        "--no-exclude",
        "--no-fix",
        "--output-format=jsonl",
        "--work-dir",
        str(_PROJECT_ROOT),
        *(["--allow-external-paths"] if allow_external_paths else []),
        *(str(target) for target in targets),
    ]
    process = subprocess.run(command, check=False, capture_output=True, text=True, encoding="utf-8", cwd=_PROJECT_ROOT)

    summary = json.loads(process.stdout.splitlines()[-1])

    assert summary["kind"] == "summary", process.stdout
    assert _is_completed(summary, commands, target_count=len(targets)) is expected
