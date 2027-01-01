from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Mapping

from agent_toolkit._atk.environment import AGENT_ENVIRONMENT_VARIABLES
from agent_toolkit._testing import wi_entry_files, work_probe

SIZES = (10, 100, 300)

SCENARIOS = pathlib.Path(__file__).with_name("work_scenarios.py")
SESSION_ID = "00000000-0000-4000-8000-ffffffffffff"
_AGENT_VARIABLES = (
    *AGENT_ENVIRONMENT_VARIABLES,
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_PLUGIN_ROOT",
    "AGENT_TOOLKIT_OWNER_SESSION",
    "AGENT_TOOLKIT_PRIVATE_NOTES",
    "PYTHONPATH",
)
# asyncioのデバッグはタスクの生成ごとに呼び出し元のソースを読み、ソースの大きさを仕事量へ混ぜる。
# pyfltr: allow-comment(外部制約)
_DEBUG_VARIABLES = ("PYTHONDEVMODE", "PYTHONASYNCIODEBUG")
_DELEGATED = {"AGENT_TOOLKIT_DELEGATED_SESSION": "1", "AGENT_TOOLKIT_OWNER_SESSION": "00000000-0000-4000-8000-000000000002"}


@dataclasses.dataclass(frozen=True)
class Entry:
    name: str
    measure: Callable[[pathlib.Path, pathlib.Path, int], dict[str, float]]
    judge: Callable[[work_probe.Series], work_probe.Verdict]
    scenario: str | None = None


def isolated_environment(workdir: pathlib.Path) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if key not in _AGENT_VARIABLES + _DEBUG_VARIABLES}
    environment.update(
        HOME=str(workdir / "home"),
        USERPROFILE=str(workdir / "home"),
        LOCALAPPDATA=str(workdir / "state"),
        APPDATA=str(workdir / "config"),
        XDG_STATE_HOME=str(workdir / "state"),
        XDG_CACHE_HOME=str(workdir / "cache"),
        XDG_CONFIG_HOME=str(workdir / "config"),
        GIT_AUTHOR_NAME="probe",
        GIT_AUTHOR_EMAIL="probe@example.invalid",
        GIT_COMMITTER_NAME="probe",
        GIT_COMMITTER_EMAIL="probe@example.invalid",
    )
    (workdir / "home").mkdir(parents=True, exist_ok=True)
    return environment


def tree_environment(tree: pathlib.Path, workdir: pathlib.Path) -> dict[str, str]:
    return {**isolated_environment(workdir), "PYTHONPATH": str(tree)}


def scenario(
    tree: pathlib.Path, name: str, workdir: pathlib.Path, size: int, *, script: pathlib.Path = SCENARIOS
) -> dict[str, object]:
    workdir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(script), str(tree), name, str(workdir), str(size)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=isolated_environment(workdir),
        cwd=workdir,
        check=False,
        timeout=120,
    )
    if result.returncode == 3:
        raise EntryUnavailable(f"{tree}に入口{name}が無い")
    if result.returncode != 0:
        raise work_probe.MissingMeasurement(
            f"シナリオ{name}が終了コード{result.returncode}で終わった:\n{result.stderr[-3000:]}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


class EntryUnavailable(Exception):
    pass


def _own_scenarios(tree: pathlib.Path) -> pathlib.Path:
    return tree / "agent_toolkit" / "_testing" / SCENARIOS.name


def _content_number(tree: pathlib.Path, name: str) -> int:
    script = _own_scenarios(tree)
    if not script.is_file():
        raise EntryUnavailable(f"{tree}に測定用のシナリオが無い")
    members = runpy.run_path(str(script))
    if name not in members["SCENARIOS"]:
        raise EntryUnavailable(f"{tree}にシナリオ{name}が無い")
    # 番号を持つ前のバージョンは、最初の番号と同じ内容を数える。 pyfltr: allow-comment(判断の理由)
    return members.get("CONTENT_NUMBERS", {}).get(name, 1)


def require_comparable(entry: Entry, base: pathlib.Path, candidate: pathlib.Path) -> None:
    if entry.scenario is None:
        return
    try:
        current = _content_number(candidate, entry.scenario)
    except EntryUnavailable as error:
        raise work_probe.MissingMeasurement(f"候補で{entry.name}を測れない: {error}") from error
    numbers = _content_number(base, entry.scenario), current
    if numbers[0] != numbers[1]:
        raise EntryUnavailable(f"シナリオ{entry.scenario}が数える内容が違う（基点{numbers[0]}、候補{numbers[1]}）")


def _checked(result: dict[str, object]) -> dict[str, float]:
    checks = result["checks"]
    assert isinstance(checks, dict)
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise AssertionError(f"必要な処理が行われなかった: {failed}")
    counts = result["counts"]
    assert isinstance(counts, dict)
    return counts


def in_process(
    name: str, scenario_name: str, judge: Callable[[work_probe.Series], work_probe.Verdict] = work_probe.judge_constant
) -> Entry:
    def measure(tree: pathlib.Path, workdir: pathlib.Path, size: int) -> dict[str, float]:
        return _checked(scenario(tree, scenario_name, workdir, size, script=_own_scenarios(tree)))

    return Entry(name, measure, judge, scenario_name)


def _shared_state(state: pathlib.Path, size: int) -> None:
    for index in range(size):
        for relative in (
            f"agents-server/00000000-0000-4000-9000-{index:012d}/root.json",
            f"agents-server/sessions/00000000-0000-4000-9000-{index:012d}.json",
            f"hook-sessions/session-00000000-0000-4000-8000-{index:012d}.json",
        ):
            path = state / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")


@contextlib.contextmanager
def _unrelated_processes(count: int) -> Generator[None]:
    processes = [
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])  # noqa: S603
        for _ in range(count)
    ]
    try:
        yield
    finally:
        for process in processes:
            process.kill()
        for process in processes:
            process.wait()


