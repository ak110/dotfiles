import dataclasses
import hashlib
import importlib.metadata
import json
import os
import pathlib
import shlex
import sys
import tomllib
import typing

import _pyfltr_precommit_selection as selection
from agent_toolkit._common import json_lines
from agent_toolkit._git import command as git_command

PREVIOUS_RECORD_ENV = "AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD"
INPUTS_LINE = "統合の検証: 入力の同定値 "
LINT_REUSED_LINE = "統合の検証: 前回のlintを使う: "
MARKED_STAGE_LINE = "統合の検証: 印付きの試験の段へ進む"
DIRECT_FAILURES_LINE = "レビュー前チェック: 直接実行したpytestで失敗した試験 "
_TEST_PREMISE_NAMES = frozenset({"pyproject.toml", "uv.lock", "conftest.py", ".python-version"})
_TEST_PREMISE_PATHS = frozenset(
    {
        "agent-toolkit/agent_toolkit/_testing/pytest_plugin.py",
        "agent-toolkit/agent_toolkit/_testing/screen_test_selection.py",
        "agent-toolkit/agent_toolkit/_testing/shared_fixtures.py",
        "agent-toolkit/agent_toolkit/_testing/browser_evidence.py",
    }
)


def inputs_identity() -> str:
    from pyfltr.config.model import default_global_config_path  # noqa: PLC0415

    digest = hashlib.sha256()
    config = default_global_config_path()
    try:
        content = config.read_bytes()
    except FileNotFoundError:
        content = b"absent"
    for value in (str(config).encode(), content, importlib.metadata.version("pyfltr2").encode(), sys.version.encode()):
        digest.update(hashlib.sha256(value).digest())
    return "sha256:" + digest.hexdigest()


@dataclasses.dataclass(frozen=True)
class Narrowed:
    targets: list[str]
    marked: bool
    head: str


def narrowed_tests(root: pathlib.Path, previous: str | None, *, label: str, rewritten_head: bool = False) -> Narrowed | None:
    if not previous:
        return None
    try:
        record = json.loads(pathlib.Path(previous).read_text(encoding="utf-8"))
        head = record["git_head"]
        output = pathlib.Path(record["stdout_path"]).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, KeyError, TypeError) as error:
        return _full_run(label, f"前回の実行記録を読めない（{error}）")
    if not isinstance(head, str) or not head:
        return _full_run(label, "前回の実行記録にHEADが無い")
    failed, detail = _previous_failures(root, output)
    marked = MARKED_STAGE_LINE in json_lines.split_lines(output)
    if failed is None:
        return _full_run(label, detail)
    ancestor = git_command.run(
        ["merge-base", "--is-ancestor", head, "HEAD"], root, capture_output=True, timeout=selection.QUERY_TIMEOUT_SECONDS
    )
    if ancestor.returncode != 0 and not rewritten_head:
        return _full_run(label, f"前回のHEAD（{head}）が今のHEADの祖先でない")
    names = [
        os.fsdecode(name)
        for name in git_command.run(
            ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", head, "HEAD", "--"],
            root,
            capture_output=True,
            check=True,
            timeout=selection.QUERY_TIMEOUT_SECONDS,
        ).stdout.split(b"\0")
        if name
    ]
    if premises := [
        name for name in names if pathlib.PurePosixPath(name).name in _TEST_PREMISE_NAMES or name in _TEST_PREMISE_PATHS
    ]:
        return _full_run(label, f"前回から試験の前提ファイルが変わった（{', '.join(premises)}）")
    changed = [str(root / name) for name in names if name.endswith("_test.py") and (root / name).is_file()]
    targets = sorted({*failed, *changed})
    print(
        f"{label}: 前回の失敗した実行（{previous}、pyfltrのrun_id {detail}）から再実行を絞る: "
        f"前回の失敗{len(failed)}件と前回から変わった試験{len(changed)}件の計{len(targets)}ファイルを実行する"
    )
    return Narrowed(targets, marked, head)


def failed_only_in_tests(root: pathlib.Path, log: pathlib.Path) -> bool:
    return _previous_failures(root, log.read_text(encoding="utf-8", errors="replace"))[0] is not None


def note_direct_failures(root: pathlib.Path, log: pathlib.Path, code: int, failed_files: list[str | None]) -> None:
    limit = _maxfail(root)
    if code != 1 or not failed_files or None in failed_files or (limit is not None and len(failed_files) >= limit):
        return
    with log.open("a", encoding="utf-8") as stream:
        stream.write(
            f"{DIRECT_FAILURES_LINE}{json.dumps(sorted({name for name in failed_files if name}), ensure_ascii=False)}\n"
        )


def previous_head() -> str:
    return json.loads(pathlib.Path(os.environ[PREVIOUS_RECORD_ENV]).read_text(encoding="utf-8"))["git_head"]


def _full_run(label: str, reason: str) -> None:
    print(f"{label}: 前回の実行から再実行を絞らず、全体を実行する: {reason}")


