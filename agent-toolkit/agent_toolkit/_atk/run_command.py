from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from pyfltr.command import execution_slot

from agent_toolkit._atk import managed_temp, outcome, verification_failures, verification_inputs, verification_pyfltr
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._atk.verification_inputs import verification_input_attributes
from agent_toolkit._common import delegated_session, process_tree, short_pytest, slot_wait_notice
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.inherited_venv import strip_distribution_pythonpath, strip_inherited_venv
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

_EXIT_TIMEOUT = 124
_EXIT_WRAPPER_FAILURE = 125
# 実行枠の待ちの上限で子を起動せずに終えた。sysexitsのEX_TEMPFAIL（再実行してよい失敗）に当たる。  pyfltr: allow-comment
_EXIT_SLOT_WAIT_TIMEOUT = 75

_notify_slot_wait = slot_wait_notice.notifier(
    "atk run-script verify-command", "検証を実行する", "待機時間は`--timeout`の処理時間に含まれない"
)

_GIT_STATE_TIMEOUT_SECONDS = 30.0
# 成功記録の再利用判定で値を比べない環境変数。エージェントの会話・ツール呼び出し・委譲・巡回の識別子と引き継ぎ記録の場所、
# ホストとのメッセージング、端末・SSH・D-Busのセッション、シェルの作業ディレクトリと階層、
# miseのセッション差分とshimの起動経路（プロセス番号を含む）は、
# 実行や再開のたびに値が変わるが、同じバージョン・argv・cwdでの検証結果は変わらない。
# 値の比較で再開ごとに同じ検証を繰り返さないよう、有無だけを比較する。有無は通知先の解決などで動作を切り替えうる。
# 委譲の種別や`1`で有効化するフラグ  pyfltr: allow-comment
# （`AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND`、`AGENT_TOOLKIT_DELEGATED_SESSION`など）は  pyfltr: allow-comment
# 値が動作を変えるため、ここへ入れず値を比較する。  pyfltr: allow-comment
# cwdは記録の`cwd`で別に比較する。名前で扱うのはここに挙げた既知の変数だけとし、未知の変数は値を比較する。
# 値を比べていた間は、同じHEAD・argv・cwdの成功が再開のたびに再利用されず、  pyfltr: allow-comment
# 全体検証を繰り返した（2026年11月の観測）。  pyfltr: allow-comment
# 環境値の平文を別の管理表へ保存する案は採らない。  pyfltr: allow-comment
# 接頭辞による一括除外は、意味を確かめていない変数を比較から除くため採らない。  pyfltr: allow-comment
# 結果に影響する変数だけを許す一覧は、プロジェクト固有の未知の入力が比較から落ちるため採らない。  pyfltr: allow-comment
# 一覧を変えたら実行条件の`version`を上げ、旧形式の記録を再利用の対象から外す。  pyfltr: allow-comment
_VOLATILE_ENVIRONMENT_NAMES = frozenset(
    {
        "_",
        "OLDPWD",
        "PWD",
        "SHLVL",
        "AGENT_TOOLKIT_HANDOFF_PATH",
        "AGENT_TOOLKIT_OWNER_SESSION",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        *delegated_session.CURRENT_CONVERSATION_ENVS,
        "CLAUDE_PID",
        "CODEX_SESSION_ID",
        "CODEX_TOOL_CALL_ID",
        "DBUS_SESSION_BUS_ADDRESS",
        "SSH_CLIENT",
        "SSH_CONNECTION",
        "SSH_TTY",
        "TERM_SESSION_ID",
        "TMUX_PANE",
        "WINDOWID",
        "XDG_SESSION_ID",
        "__MISE_DIFF",
        "__MISE_SESSION",
        "__MISE_SHIM_FALLBACK_CHAIN",
        # 起動・実行ごとの識別子と一時ファイルのパス。  pyfltr: allow-comment
        # 値を読むのは管理サービスの起動記録のログ注記、update-dotfilesの実行の識別と完了の印、  pyfltr: allow-comment
        # agyの会話とlanguage serverへの接続だけで、検証の子の結果は変えない。  pyfltr: allow-comment
        # agyの値はリポジトリのコードが読まない。`ANTIGRAVITY_`の他の変数は値を比較する。  pyfltr: allow-comment
        "AGENT_TOOLKIT_AGENTS_SERVER_LAUNCH_RECORD",
        "UPDATE_DOTFILES_RUN_ID",
        "DOTFILES_PRUNE_READY_FILE",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_TRAJECTORY_ID",
    }
)


def _file_metrics(path: pathlib.Path) -> tuple[int, int]:
    with path.open("rb") as stream:
        lines = sum(1 for _line in stream)
    return lines, path.stat().st_size


