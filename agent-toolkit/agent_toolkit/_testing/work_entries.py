"""性能回帰検査の代表入口と、規模を変えた合成環境。  pyfltr: allow-comment

入口は、検査する版のソース（`agent-toolkit`ディレクトリ）を引数に取り、同じ合成環境で現行・基点・旧版を起動できる。
現場の状態やアカウントのコピーは使わず、件数だけを変えた空のファイル・WI・プロセスを置く。
判定の選び方と規模の段階は`docs/development/design-performance-regression.md`にある。
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Mapping

from agent_toolkit._testing import wi_entry_files, work_probe

SIZES = (10, 100, 300)
"""小・中・大の件数。全段（3段階）で線形を超える伸びを判定する。"""

SCENARIOS = pathlib.Path(__file__).with_name("work_scenarios.py")
SESSION_ID = "00000000-0000-4000-8000-ffffffffffff"
_AGENT_VARIABLES = (
    "AI_AGENT",
    "CODEX_CI",
    "CODEX_THREAD_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_PLUGIN_ROOT",
    "AGENT_TOOLKIT_OWNER_SESSION",
    "AGENT_TOOLKIT_PRIVATE_NOTES",
    "PYTHONPATH",
)
# 利用時にない開発用の診断。asyncioのdebugはタスクの生成ごとに呼び出し元のソースを読み、  pyfltr: allow-comment
# ソースの大きさを仕事量へ混ぜる。  pyfltr: allow-comment
_DEBUG_VARIABLES = ("PYTHONDEVMODE", "PYTHONASYNCIODEBUG")
_DELEGATED = {"AGENT_TOOLKIT_DELEGATED_SESSION": "1", "AGENT_TOOLKIT_OWNER_SESSION": "00000000-0000-4000-8000-000000000002"}


@dataclasses.dataclass(frozen=True)
class Entry:
    """代表入口1つ。`judge`は規模ごとの仕事量から合否を決める。"""

    name: str
    measure: Callable[[pathlib.Path, pathlib.Path, int], dict[str, float]]
    judge: Callable[[work_probe.Series], work_probe.Verdict]


def isolated_environment(workdir: pathlib.Path) -> dict[str, str]:
    """ユーザーの状態・設定とエージェントの環境変数を外した、合成環境だけを見る環境変数。"""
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
    """測る木のコードを読ませる環境。  pyfltr: allow-comment

    入口のスクリプトを直接起動すると、開発環境の`.pth`が指す候補側の`agent_toolkit`を読み、基点を測ったことにならない。
    """
    return {**isolated_environment(workdir), "PYTHONPATH": str(tree)}


def scenario(tree: pathlib.Path, name: str, workdir: pathlib.Path, size: int) -> dict[str, object]:
    """同じプロセス内の操作を`work_scenarios.py`で数える。旧版にない入口は`None`の代わりに例外で区別する。"""
    workdir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCENARIOS), str(tree), name, str(workdir), str(size)],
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
    """検査する版にその入口がない（旧版の起動不能）。退行の検出には数えない。"""


def _checked(result: dict[str, object]) -> dict[str, float]:
    """シナリオの機能の確認（必要な処理を省いていないこと）がすべて成り立つときだけ仕事量を返す。"""
    checks = result["checks"]
    assert isinstance(checks, dict)
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise AssertionError(f"必要な処理が行われなかった: {failed}")
    counts = result["counts"]
    assert isinstance(counts, dict)
    return counts


def _in_process(name: str) -> Callable[[pathlib.Path, pathlib.Path, int], dict[str, float]]:
    def measure(tree: pathlib.Path, workdir: pathlib.Path, size: int) -> dict[str, float]:
        return _checked(scenario(tree, name, workdir, size))

    return measure


def _shared_state(state: pathlib.Path, size: int) -> None:
    """無関係な会話のroot、登録簿、hook状態を`size`件ずつ置く。"""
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
    """フックの祖先でない無関係なプロセスを`count`個動かす。"""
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
    """フック本体を起動する。`repeat`回目だけを数える（SessionEndの間隔内の2回目、委譲先の登録簿の照会の後など）。
    pyfltr: allow-comment
    """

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
    """`size`件のAWIを持つ隔離したprivate-notesと、そのキューを対象にするリポジトリを作る。"""
    notes = workdir / "notes"
    notes.mkdir()
    environment = isolated_environment(workdir)
    subprocess.run(["git", "init", "-q", "-b", "main", str(notes)], check=True, env=environment)  # noqa: S607
    for index in range(size):
        wi_entry_files.write_awi(notes, f"20261001-{index:06d}-001.md", target_repo="github.com/example/repo")
    subprocess.run(["git", "-C", str(notes), "add", "-A"], check=True, env=environment)  # noqa: S607
    subprocess.run(["git", "-C", str(notes), "commit", "-qm", "fixture"], check=True, env=environment)  # noqa: S607
    # 旧形式の再開記録の変換（クローンごとに1回の全件読み取り）を終えた、普段の状態にする。  pyfltr: allow-comment
    (notes / ".git" / "atk-observation-values").write_text("1\n", encoding="utf-8")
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
    """atkのサブコマンドを起動する。`sessions`はWIの代わりに登録済みの会話を件数の軸にする。"""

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
    """Pythonのランチャー（`scripts/launch.py`）経由で通常のフックを1回起動し、起動されたPythonのプロセスを数える。

    依存の同期を省くため、ランチャーが探す共有依存環境を試験の仮想環境へのリンクで用意する。
    現行の配布はネイティブランチャーから起動するが、二重起動の再導入はPythonのプロセス数の増加として現れる。
    """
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
"""atkの共通起動の判定。期限の候補を探す一時rootの1回の列挙（項目数と、その読取バイト）は、
期限を迎えた対象の処置に要るため件数に比例してよい。"""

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
    Entry("server_start", _in_process("status_writer"), work_probe.judge_constant),
    Entry("server_event", _in_process("status_event"), work_probe.judge_linear),
    Entry("server_tick", _in_process("server_tick"), work_probe.judge_linear),
    Entry("serve_idle", _in_process("serve_idle"), work_probe.judge_constant),
    Entry("sessionend_body", _in_process("session_end"), work_probe.judge_constant),
    Entry("atk_startup", _in_process("managed_temp_startup"), STARTUP_JUDGE),
    Entry("atk_agents_list", _atk("agents", "list", sessions=True), work_probe.judge_linear),
    Entry("atk_wi_list", _atk("wi", "list"), work_probe.judge_linear),
    Entry("atk_wi_show", _atk("wi", "show", "20261001-000000-001.md"), work_probe.judge_constant),
    Entry("atk_wi_hold", _atk("wi", "hold", "20261001-000001-001.md"), work_probe.judge_constant),
)
"""代表入口。管理サービスの周期処理（`server_tick`）は区間を閉じる巡回を数える。
ホスト全体のプロセス列挙を周期処理へ戻さないことは、`_agents_server/service_context_test.py`の既存の試験も保証する。"""

IN_PROCESS = frozenset({"server_start", "server_event", "server_tick", "serve_idle", "sessionend_body", "atk_startup"})
"""同じプロセス内で数える入口。CPU時間を測れるため、基点とのCPU単価の比較に使う。"""


def measure_series(
    entry: Entry, tree: pathlib.Path, workdir: pathlib.Path, sizes: tuple[int, ...] = SIZES
) -> dict[int, dict[str, float]]:
    """規模ごとに新しい合成環境を作って数える。

    最初の起動だけが行うバイトコードの生成（`.py`を開いて`.pyc`を書く）を件数の仕事量に数えないよう、
    最小の規模で1回空実行してから数える。生成を数えると最小の規模だけが重くなり、1件あたりの増分の伸びを誤って示す。
    pyfltr: allow-comment
    """
    entry.measure(tree, pathlib.Path(tempfile.mkdtemp(prefix=f"{entry.name}-warmup-", dir=workdir)), min(sizes))
    series = {}
    for size in sizes:
        directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{entry.name}-{size}-", dir=workdir))
        series[size] = entry.measure(tree, directory, size)
    return series


def counts_only(series: dict[int, dict[str, float]]) -> dict[int, dict[str, float]]:
    """判定に使わない時間（秒・CPU）を外した仕事量。"""
    return {
        size: {key: value for key, value in row.items() if key not in ("seconds", "cpu_seconds")}
        for size, row in series.items()
    }


RECORD_ENV = "AGENT_TOOLKIT_WORK_RECORD"
"""設定された時、測った仕事量をOS名付きのJSON行で追記するファイル。CIはOS別の記録として保存する。"""


def record(name: str, revision: str, series: object) -> None:
    """測った仕事量をOS別に記録する（判定とは別に、後から規模ごとの推移を比べるため）。"""
    destination = os.environ.get(RECORD_ENV)
    if not destination:
        return
    line = json.dumps({"os": sys.platform, "entry": name, "revision": revision, "series": series}, ensure_ascii=False)
    with pathlib.Path(destination).open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def extract_tree(repository: pathlib.Path, revision: str, destination: pathlib.Path) -> pathlib.Path:
    """`revision`の`agent-toolkit`を取り出す。履歴になければ必須の測定の欠落として失敗する。"""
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
                f"{revision}を取り出せない（全履歴のcheckoutが要る）: {archive.stderr.decode(errors='replace')[-500:]}"
            )
        subprocess.run(["tar", "-x", "-C", str(target)], input=archive.stdout, check=True)  # noqa: S607
    return target / "agent-toolkit"