def head(root: pathlib.Path) -> str:
    return (
        git_command.run(["rev-parse", "HEAD"], root, capture_output=True, check=True, timeout=selection.QUERY_TIMEOUT_SECONDS)
        .stdout.strip()
        .decode("ascii")
    )


class _PyfltrRun(typing.TypedDict):
    header: dict[str, typing.Any]
    commands: list[dict[str, typing.Any]]
    diagnostics: list[dict[str, typing.Any]]
    summary: dict[str, typing.Any] | None


def _previous_failures(root: pathlib.Path, output: str) -> tuple[set[str] | None, str]:
    lines = json_lines.split_lines(output)
    identity = next((line[len(INPUTS_LINE) :] for line in lines if line.startswith(INPUTS_LINE)), None)
    if identity != inputs_identity():
        return None, "HEADの外の入力（pyfltrの全体設定の内容、pyfltrかPythonのバージョン）が前回と同じと照合できない"
    if direct := [line for line in lines if line.startswith(DIRECT_FAILURES_LINE)]:
        names = json.loads(direct[-1].removeprefix(DIRECT_FAILURES_LINE))
        return {str(root / name) for name in names if (root / name).is_file()}, "なし（pytestの直接実行）"
    runs: list[_PyfltrRun] = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "header":
            runs.append({"header": item, "commands": [], "diagnostics": [], "summary": None})
        elif runs and item.get("kind") in {"command", "diagnostic"}:
            (runs[-1]["commands"] if item["kind"] == "command" else runs[-1]["diagnostics"]).append(item)
        elif runs and item.get("kind") == "summary":
            runs[-1]["summary"] = item
    tests_from = next((index for index, run in enumerate(runs) if run["header"].get("commands") == ["pytest"]), len(runs))
    lints, tests = runs[:tests_from], runs[tests_from:]
    pytest_run = tests[-1] if tests else None
    reused = any(line.startswith(LINT_REUSED_LINE) for line in lines)
    if (
        not (lints or reused)
        or pytest_run is None
        or any("pytest" in lint["header"].get("commands", []) for lint in lints)
        or any(run["header"].get("commands") != ["pytest"] for run in tests)
        or len(tests) > (2 if MARKED_STAGE_LINE in lines else 1)
    ):
        return None, "前回の出力がlintの実行とpytestの実行で終わっていない"
    if any(not lint["summary"] or lint["summary"].get("exit") != 0 for lint in lints):
        return None, "前回のlintが成功していない"
    if any(not run["summary"] or run["summary"].get("exit") != 0 for run in tests[:-1]):
        return None, "印付きの試験の段の前のpytestが成功していない"
    summary = pytest_run["summary"] or {}
    command = next(
        (item for item in pytest_run["commands"] if item.get("command") == "pytest" and item.get("status") != "running"), None
    )
    if (
        summary.get("exit") in {None, 0}
        or summary.get("completion") != "completed"
        or command is None
        or command.get("status") != "failed"
        or command.get("rc") != 1
    ):
        return None, "前回のpytestが試験の失敗だけで完了していない（時間切れ・収集の失敗・異常終了を含む）"
    if "diagnostics_total" in (command.get("truncated") or {}):
        return None, "前回の失敗の一覧が切り詰められている"
    diagnostics = [item for item in pytest_run["diagnostics"] if item.get("command") == "pytest"]
    files = {item.get("file") for item in diagnostics}
    if not files or not all(isinstance(name, str) and name.endswith("_test.py") for name in files):
        return None, "前回の失敗した試験ファイルを取り出せない"
    # 打ち切りで実行されなかった試験は失敗にも差分にも現れないため、上限に達した実行からは絞らない。
    # pyfltr: allow-comment(判断の理由)
    limit = _maxfail(root)
    failures = sum(len(item.get("messages") or [None]) for item in diagnostics)
    if limit is not None and failures >= limit:
        return None, f"前回のpytestが失敗{failures}件で--maxfail={limit}の打ち切りに達した可能性がある"
    failed = {
        str(path if (path := pathlib.Path(name)).is_absolute() else root / path) for name in files if isinstance(name, str)
    }
    return {path for path in failed if pathlib.Path(path).is_file()}, str(pytest_run["header"].get("run_id", "不明"))


def _maxfail(root: pathlib.Path) -> int | None:
    try:
        with (root / "pyproject.toml").open("rb") as stream:
            options = tomllib.load(stream).get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts", [])
    except OSError, tomllib.TOMLDecodeError:
        options = []
    tokens = [*(shlex.split(options) if isinstance(options, str) else map(str, options))]
    tokens += shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
    limit: int | None = None
    for index, token in enumerate(tokens):
        if token in {"-x", "--exitfirst"}:
            limit = 1
        elif token.startswith("--maxfail="):
            limit = int(token.split("=", 1)[1])
        elif token == "--maxfail" and index + 1 < len(tokens):
            limit = int(tokens[index + 1])
    return limit if limit and limit > 0 else None