def _git_state(cwd: pathlib.Path) -> tuple[str | None, list[str] | None]:
    """起動直前の作業ツリーのHEADと、未commit・未追跡の状態を返す。

    HEADはcommit、`git status`は変更ファイルと変更状態を示す。
    未commit・未追跡の本文は保持しないため、その内容の同定には取得時の本文など別の根拠が要る。
    Git作業ツリーの外では両方を`None`とする。取得に失敗した場合も子プロセスの実行は続け、警告を標準エラーへ書く。
    """
    try:
        inside = _git_command.run(
            ["rev-parse", "--is-inside-work-tree"],
            cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_STATE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"作業ツリーの状態を取得できない: {error}",
            next_action="観測の根拠にするなら同じcwdで`git rev-parse HEAD`と`git status`を確かめて記録する",
        )
        return None, None
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None, None
    head = _git_command.optional_output(["rev-parse", "--verify", "HEAD^{commit}"], cwd, timeout=_GIT_STATE_TIMEOUT_SECONDS)
    try:
        status = _git_command.run(
            ["--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"],
            cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_STATE_TIMEOUT_SECONDS,
        )
    except OSError, subprocess.SubprocessError:
        status = None
    status_lines = status.stdout.splitlines() if status is not None and status.returncode == 0 else None
    if head is None or status_lines is None:
        outcome.report_warning(
            "作業ツリーのHEADまたは`git status`を取得できない",
            next_action="観測の根拠にするなら同じcwdで`git rev-parse HEAD`と`git status`を確かめて記録する",
        )
    return head, status_lines