def _hook(
    event: str, payload: Mapping[str, object], *, repeat: int = 1, delegated: bool = False
) -> Callable[[pathlib.Path, pathlib.Path, int], dict[str, float]]:
    def measure(tree: pathlib.Path, workdir: pathlib.Path, size: int) -> dict[str, float]:
        environment = tree_environment(tree, workdir) | (_DELEGATED if delegated else {})
        _shared_state(workdir / "state" / "agent-toolkit", size)
        project = workdir / "project"
        project.mkdir(exist_ok=True)
        body = json.dumps(
            {"session_id": SESSION_ID, "cwd": str(project), "transcript_path": str(workdir / "t.jsonl"), **payload}
        )
        argv = [sys.executable, str(tree / "agent_toolkit" / "hook.py"), event]
        with _unrelated_processes(size // 10):
            for _ in range(repeat - 1):
                subprocess.run(  # noqa: S603
                    argv,
                    input=body,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=environment,
                    cwd=project,
                    check=False,
                )
            work = work_probe.run(argv, workdir=workdir, env=environment, cwd=project, stdin=body)
        return {**work.counts(), "seconds": work.seconds}

    return measure


def _notes(workdir: pathlib.Path, size: int) -> tuple[pathlib.Path, pathlib.Path]:
    notes = workdir / "notes"
    notes.mkdir()
    environment = isolated_environment(workdir)
    subprocess.run(["git", "init", "-q", "-b", "main", str(notes)], check=True, env=environment)  # noqa: S607
    for index in range(size):
        wi_entry_files.write_awi(notes, f"20261001-{index:06d}-001.md", target_repo="github.com/example/repo")
    subprocess.run(["git", "-C", str(notes), "add", "-A"], check=True, env=environment)  # noqa: S607
    subprocess.run(["git", "-C", str(notes), "commit", "-qm", "fixture"], check=True, env=environment)  # noqa: S607
    project = workdir / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True, env=environment)  # noqa: S607
    subprocess.run(  # noqa: S603
        ["git", "-C", str(project), "remote", "add", "origin", "https://github.com/example/repo.git"],  # noqa: S607
        check=True,
        env=environment,
    )
    return notes, project


def _atk(*arguments: str, sessions: bool = False) -> Callable[[pathlib.Path, pathlib.Path, int], dict[str, float]]:
    def measure(tree: pathlib.Path, workdir: pathlib.Path, size: int) -> dict[str, float]:
        notes, project = _notes(workdir, 1 if sessions else size)
        if sessions:
            _shared_state(workdir / "state" / "agent-toolkit", size)
        environment = {**tree_environment(tree, workdir), "AGENT_TOOLKIT_PRIVATE_NOTES": str(notes)}
        argv = [sys.executable, str(tree / "agent_toolkit" / "atk.py"), *arguments]
        work = work_probe.run(argv, workdir=workdir, env=environment, cwd=project)
        return {**work.counts(), "seconds": work.seconds}

    return measure