def argv_digest(argv: list[str]) -> str:
    encoded = json.dumps(argv, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass")
    return f"sha256-json-v1:{hashlib.sha256(encoded).hexdigest()}"


def _pyfltr_executable(argv0: str, cwd: pathlib.Path, env: dict[str, str]) -> pathlib.Path | None:
    search = os.pathsep.join(str(cwd / parent) for parent in env.get("PATH", os.defpath).split(os.pathsep))
    command = str(cwd / argv0) if os.path.dirname(argv0) else argv0
    executable = shutil.which(command, path=search)
    if executable is None or pathlib.Path(executable).stem.casefold() != "pyfltr":
        return None
    return pathlib.Path(executable)


def _pyfltr_run_evidence(argv: list[str], cwd: pathlib.Path, env: dict[str, str]) -> dict[str, str] | None:
    if argv[1:2] != ["run"]:
        return None
    try:
        options = verification_pyfltr.run_options(argv[1:])
    except ValueError:
        return None
    if not options.no_fix or not options.jsonl or options.basetemp is not None:
        return None
    if (executable := _pyfltr_executable(argv[0], cwd, env)) is None:
        return None
    return {"schema": "pyfltr-run-v1", "executable": argv_digest([str(executable.resolve())])}


# `pyfltr run --short-static`と併用すると共有実行枠の外で実行しない引数（pyfltr v3.36.1の条件）。  pyfltr: allow-comment
_SHORT_STATIC_EXCLUSIVE = ("--changed-since", "--only-failed", "--slot-priority")
_SHORT_STATIC_MAX_TARGETS = 8


def _short_static_request(argv: list[str], cwd: pathlib.Path, env: dict[str, str]) -> tuple[bool, str | None]:
    """`pyfltr run --short-static`の実行かと、引数から分かる枠外実行の条件外の理由を返す。  pyfltr: allow-comment

    枠外で実行するかはpyfltr自身が実効設定で決め、条件外ならpyfltrが共有実行枠を取る。
    外側で共有実行枠を取ると子のpyfltrが継承して枠外で実行できないため、この実行では外側で枠を取らない。
    """
    if (
        argv[1:2] != ["run"]
        or not any(token == "--short-static" or token.startswith("--short-static=") for token in argv[2:])
        or _pyfltr_executable(argv[0], cwd, env) is None
    ):
        return False, None
    if excluded := [token for token in argv[2:] if token.split("=", 1)[0] in _SHORT_STATIC_EXCLUSIVE]:
        return True, f"併用できない引数（{', '.join(excluded)}）がある"
    try:
        options = verification_pyfltr.run_options(argv[1:])
    except ValueError:
        return True, None
    requested = {name.strip() for name in options.short_static if name.strip()}
    commands = {name.strip() for name in options.commands if name.strip()}
    if not commands:
        return True, "`--commands`で検査を指定していない（全ての検査が対象になる）"
    if missing := sorted(commands - requested):
        return True, f"`--commands`の{', '.join(missing)}が`--short-static`に無い"
    root = cwd.resolve()
    paths = [(cwd / target).resolve() for target in options.targets]
    if not 1 <= len(paths) <= _SHORT_STATIC_MAX_TARGETS or any(
        not path.is_relative_to(root) or not path.is_file() for path in paths
    ):
        return True, f"対象が作業ディレクトリ内の通常ファイル1〜{_SHORT_STATIC_MAX_TARGETS}件でない"
    return True, None


class _DescendantWait(TypedDict):
    kind: Literal["descendant"]
    sequence: int
    started_at: str
    finished_at: str
    elapsed: float
    outcome: Literal["released", "ended"]


class _Timing(TypedDict):
    started_at: str
    finished_at: str | None
    elapsed: float | None
    command_started_at: str | None
    command_finished_at: str | None
    command_elapsed: float | None
    slot_waits: list[Mapping[str, object]] | None
    slot_wait_timed_out: bool


class ExecutionConditions(TypedDict):
    version: Literal[9]
    python: dict[str, str]
    environment: dict[str, str]


class _Identity(TypedDict):
    argv_digest: str


class CommandRecord(_Identity):
    cwd: str
    git_head: str | None
    git_status: list[str] | None
    child_exit_code: int | None
    timed_out: bool
    slot_wait_timed_out: bool
    signal: int | None
    stdout_path: str | None
    stderr_path: str | None
    stdout_lines: int | None
    stdout_bytes: int | None
    stderr_lines: int | None
    stderr_bytes: int | None
    _metric_errors: NotRequired[list[str]]
    record_path: NotRequired[str | None]
    execution_conditions: NotRequired[ExecutionConditions | None]
    wrapper_exit_code: NotRequired[int]
    failure: NotRequired[str | None]
    timing: NotRequired[_Timing]
    timing_path: NotRequired[str]
    verification_inputs_version: NotRequired[int | None]
    verification_inputs: NotRequired[verification_inputs.Attributes | None]
    verification_inputs_failure: NotRequired[str]
    pyfltr_run: NotRequired[dict[str, str]]
    running: NotRequired[verification_failures.Running]


def _metadata(
    *,
    argv: list[str],
    cwd: pathlib.Path,
    git_head: str | None,
    git_status: list[str] | None,
    child_exit_code: int | None,
    timed_out: bool,
    signal_number: int | None,
    stdout_path: pathlib.Path | None,
    stderr_path: pathlib.Path | None,
    slot_wait_timed_out: bool = False,
) -> CommandRecord:
    metric_errors: list[str] = []

    def metrics(name: str, path: pathlib.Path | None) -> tuple[int | None, int | None]:
        try:
            return _file_metrics(path) if path is not None else (0, 0)
        except OSError as error:
            metric_errors.append(f"{name}の属性を取得できない: {error}")
            return None, None

    stdout_lines, stdout_bytes = metrics("stdout", stdout_path)
    stderr_lines, stderr_bytes = metrics("stderr", stderr_path)
    return {
        "argv_digest": argv_digest(argv),
        "cwd": str(cwd),
        "git_head": git_head,
        "git_status": git_status,
        "child_exit_code": child_exit_code,
        "timed_out": timed_out,
        "slot_wait_timed_out": slot_wait_timed_out,
        "signal": signal_number,
        "stdout_path": str(stdout_path) if stdout_path is not None else None,
        "stderr_path": str(stderr_path) if stderr_path is not None else None,
        "stdout_lines": stdout_lines,
        "stdout_bytes": stdout_bytes,
        "stderr_lines": stderr_lines,
        "stderr_bytes": stderr_bytes,
        "_metric_errors": metric_errors,
    }


def atk_script(*arguments: str) -> list[str]:
    """統合先cwdやPATH上のプラグインへ切り替えず、現在のCLIと同じ実体・依存環境を使う。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (
        f"import sys; sys.path.insert(0, {str(root)!r}); from agent_toolkit import atk; "
        "raise SystemExit(atk.main(sys.argv[1:]))"
    )
    return [sys.executable, "-c", source, *arguments]


def execute(
    argv: list[str],
    cwd: pathlib.Path,
    timeout: float | None,
    *,
    verification: bool = False,
    capture_inputs: bool = True,
    input_files: tuple[pathlib.Path, ...] = (),
    extra_env: dict[str, str] | None = None,
    descendant_slot: bool = False,
    slot_wait_timeout: float | None = None,
) -> tuple[CommandRecord, int, str | None]:
    """コマンドを実行して記録を返す。  pyfltr: allow-comment

    公開の`atk run-command`は撤去したが、`atk lane integrate`が統合の各段を記録して再開するために使う。
    `descendant_slot`は、子孫（pyfltrなど）が共有の実行枠を取る検証を示す。
    外側は枠を取らず、枠を子孫以外が埋めている区間を待ちとして`timeout`の計時から除き、`slot_waits`へ残す。
    `slot_wait_timeout`は検証が外側で枠を取るときの待ちの上限（秒）で、`None`なら上限なく待つ。
    上限に達したら子を起動せず、記録の`slot_wait_timed_out`を真にして`_EXIT_SLOT_WAIT_TIMEOUT`を返す。
    """
    started = time.monotonic()
    timing: _Timing = {
        "started_at": datetime.datetime.now().astimezone().isoformat(),
        "finished_at": None,
        "elapsed": None,
        "command_started_at": None,
        "command_finished_at": None,
        "command_elapsed": None,
        "slot_waits": [] if verification or descendant_slot else None,
        "slot_wait_timed_out": False,
    }
    try:
        directory = managed_temp.create_output_temp("atk-command")

        (directory / managed_temp.OWNER_FILE).write_text(managed_temp.owner_token(), encoding="ascii")
    except (OSError, managed_temp.ManagedTempError) as error:
        failed = _metadata(
            argv=argv,
            cwd=cwd,
            git_head=None,
            git_status=None,
            child_exit_code=None,
            timed_out=False,
            signal_number=None,
            stdout_path=None,
            stderr_path=None,
        )
        failed.pop("_metric_errors")
        failure = f"保存の準備または完了に失敗した: {error}"
        failed.update(record_path=None, execution_conditions=None, wrapper_exit_code=_EXIT_WRAPPER_FAILURE, failure=failure)
        return failed, _EXIT_WRAPPER_FAILURE, failure
    journal = directory / "timing.json"
    waits: dict[tuple[str, int], dict[str, Any]] = {}

    def record_wait(wait: execution_slot.SlotWait) -> None:
        waits[wait.kind, wait.sequence] = wait.to_dict()
        timing["slot_waits"] = list(waits.values())
        atomic_write(journal, json.dumps(timing, ensure_ascii=False) + "\n")

    def record_descendant_wait(wait: _DescendantWait) -> None:
        intervals = timing["slot_waits"]
        assert intervals is not None
        intervals.append(wait)
        atomic_write(journal, json.dumps(timing, ensure_ascii=False) + "\n")

    slot_wait_deadline: float | None = None

    def wait_expired() -> bool:
        return slot_wait_deadline is not None and time.monotonic() >= slot_wait_deadline

    # 検証は開始から子孫の回収まで実行枠を保持する。子のpyfltrとpytestは祖先の所有を継承する。
    # `pyfltr run --short-static`は枠の判断をpyfltrに任せ、外側では枠を取らない。  pyfltr: allow-comment
    ownership = contextlib.nullcontext()
    if verification:
        child_env = {**os.environ, **(extra_env or {})}
        priority = delegated_session.slot_priority(child_env)
        strip_inherited_venv(child_env)
        strip_distribution_pythonpath(child_env, keep_under=cwd)
        short_static, refusal = _short_static_request(argv, cwd, child_env)
        if refusal is not None:
            print(
                f"atk run-command: --short-staticを指定したが、{refusal}ため、pyfltrは共有実行枠を待って実行する",
                file=sys.stderr,
                flush=True,
            )
        if not short_static:
            # 少数の試験だけを指定したpytestは専用の枠を取る。最終の判定は子のpytestプラグインが行う。  pyfltr: allow-comment
            pytest_arguments = short_pytest.pytest_arguments(argv)
            short_pytest_run = pytest_arguments is not None and short_pytest.arguments_are_short(pytest_arguments, cwd)
            if short_pytest.uses_exhaustive_slot(short_pytest.launches_exhaustive_run(argv, child_env)):
                ownership = short_pytest.hold(
                    label="atk run-command",
                    on_wait=_notify_slot_wait,
                    should_abort=wait_expired,
                    on_wait_interval=record_wait,
                    priority=priority,
                    directory=short_pytest.exhaustive_lock_dir(),
                )
            elif short_pytest.uses_short_slot(short_pytest_run):
                ownership = short_pytest.hold(
                    label="atk run-command",
                    on_wait=_notify_slot_wait,
                    should_abort=wait_expired,
                    on_wait_interval=record_wait,
                    priority=priority,
                )
                if pytest_arguments is not None:
                    extra_env = {**(extra_env or {}), short_pytest.LAUNCH_ENV: "1"}
            else:
                ownership = execution_slot.hold(
                    label="atk run-command",
                    on_wait=_notify_slot_wait,
                    should_abort=wait_expired,
                    on_wait_interval=record_wait,
                    priority=priority,
                )
    observed: CommandRecord | None = None
    try:
        atomic_write(journal, json.dumps(timing, ensure_ascii=False) + "\n")
        if slot_wait_timeout is not None:
            slot_wait_deadline = time.monotonic() + slot_wait_timeout
        try:
            with ownership:
                command_started = time.monotonic()
                timing["command_started_at"] = datetime.datetime.now().astimezone().isoformat()
                observed, code, failure = _execute(
                    argv,
                    cwd,
                    timeout,
                    directory,
                    capture_inputs=capture_inputs,
                    input_files=input_files,
                    extra_env=extra_env,
                    on_descendant_wait=record_descendant_wait if descendant_slot else None,
                )
                timing["command_finished_at"] = datetime.datetime.now().astimezone().isoformat()
                timing["command_elapsed"] = time.monotonic() - command_started
        except execution_slot.WaitAborted:
            if slot_wait_timeout is None or not wait_expired():
                raise
            timing["slot_wait_timed_out"] = True
            observed, code, failure = _slot_wait_timeout_record(argv, cwd, directory, slot_wait_timeout)
        finally:
            # 取得前の中断でも、完了した待機区間と未到達のコマンドを区別して保持する。
            timing["finished_at"] = datetime.datetime.now().astimezone().isoformat()
            timing["elapsed"] = time.monotonic() - started
            atomic_write(journal, json.dumps(timing, ensure_ascii=False) + "\n")
        observed["timing"] = timing
        observed["timing_path"] = str(journal)
        if observed["slot_wait_timed_out"]:
            outcome.report_failure(
                f"{failure}。記録: {directory}",
                next_action="検証は未実行の初回であり、成功済みの再実行に当たらないため、同じ対象をそのまま起動し直してよい",
            )
        if (saved_path := observed.get("record_path")) is not None:
            atomic_write(pathlib.Path(saved_path), json.dumps(observed, ensure_ascii=False, sort_keys=True) + "\n")
    except KeyboardInterrupt:
        outcome.report_warning(
            f"コマンドが中断された。待機・到達状態の記録: {journal}",
            next_action="記録と保存出力から未実行・未完了の範囲を確認してください",
        )
        raise
    except OSError as error:
        failed = (
            observed
            if observed is not None
            else _metadata(
                argv=argv,
                cwd=cwd,
                git_head=None,
                git_status=None,
                child_exit_code=None,
                timed_out=False,
                signal_number=None,
                stdout_path=None,
                stderr_path=None,
            )
        )
        failed.pop("_metric_errors", None)
        failed.setdefault("execution_conditions", None)
        failure = f"計測または実行記録を保存できない: {directory}: {error}"
        failed.update(record_path=None, wrapper_exit_code=_EXIT_WRAPPER_FAILURE, failure=failure, timing=timing)
        return failed, _EXIT_WRAPPER_FAILURE, failure
    return observed, code, failure


def _slot_wait_timeout_record(
    argv: list[str], cwd: pathlib.Path, directory: pathlib.Path, limit: float
) -> tuple[CommandRecord, int, str]:
    metadata = _metadata(
        argv=argv,
        cwd=cwd,
        git_head=None,
        git_status=None,
        child_exit_code=None,
        timed_out=False,
        signal_number=None,
        stdout_path=None,
        stderr_path=None,
        slot_wait_timed_out=True,
    )
    metadata.pop("_metric_errors")
    failure = f"実行枠の待ちの上限（{limit:g}秒）に達し、検証を起動していない"
    record_path = (directory / "record.json").resolve()
    metadata.update(
        record_path=str(record_path),
        execution_conditions=None,
        wrapper_exit_code=_EXIT_SLOT_WAIT_TIMEOUT,
        failure=failure,
    )
    with record_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n")
    return metadata, _EXIT_SLOT_WAIT_TIMEOUT, failure


def execution_conditions(environment: dict[str, str] | None = None) -> ExecutionConditions:
    environment = dict(os.environ if environment is None else environment)
    strip_inherited_venv(environment)
    strip_distribution_pythonpath(environment)
    # 起動層の復元情報とvenvは子にも渡らない。値を比べないのは`_VOLATILE_ENVIRONMENT_NAMES`だけとする。
    # 比較方法の変更で記録の項目の意味が変わったため、versionを上げて旧記録を形式違いとして扱う。
    # CLIで所有者を替えた時だけ付く元の会話IDは、検証結果に関わらない。  pyfltr: allow-comment
    environment.pop(delegated_session.RERUN_CALLER, None)
    for name in _VOLATILE_ENVIRONMENT_NAMES & environment.keys():
        environment[name] = ""
    return {
        "version": 9,
        "python": {
            key: hashlib.sha256(value.encode("utf-8")).hexdigest()
            for key, value in {
                "executable": str(pathlib.Path(sys.executable).resolve()),
                "version": sys.version,
                "platform": sys.platform,
            }.items()
        },
        "environment": {key: hashlib.sha256(value.encode("utf-8")).hexdigest() for key, value in sorted(environment.items())},
    }


def _different_verification_inputs(
    observed: dict[str, Any], argv: list[str], cwd: pathlib.Path, input_files: tuple[pathlib.Path, ...]
) -> str | None:
    version = observed.get("verification_inputs_version")
    if type(version) is not int or version != verification_inputs.VERSION:
        return "保存済み検証の入力の同定方式が異なる"
    previous = observed.get("verification_inputs")
    if previous is None:
        cause = observed.get("verification_inputs_failure")
        return "保存済み検証の入力を同定できていない" + (f"（{cause}）" if isinstance(cause, str) and cause else "")
    current = verification_input_attributes(argv, cwd, input_files=input_files)
    if current is None:
        return "現在の検証入力を同定できない"
    if previous != current:
        return "検証入力が変わった"
    return None


def reusable_success(
    path: pathlib.Path,
    argv: list[str],
    cwd: pathlib.Path,
    *,
    equivalent_head: str | None = None,
    input_files: tuple[pathlib.Path, ...] = (),
    next_action: str = "適合する成功記録が無ければ、必要な検証を実行してください",
) -> dict[str, Any] | None:
    """照合先のHEADを変える場合、入力同一性は呼び出し側で確かめる。pyfltr: allow-comment"""
    return _reusable_success(
        path,
        argv,
        cwd,
        identity={"argv_digest": argv_digest(argv)},
        equivalent_head=equivalent_head,
        input_files=input_files,
        next_action=next_action,
    )


def _reusable_success(
    path: pathlib.Path,
    argv: list[str],
    cwd: pathlib.Path,
    *,
    identity: _Identity,
    equivalent_head: str | None,
    next_action: str,
    input_files: tuple[pathlib.Path, ...] = (),
) -> dict[str, Any] | None:
    try:
        observed = json.loads(path.read_text(encoding="utf-8"))
        head, status = _git_state(cwd)
        if (
            not isinstance(observed, dict)
            or not isinstance(observed.get("argv_digest"), str)
            or "argv" in observed
            or head is None
            or status is None
            or status
        ):
            return None
        conditions = execution_conditions()
        previous = observed.get("execution_conditions")
        if previous != conditions or not isinstance(previous, dict) or isinstance(previous.get("version"), bool):
            reasons = []
            if not isinstance(previous, dict) or previous.get("version") != conditions["version"]:
                reasons.append("実行条件の項目別内訳がない、または形式が異なる")
            else:
                for section, current in (("python", conditions["python"]), ("environment", conditions["environment"])):
                    old = previous.get(section)
                    if not isinstance(old, dict):
                        reasons.append(f"{section}: 内訳がない")
                        continue
                    for key in sorted(old.keys() | current.keys()):
                        if key not in old:
                            reasons.append(f"{section}: 追加 {key}")
                        elif key not in current:
                            reasons.append(f"{section}: 削除 {key}")
                        elif old[key] != current[key]:
                            reasons.append(f"{section}: 変更 {key}")
            if not reasons:
                reasons.append("実行条件の項目構成が異なる")
            outcome.report_warning(
                f"保存済み検証を再利用しない: {path}: {'; '.join(reasons)}",
                next_action=next_action,
            )
            return None
        expected = {
            **identity,
            "cwd": str(cwd),
            "git_head": head if equivalent_head is None else equivalent_head,
            "git_status": [],
            "execution_conditions": conditions,
            "child_exit_code": 0,
            "wrapper_exit_code": 0,
            "timed_out": False,
            "signal": None,
            "failure": None,
        }
        different = [key for key, value in expected.items() if key not in observed or observed[key] != value]
        if different:
            outcome.report_warning(
                f"保存済み検証を再利用しない: {path}: 条件が異なる {', '.join(different)}",
                next_action=next_action,
            )
            return None
        if observed["timed_out"] is not False or any(
            not isinstance(observed[key], int) or isinstance(observed[key], bool)
            for key in ("child_exit_code", "wrapper_exit_code")
        ):
            return None
        if reason := _different_verification_inputs(observed, argv, cwd, input_files):
            outcome.report_warning(
                f"保存済み検証を再利用しない: {path}: {reason}",
                next_action=next_action,
            )
            return None
        for name in ("stdout", "stderr"):
            output = observed.get(name + "_path")
            if not isinstance(output, str) or not pathlib.Path(output).is_absolute():
                return None
            if _file_metrics(pathlib.Path(output)) != (observed.get(name + "_lines"), observed.get(name + "_bytes")):
                return None
    except OSError, ValueError, UnicodeDecodeError:
        return None
    return observed


_SLOT_POLL_SECONDS = 1.0


def _slots_held_by_others(pid: int) -> list[execution_slot.SlotOwner] | None:
    """枠のすべてを子孫以外が保持していれば保持者を返し、そうでなければ`None`を返す。  pyfltr: allow-comment"""
    owners = execution_slot.read_owners()
    if len(owners) < execution_slot.slot_count():
        return None
    family = {pid, *(child.pid for child in process_tree.collect_descendants(pid))}
    return None if any(owner.pid in family for owner in owners) else owners


def _wait_processing(
    process: subprocess.Popen[bytes], timeout: float | None, on_wait: Callable[[_DescendantWait], None]
) -> None:
    """子孫が実行枠を待つ区間を除いた処理時間が`timeout`を超えたら`TimeoutExpired`を送出する。  pyfltr: allow-comment

    子孫が枠を取る検証では、外側の待機時間に枠の待ちが混ざると、他の検証が枠を持つ間に打ち切られる。
    枠のすべてを子孫以外が保持している区間を待ちとみなし、上限の計時から除く。待ちには上限を設けない。
    最初に待ちへ入ったときに、外側で枠を待つ場合と同じ通知を標準エラーへ1回出す。
    """
    processed = 0.0
    last = time.monotonic()
    waiting: tuple[str, float] | None = None
    sequence = 0
    notified = False
    try:
        while True:
            try:
                process.wait(timeout=_SLOT_POLL_SECONDS)
                return
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            try:
                holders = _slots_held_by_others(process.pid)
            except OSError, ValueError:
                holders = None
            held = holders is not None
            if holders is not None and waiting is None:
                waiting = (datetime.datetime.now().astimezone().isoformat(), now)
                if not notified:
                    notified = True
                    _notify_slot_wait(holders[0] if holders else None)
            elif not held and waiting is not None:
                on_wait(_descendant_wait(sequence, waiting, now, "released"))
                sequence += 1
                waiting = None
            if waiting is None:
                processed += now - last
            last = now
            if timeout is not None and processed >= timeout:
                raise subprocess.TimeoutExpired(process.args, timeout)
    finally:
        if waiting is not None:
            on_wait(_descendant_wait(sequence, waiting, time.monotonic(), "ended"))


def _descendant_wait(
    sequence: int, waiting: tuple[str, float], now: float, result: Literal["released", "ended"]
) -> _DescendantWait:
    return {
        "kind": "descendant",
        "sequence": sequence,
        "started_at": waiting[0],
        "finished_at": datetime.datetime.now().astimezone().isoformat(),
        "elapsed": round(now - waiting[1], 3),
        "outcome": result,
    }


def _execute(
    argv: list[str],
    cwd: pathlib.Path,
    timeout: float | None,
    directory: pathlib.Path,
    *,
    capture_inputs: bool,
    input_files: tuple[pathlib.Path, ...],
    extra_env: dict[str, str] | None = None,
    on_descendant_wait: Callable[[_DescendantWait], None] | None = None,
) -> tuple[CommandRecord, int, str | None]:
    """終了する子プロセスを実行して記録を保存し、表示とは別に結果・終了コード・保存の失敗を返す。"""
    child_env = dict(os.environ)
    child_env.update(extra_env or {})
    strip_inherited_venv(child_env)
    strip_distribution_pythonpath(child_env, keep_under=cwd)
    conditions = execution_conditions(child_env)
    pyfltr_evidence = _pyfltr_run_evidence(argv, cwd, child_env) if capture_inputs else None
    git_head, git_status = _git_state(cwd)
    inputs, inputs_failure = (
        verification_inputs.identify(argv, cwd, input_files=input_files)
        if capture_inputs and git_head is not None and git_status == []
        else (None, None if not capture_inputs else "作業ツリーがcleanでない")
    )
    stdout_path: pathlib.Path | None = None
    stderr_path: pathlib.Path | None = None
    child_exit_code: int | None = None
    timed_out = False
    signal_number: int | None = None
    wrapper_exit_code = _EXIT_WRAPPER_FAILURE
    failure: str | None = None
    running: verification_failures.Running | None = None
    try:
        stdout_path = (directory / "stdout.bin").resolve()
        stderr_path = (directory / "stderr.bin").resolve()
        with stdout_path.open("xb") as stdout_stream, stderr_path.open("xb") as stderr_stream:
            try:
                # 回収不能でも記録を確定するため、context managerの無期限waitを重ねない。
                # Windowsは`atk`を`atk.cmd`へ解決せず、cmd.exeを通すと引数の記号が解釈し直される。  pyfltr: allow-comment
                # 記録と再利用の照合は、解決する前のargvで行う。  pyfltr: allow-comment
                process = subprocess.Popen(  # noqa: S603
                    atk_script(*argv[1:]) if argv[:1] == ["atk"] else argv,
                    cwd=cwd,
                    env=child_env,
                    stdout=stdout_stream,
                    stderr=stderr_stream,
                    start_new_session=os.name == "posix",
                )
                try:
                    if is_human_terminal():
                        print(
                            f"実行中（両出力を保存中）: {pathlib.Path(argv[0]).name}、記録先: {directory}",
                            file=sys.stderr,
                            flush=True,
                        )
                    if on_descendant_wait is None:
                        process.wait(timeout=timeout)
                    else:
                        _wait_processing(process, timeout, on_descendant_wait)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    running = verification_failures.save_running(process.pid, stdout_path)
                    if is_human_terminal():
                        print(
                            f"時間上限に到達し、子と子孫を停止中: {pathlib.Path(argv[0]).name}、記録先: {directory}",
                            file=sys.stderr,
                            flush=True,
                        )
                    residual = process_tree.stop_process_tree(process)
                    if residual:
                        failure = "子孫プロセスを回収できない: " + "; ".join(residual)
                except BaseException as error:
                    with contextlib.suppress(OSError):
                        verification_failures.save_running(process.pid, stdout_path)
                    reclaim_error = process_tree.stop_owned_process(process, context="lane command exception")
                    if reclaim_error is not None:
                        raise reclaim_error from error
                    raise
                child_exit_code = process.returncode
            except (OSError, ValueError) as error:
                number = getattr(error, "winerror", None) or getattr(error, "errno", None)
                failure = f"子の実行に失敗した: {type(error).__name__}" + (f" ({number})" if number is not None else "")
        if timed_out:
            wrapper_exit_code = _EXIT_TIMEOUT
        elif child_exit_code is not None:
            if child_exit_code < 0:
                signal_number = -child_exit_code
                wrapper_exit_code = 128 + signal_number
            else:
                wrapper_exit_code = child_exit_code
    except (OSError, managed_temp.ManagedTempError) as error:
        failure = f"保存の準備または完了に失敗した: {error}"

    metadata = _metadata(
        argv=argv,
        cwd=cwd,
        git_head=git_head,
        git_status=git_status,
        child_exit_code=child_exit_code,
        timed_out=timed_out,
        signal_number=signal_number,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    metric_errors = metadata.pop("_metric_errors")
    if metric_errors:
        wrapper_exit_code = _EXIT_WRAPPER_FAILURE
        failure = "\n".join([*([failure] if failure else []), *metric_errors])
    metadata["record_path"] = None

    metadata["execution_conditions"] = (
        conditions if git_head is not None and git_status == [] and _git_state(cwd) == (git_head, []) else None
    )
    metadata["verification_inputs_version"] = verification_inputs.VERSION if capture_inputs else None
    if child_exit_code == 0 and inputs is not None:
        after, after_failure = verification_inputs.identify(argv, cwd, input_files=input_files)
        if after is None:
            inputs, inputs_failure = None, f"実行後に{after_failure}"
        elif after != inputs:
            changed = sorted(key for key in set(inputs) | set(after) if inputs.get(key) != after.get(key))
            inputs, inputs_failure = None, "実行の前後で検証入力が変わった: " + ", ".join(changed[:5])
    metadata["verification_inputs"] = inputs if child_exit_code == 0 else None
    if capture_inputs and child_exit_code == 0 and inputs_failure is not None:
        metadata["verification_inputs_failure"] = inputs_failure
    metadata["wrapper_exit_code"] = wrapper_exit_code
    metadata["failure"] = failure
    if running is not None:
        metadata["running"] = running
    if pyfltr_evidence is not None:
        metadata["pyfltr_run"] = pyfltr_evidence
    if directory is not None:
        record_path = (directory / "record.json").resolve()
        metadata["record_path"] = str(record_path)
        try:
            with record_path.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError as error:
            metadata["record_path"] = None
            wrapper_exit_code = _EXIT_WRAPPER_FAILURE
            failure = f"実行結果JSONを保存できない: {error}"
            metadata["wrapper_exit_code"] = wrapper_exit_code
            metadata["failure"] = failure
    return metadata, wrapper_exit_code, failure


def is_git_diff_check(argv: list[str]) -> bool:
    # この組み込みGit検査だけを枠外にする。任意の引数・ラッパーは通常の検証として扱う。  pyfltr: allow-comment
    return (
        argv[:3] == ["git", "diff", "--check"]
        and len(argv) <= 5
        and all(value == "HEAD" or re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value) for value in argv[3:])
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="検証を実行し、終了状態と出力の保存先をJSONで返す。")
    parser.add_argument("--timeout", type=float, default=600, help="実行枠を取得した後の時間上限（秒）。")
    parser.add_argument(
        "--slot-wait-timeout",
        type=float,
        metavar="SECONDS",
        help=(
            "実行枠の取得を待つ時間の上限（秒）。省略時は上限なく待つ。"
            "待ち始めには保持者を標準エラーへ1回出す。上限に達したら検証を起動せず、"
            f"出力の`slot_wait_timed_out`を真にして終了コード{_EXIT_SLOT_WAIT_TIMEOUT}で終える。"
            "この終了は未実行の初回であり、同じ対象を起動し直してよい。"
        ),
    )
    parser.add_argument("--reuse", type=pathlib.Path, metavar="PATH", help="以前の同条件の検証結果JSON。")
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="ARGV", help="-- の後に指定する検証コマンドと引数。")
    args = parser.parse_args()
    argv = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not argv or not 0 < args.timeout <= sys.float_info.max:
        parser.error(Check.MISTAKE.explain("時間上限は正の有限の秒数とし、-- の後に実行するargvを指定する"))
    if args.slot_wait_timeout is not None and not 0 <= args.slot_wait_timeout <= sys.float_info.max:
        parser.error(Check.MISTAKE.explain("実行枠の待ちの上限は0以上の有限の秒数で指定する"))
    cwd = pathlib.Path.cwd()
    needs_slot = not is_git_diff_check(argv)
    if needs_slot and args.reuse is not None:
        path = args.reuse.resolve()
        saved = reusable_success(path, argv, cwd, next_action="この呼び出しで実行する検証の結果を確認してください")
        if saved is not None:
            _print_result(saved, reused_from=path)
            return 0
    observed, code, _failure = execute(
        argv,
        cwd,
        args.timeout,
        verification=needs_slot,
        capture_inputs=needs_slot,
        slot_wait_timeout=args.slot_wait_timeout,
    )
    _print_result(observed)
    return code


def _print_result(observed: Mapping[str, object], *, reused_from: pathlib.Path | None = None) -> None:
    fields = ("record_path", "git_head", "git_status", "stdout_path", "stderr_path", "wrapper_exit_code", "failure")
    result = {key: observed[key] for key in fields}
    # この欄の追加前に保存した成功記録を再利用するときは、待ちの上限で終えていない。  pyfltr: allow-comment
    result["slot_wait_timed_out"] = observed.get("slot_wait_timed_out", False)
    if reused_from is not None:
        result["reused_from"] = str(reused_from)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    raise SystemExit(main())