def launcher_hook(tree: pathlib.Path, workdir: pathlib.Path) -> work_probe.Work:
    workdir.mkdir(parents=True, exist_ok=True)
    runtime = workdir / "runtime"
    environment = {**isolated_environment(workdir), "AGENT_TOOLKIT_RUNTIME_DATA": str(runtime)}
    prepared = subprocess.run(  # noqa: S603
        [sys.executable, str(SCENARIOS), str(tree), "prepare_fake_environment", str(runtime), "0"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
    )
    if prepared.returncode != 0:
        raise work_probe.MissingMeasurement(f"共有依存環境を用意できない:\n{prepared.stderr[-2000:]}")
    project = workdir / "project"
    project.mkdir(exist_ok=True)
    body = json.dumps({"session_id": SESSION_ID, "cwd": str(project), "hook_event_name": "PreToolUse", **_BASE_PAYLOAD})
    argv = [sys.executable, str(tree / "scripts" / "launch.py"), "agent_toolkit/hook.py", "pretooluse"]
    return work_probe.run(argv, workdir=workdir, env=environment, cwd=project, stdin=body)


STARTUP_JUDGE = functools.partial(work_probe.judge_constant, allow=("list_entries", "read_bytes"))

_BASE_PAYLOAD = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
_POST_PAYLOAD = {
    "hook_event_name": "PostToolUse",
    **_BASE_PAYLOAD,
    "tool_response": {"stdout": "a", "stderr": "", "interrupted": False},
}

ENTRIES = (
    Entry(
        "hook_pretooluse", _hook("pretooluse", {"hook_event_name": "PreToolUse", **_BASE_PAYLOAD}), work_probe.judge_constant
    ),
    Entry("hook_posttooluse", _hook("posttooluse", _POST_PAYLOAD), work_probe.judge_constant),
    Entry(
        "hook_posttooluse_delegated",
        _hook("posttooluse", _POST_PAYLOAD, repeat=2, delegated=True),
        work_probe.judge_constant,
    ),
    Entry(
        "hook_sessionend",
        _hook("sessionend", {"hook_event_name": "SessionEnd", "reason": "other"}, repeat=2),
        work_probe.judge_constant,
    ),
    in_process("serve_idle", "serve_idle"),
    in_process("sessionend_body", "session_end"),
    in_process("atk_startup", "managed_temp_startup", STARTUP_JUDGE),
    Entry("atk_agents_list", _atk("agents", "list", sessions=True), work_probe.judge_linear),
    Entry("atk_wi_list", _atk("wi", "list"), work_probe.judge_linear),
    Entry("atk_wi_show", _atk("wi", "show", "20261001-000000-001.md"), work_probe.judge_constant),
    Entry("atk_wi_hold", _atk("wi", "hold", "20261001-000001-001.md"), work_probe.judge_constant),
)

IN_PROCESS = frozenset(entry.name for entry in ENTRIES if entry.scenario)


def measure_series(
    entry: Entry, tree: pathlib.Path, workdir: pathlib.Path, sizes: tuple[int, ...] = SIZES
) -> dict[int, dict[str, float]]:
    """最初の起動だけが行うバイトコードの生成（`.py`を開いて`.pyc`を書く）を件数の仕事量に数えないよう、最小の規模で1回
    空実行してから数える。
    生成を数えると最小の規模だけが重くなり、1件あたりの増分の伸びを誤って示す。 pyfltr: allow-comment(判断の理由)
    """
    entry.measure(tree, pathlib.Path(tempfile.mkdtemp(prefix=f"{entry.name}-warmup-", dir=workdir)), min(sizes))
    series = {}
    for size in sizes:
        directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{entry.name}-{size}-", dir=workdir))
        series[size] = entry.measure(tree, directory, size)
    return series


def compare_series(
    entry: Entry, base: pathlib.Path, candidate: pathlib.Path, workdir: pathlib.Path
) -> tuple[dict[int, dict[str, float]], dict[int, dict[str, float]]]:
    """基点と候補を、それぞれの木が持つシナリオで測る。

    候補のシナリオを基点へ当てると、候補だけにある名前や置き場所を読んで、測る前に終わる。
    基点と比べられない時だけ`EntryUnavailable`を送る。候補で測れない時は失敗にする。 pyfltr: allow-comment(判断の理由)
    """
    require_comparable(entry, base, candidate)
    before = measure_series(entry, base, workdir)
    try:
        return before, measure_series(entry, candidate, workdir)
    except EntryUnavailable as error:
        raise work_probe.MissingMeasurement(f"候補で{entry.name}を測れない: {error}") from error


def counts_only(series: dict[int, dict[str, float]]) -> dict[int, dict[str, float]]:
    return {
        size: {key: value for key, value in row.items() if key not in ("seconds", "cpu_seconds")}
        for size, row in series.items()
    }


RECORD_ENV = "AGENT_TOOLKIT_WORK_RECORD"


def record(name: str, revision: str, series: object) -> None:
    destination = os.environ.get(RECORD_ENV)
    if not destination:
        return
    line = json.dumps({"os": sys.platform, "entry": name, "revision": revision, "series": series}, ensure_ascii=False)
    with pathlib.Path(destination).open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def extract_tree(repository: pathlib.Path, revision: str, destination: pathlib.Path) -> pathlib.Path:
    target = destination / revision.replace("^", "-parent")
    if not (target / "agent-toolkit").is_dir():
        target.mkdir(parents=True, exist_ok=True)
        archive = subprocess.run(  # noqa: S603
            ["git", "-C", str(repository), "archive", revision, "agent-toolkit"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if archive.returncode != 0:
            raise work_probe.MissingMeasurement(
                f"{revision}を取り出せない（全履歴のチェックアウトが要る）: {archive.stderr.decode(errors='replace')[-500:]}"
            )
        subprocess.run(["tar", "-x", "-C", str(target)], input=archive.stdout, check=True)  # noqa: S607
    return target / "agent-toolkit"
