"""process-loopのスーパーバイザー（`atk wi process-loop run`）の常駐プロセス。  pyfltr: allow-comment

スーパーバイザーはオーケストレーターのセッションの起動・起こし・交代・停止を担う（設計は`docs/development/design-process-loop.md`）。
記録は状態領域の`process-loop/supervisor/`に置く。旧スケジューラーの記録（`process-loop/`直下）は、起動時に`scheduler_id`だけを移して消す（`retention.py`）。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
スーパーバイザーは公開中の配布物（update-dotfilesが作るローカル導入用marketplaceのagent-toolkitの`source`が指す`releases/<ID>/agent-toolkit`）で動く。
作業ツリーにはpush・CIの前のレーンの統合が入るため、作業ツリーから起動したら公開中の配布物へ移り、
`source`が別の配布物へ変わったときだけ`os.execv`で自分を起動し直す。作業ツリーの変化では起動し直さない。
公開中の配布物を求められない時と、`--launched-code`で起動した時（隔離した試走）は、起動したコードのまま動き、その世代が変わったら起動し直す。
スーパーバイザーの状態はファイルだけにあるので、どの時点でも起動し直せる。
POSIXでは起動し直し先をuvを経由しない起動器（`scripts/launch.py`）にし、同じPIDのまま新しい世代の依存環境のPythonへ置き換わる。
通常のランチャー（`scripts/atk`）は`uv run`を親として残すため、起動し直しのたびにuvが入れ子で増えるからである。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any, TypeGuard

from filelock import FileLock, Timeout

from agent_toolkit._atk import codex_connection, lane_records, outcome, publisher
from agent_toolkit._atk.loop import (
    children,
    drain,
    launches,
    leases,
    orchestrator_identity,
    place_status,
    publication_scope,
    scheduled_release,
    sessions,
    state_file,
    supervisor_records,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.state_file import read_heartbeat
from agent_toolkit._common import (
    agents_db,
    delivery_class,
    display_time,
    plugin_environment,
    process_tree,
    progress_service_load,
    service_distribution,
    service_load,
    session_registry,
    state_paths,
)
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._common.service_code_identity import code_digest

RESTARTED_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_RESTARTED"
LOCAL_MARKETPLACE = ".local-plugin-marketplace"
_MARKETPLACE_CATALOG = pathlib.Path(".claude-plugin") / "marketplace.json"
_RELEASES = "releases"
_ROOT = children.PLUGIN_ROOT
_RESTART_LOCK_SECONDS = 30.0
_TICK_SECONDS = 2.0
_CHECK_SECONDS = 30.0
"""契機が無い時にオーケストレーターの状態を照会する間隔。照会は`atk`の子を起動するので毎回は行わない。  pyfltr: allow-comment"""
_GENERATION_SECONDS = 120.0
_WAIT_NOTICE_SECONDS = 20.0


def _claim_publishers() -> None:
    """起動時と巡回先の追加後に、未設定の公開担当だけを登録する。  pyfltr: allow-comment"""
    try:
        targets = publication_scope.repositories()
    except (OSError, ValueError, RuntimeError) as error:
        _report_failure(f"巡回先を読めないため、公開担当の登録を次の巡回で再試行する: {error}")
        return
    for repo in targets:
        try:
            if publisher.get_publisher(repo) is None:
                publisher.claim_publisher(repo)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _report_failure(f"{repo}の公開担当を登録できないため、次の巡回で再試行する: {error}")


def _report_failure(detail: str) -> None:
    print("ERROR process-loop:", redact_secrets(detail), flush=True)


def root() -> pathlib.Path:
    return orchestrator_identity.supervisor_directory()


def generation(plugin_root: pathlib.Path) -> str:
    """配布物の世代。実行時に読むファイルの内容と依存の固定内容（launch.py.lock）から決める。

    hook・MCPの設定・画面の資産・スキルの資料も後任へ届けるため、試験と試験補助（`_testing/`）を除く全てのファイルを比べる。
    版番号は含めない。公開のたびに版だけが変わり内容が同じ配布物でも交代させていたため、`plugin.json`は`version`を除いて比べる。
    公開中の配布物で動くときは、配布物のディレクトリが不変なので値も変わらない。
    `step`へ渡し、後任が読み込む配布物の変化を表す。  pyfltr: allow-comment
    """
    files = sorted(
        path
        for path in plugin_root.rglob("*")
        if path.is_file()
        and not path.name.endswith(_TEST_SUFFIXES)
        and path.name != "conftest.py"
        and "__pycache__" not in path.parts
        and "_testing" not in path.parts
    )
    code = code_digest("", ((path.relative_to(plugin_root), _without_version(path)) for path in files))
    lock = plugin_root / "scripts" / "launch.py.lock"
    dependencies = hashlib.sha256(lock.read_bytes()).hexdigest()[:12] if lock.is_file() else "nolock"
    return f"code-{code[:12]}+deps-{dependencies}"


_TEST_SUFFIXES = ("_test.py", "_test.ts", ".test.ts", ".test.tsx")


def _without_version(path: pathlib.Path) -> bytes:
    content = path.read_bytes()
    if path.name != "plugin.json":
        return content
    try:
        manifest = json.loads(content)
    except ValueError:
        return content
    if not isinstance(manifest, dict):
        return content
    manifest.pop("version", None)
    return json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")


def published_root(running: pathlib.Path) -> pathlib.Path | None:
    """公開中の配布物のagent-toolkitのroot。求められなければNone。  pyfltr: allow-comment

    作業ツリー（`<dotfiles>/agent-toolkit`）と配布物（`<dotfiles>/.local-plugin-marketplace/releases/<ID>/agent-toolkit`）の
    どちらで動いていても、同じ`marketplace.json`の`source`から求める。
    `pytools/_internal/local_plugin_release.py`の`marketplace_plugin_root`と同じ読み方で、別パッケージなので小さく持つ。
    """
    parents = running.parents
    if len(parents) > 2 and parents[1].name == _RELEASES and parents[2].name == LOCAL_MARKETPLACE:
        marketplace = parents[2]
    else:
        marketplace = running.parent / LOCAL_MARKETPLACE
    try:
        catalog = json.loads((marketplace / _MARKETPLACE_CATALOG).read_text(encoding="utf-8"))
        source = next(item["source"] for item in catalog["plugins"] if item["name"] == "agent-toolkit")
        candidate = (marketplace / source).resolve()
    except OSError, ValueError, KeyError, TypeError, StopIteration:
        return None
    return candidate if all(path.is_file() for path in _launch_files(candidate)) else None


def _launch_files(plugin_root: pathlib.Path) -> list[pathlib.Path]:
    if os.name == "nt":
        return [plugin_root / "scripts" / "atk.cmd"]
    return [plugin_root / "scripts" / "launch.py", plugin_root / "agent_toolkit" / "atk.py"]


def restart_target(running: pathlib.Path, current: str, *, launched_code: bool) -> pathlib.Path | None:
    """起動し直し先のroot。起動し直さないならNone。  pyfltr: allow-comment

    公開中の配布物が求まれば、実行中のrootと異なるときだけその配布物へ移る（作業ツリーの変化を見ない）。
    求まらない時と`launched_code`のときは、実行中のrootの世代が`current`から変わったら同じrootで起動し直す。
    """
    if not launched_code and (published := published_root(running)) is not None:
        if published == running:
            return None
        print(f"公開中の配布物が{published}に変わったため起動し直す（実行中は{running}）", flush=True)
        return published
    latest = generation(running)
    if latest == current:
        return None
    print(f"配布物の世代が{current}から{latest}へ変わったため起動し直す", flush=True)
    return running


def restart_argv(plugin_root: pathlib.Path, arguments: list[str]) -> list[str]:
    """起動し直しの引数。起動器が依存の固定内容から依存環境を選び、未準備なら準備してから起動する。  pyfltr: allow-comment

    POSIXでは起動器をPython本体で直接起動する。起動器は依存環境のPythonへ`execve`するので、PIDも祖先も変わらない。
    Windowsの`os.execv`は新しいプロセスを起こして今のプロセスを終えるため、親が残らず、通常のランチャーを使う。
    """
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(plugin_root / "scripts" / "atk.cmd"), *arguments]
    script = plugin_root / "agent_toolkit" / "atk.py"
    launch = plugin_root / "scripts" / "launch.py"
    return [str(plugin_environment.base_python()), str(launch), "--prepare-if-missing", str(script), *arguments]


def release_inherited_locks(fd_directory: pathlib.Path = pathlib.Path("/proc/self/fd")) -> None:
    """起動器が継承させた依存環境の使用ロックを、起動し直し先へ持ち越さない。  pyfltr: allow-comment

    起動し直し先の起動器は新しい世代の環境のロックを取り直すので、古い環境のロックを持ち越すと、
    起動し直しのたびに記述子が増え、古い環境を回収できなくなる。記述子の参照先を読めないOSでは何もしない。
    """
    try:
        entries = list(fd_directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            descriptor = int(entry.name)
            if descriptor > 2 and os.readlink(entry).endswith(".usage-lock"):
                os.set_inheritable(descriptor, False)
        except ValueError, OSError:
            continue


def _is_orchestrator(arguments: supervisor_records.LaunchArguments) -> TypeGuard[supervisor_records.OrchestratorArguments]:
    return arguments.get("model_type") == "orchestrate"


class AgentsOperations:
    """スーパーバイザーの操作をatkの子で行う。  pyfltr: allow-comment

    呼出元の会話はスーパーバイザーの会話ID（`supervisor_id`）にする。
    """

    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.supervisor_id = ""
        self._reported_usage_wait: tuple[str, str, str] | None = None
        self._commands: dict[str, subprocess.Popen[bytes]] = {}

    def start(self, key: str, arguments: supervisor_records.LaunchArguments) -> supervisor_records.Launch:
        self._ensure_service()
        launch = launches.ensure(self.supervisor_id, key, lambda: self._submission(arguments), self.directory / "launch")
        return supervisor_records.Launch(launch.state, launch.session_id, launch.detail, launch.failure)

    def launch_status(self, key: str) -> supervisor_records.Launch:
        launch = launches.status(self.supervisor_id, key)
        if launch.state == "not_found":
            return supervisor_records.Launch("failed", detail="起動を受け付けた記録がない")
        return supervisor_records.Launch(launch.state, launch.session_id, launch.detail, launch.failure)

    def drain_remains(self) -> supervisor_records.Remains:
        from agent_toolkit._atk.loop import drain_remains  # noqa: PLC0415

        residents = drain.resident_sessions(state_file.read(self.directory)) | {self.supervisor_id}
        return drain_remains.collect(
            self.directory, _private_notes.default_private_notes(), self.supervisor_id, frozenset(residents)
        )

    def disable_service(self) -> str | None:
        from agent_toolkit._atk.loop import service  # noqa: PLC0415

        try:
            service.disable_autostart()
        except (OSError, ValueError, RuntimeError) as error:
            return " ".join(redact_secrets(str(error)).split())
        return None

    def _submission(self, arguments: supervisor_records.LaunchArguments) -> supervisor_records.LaunchArguments:
        """受け付けさせる引数。オーケストレーターの依頼には、この時点の状態を足す。  pyfltr: allow-comment

        照会のたびに集めないよう、受付に記録がない時だけ呼ばれる。
        """
        submission = arguments.copy()
        if _is_orchestrator(submission):
            # boot_stateはsnapshotを通じてrunnerを読むため、呼ぶときに読む。  # pyfltr: allow-comment
            from agent_toolkit._atk.loop import boot_state  # noqa: PLC0415
            from agent_toolkit._atk.wi import provisional  # noqa: PLC0415

            notes = _private_notes.default_private_notes()
            state = boot_state.text(self.directory, notes, self.supervisor_id, now=time.time())
            submission["prompt"] = f"{submission['prompt']}\n{state}"
            if policies := provisional.orchestrator_notice(notes, submission["cwd"]):
                submission["prompt"] += f"\n\n## AWIの先行適用（全件）\n{policies}"
        return submission

    def _ensure_service(self) -> None:
        """管理サービスが終了していれば起動し直す。受付中なら何もしない。  pyfltr: allow-comment

        管理サービスは接続も保持する作業もない状態が5分続くと終了するため、起動を休む間（30分）に消える。
        起動と送信の`atk agents`は管理サービスを起動しない。
        """
        try:
            children.ensure_service(self.supervisor_id)
        except RuntimeError as error:
            raise ValueError(f"管理サービスを起動できない: {error}") from error

    def stop(self, session_id: str) -> None:
        # 前任の会話を破棄する（turn中なら先に中断する）。失敗しても後任は動けるので記録だけ残す。  # pyfltr: allow-comment
        for command in ("kill", "stop"):
            request: dict[str, object] = {"session_id": session_id}
            if command == "kill":
                request["timeout"] = children.KILL_WAIT_SECONDS
            arguments = json.dumps(request)
            try:
                result = children.atk(
                    ["agents", command, "--arguments", arguments], session_id=self.supervisor_id, timeout=children.KILL_SECONDS
                )
                ok, detail = children.outcome(result)
            except (OSError, subprocess.SubprocessError) as error:
                ok, detail = False, str(error)
            if not ok:
                _report_failure(f"セッション{session_id}を{command}できない（後任・次の監査は続ける）: {detail}")

    def release_predecessor(self, session_id: str) -> bool:
        record = session_registry.resolve(session_id)
        if record.phase is session_registry.Phase.STOPPED:
            return True
        if record.phase not in {session_registry.Phase.ENDED, session_registry.Phase.EXPIRED}:
            return False
        if record.resume_info is None or record.resume_info.status not in ("completed", "failed", "interrupted"):
            return False
        try:
            self._ensure_service()
            result = children.atk(
                ["agents", "stop", "--arguments", json.dumps({"session_id": session_id})],
                session_id=self.supervisor_id,
                timeout=children.KILL_SECONDS,
            )
        except OSError, ValueError, subprocess.SubprocessError:
            return False
        return result.returncode == 0

    def take_over_children(self, predecessor: str) -> str | None:
        if agents_db.is_agent_id(predecessor):
            # runnerで動くオーケストレーターの担当は、始めからスーパーバイザーに属す。  # pyfltr: allow-comment
            return None
        arguments = json.dumps({"predecessor_session_id": predecessor})
        try:
            self._ensure_service()
            result = children.atk(
                ["agents", "transfer-ownership", "--arguments", arguments], session_id=self.supervisor_id, timeout=120
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return str(error)
        ok, detail = children.outcome(result)
        return None if ok else detail

    def info(self, session_id: str) -> sv.SessionInfo:
        try:
            result = children.atk(["agents", "show", session_id], session_id=self.supervisor_id, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            _report_failure(f"オーケストレーターの状態を照会できない: {error}")
            return sv.SessionInfo(sv.UNREACHABLE)
        if result.returncode != 0:
            if sessions.UNKNOWN in result.stdout + result.stderr:
                return sv.SessionInfo(None)
            _report_failure(f"オーケストレーターの状態を照会できない: {children.tail(result, 300)}")
            return sv.SessionInfo(sv.UNREACHABLE)
        try:
            value = children.json_output(result)
        except ValueError:
            _report_failure("オーケストレーターの状態を解釈できない")
            return sv.SessionInfo(sv.UNREACHABLE)
        self._report_usage_wait(session_id, value)
        return sv.SessionInfo(
            str(value.get("status") or ""),
            _number(value.get("context_tokens")),
            _number(value.get("context_window")),
            supervisor_records.quota(value),
            str(value["started_at"]) if value.get("started_at") else None,
            value.get("result_held") is True,
            str(value["engine"]) if isinstance(value.get("engine"), str) else None,
            None if value.get("status") in supervisor_records.ACTIVE_STATUSES else _connection(session_id),
            supervisor_records.authentication_failed(value),
            supervisor_records.error_excerpt(value) if value.get("status") == "failed" else "",
        )

    def _report_usage_wait(self, session_id: str, value: Mapping[str, Any]) -> None:
        error = value.get("api_error")
        if value.get("status") != "running" or not isinstance(error, dict) or error.get("type") != "usage_limit":
            self._reported_usage_wait = None
            return
        limit_type = str(error.get("limit_type") or "不明")
        resets_at = str(error.get("resets_at") or "")
        key = (session_id, limit_type, resets_at)
        if key == self._reported_usage_wait:
            return
        self._reported_usage_wait = key
        resets = display_time.format_display_iso(resets_at)
        print(f"オーケストレーターの利用上限の解除待ち（{limit_type}）。解除予定: {resets}", flush=True)
        try:
            atomic_write(
                self.directory / "usage-limit-wait.json",
                json.dumps(
                    {
                        "event": "usage_limit_wait",
                        "at": time.time(),
                        "session_id": session_id,
                        "limit_type": limit_type,
                        "resets_at": resets_at or None,
                    },
                    ensure_ascii=False,
                )
                + "\n",
            )
        except OSError as error:
            _report_failure(f"オーケストレーターの利用上限の解除待ちを記録できない: {error}")

    def send(self, session_id: str, text: str) -> str | None:
        return self._send(session_id, text)

    def send_wake(self, session_id: str, text: str, delivery_id: str) -> supervisor_records.WakeResult:
        return supervisor_records.wake_result(self._send(session_id, text, delivery_id))

    def wake_status(self, session_id: str, delivery_id: str) -> supervisor_records.WakeResult:
        try:
            mark = self._wake_mark(session_id, delivery_id)
        except OSError, ValueError:
            mark = None
        if mark == "accepted":
            return supervisor_records.WakeResult.ACCEPTED
        if mark == "not_delivered":
            return supervisor_records.WakeResult.RETRY
        return supervisor_records.WakeResult.UNCONFIRMED

    def _wake_mark(self, session_id: str, delivery_id: str) -> str | None:
        receipt = children.agents_server().delivery(self.supervisor_id, session_id, delivery_id)
        if receipt is None:
            return None
        attempt = delivery_class.wake_attempt(delivery_id)
        if attempt and receipt.get("attempt") != attempt:
            return "unconfirmed"
        return receipt["mark"]

    def _failed_wake(self, result: subprocess.CompletedProcess[str], session_id: str, delivery_id: str) -> str | None:
        classification = delivery_class.parse(result.stdout + "\n" + result.stderr)
        if classification == delivery_class.REJECTED:
            return supervisor_records.UNRESUMABLE
        if classification == delivery_class.RESENDABLE:
            try:
                mark = self._wake_mark(session_id, delivery_id)
            except OSError, ValueError:
                return None
            if mark == "accepted":
                return "reply_duplicate"
            return sv.SEND_FAILED if mark in (None, "not_delivered") else None
        if (
            classification is None
            and result.returncode == 1
            and (
                result.stdout.startswith("追送は未配送です: ")
                or result.stderr.startswith(
                    "失敗: 管理サービスが起動していないため、send_messageを実行していません。管理領域: "
                )
            )
        ):
            return sv.SEND_FAILED
        return None

    def _send(self, session_id: str, text: str, delivery_id: str | None = None) -> str | None:
        arguments = {"session_id": session_id, "prompt": text, "timeout": 120}
        if delivery_id is not None:
            arguments["delivery_id"] = delivery_id
        path = self.directory / "launch" / "send.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(arguments, ensure_ascii=False))
        try:
            self._ensure_service()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _report_failure(f"オーケストレーターへ送れない: {error}")
            return sv.SEND_FAILED
        try:
            result = children.atk(
                ["agents", "send-message", "--arguments-file", str(path)], session_id=self.supervisor_id, timeout=180
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _report_failure(f"オーケストレーターへ送れない: {error}")
            return sv.SEND_FAILED if delivery_id is None else None
        ok, detail = children.outcome(result)
        if not ok:
            _report_failure(f"オーケストレーターへ送れない: {detail}")
            if delivery_id is not None:
                return self._failed_wake(result, session_id, delivery_id)
            rejected = delivery_class.parse(result.stdout + "\n" + result.stderr) == delivery_class.REJECTED
            return supervisor_records.UNRESUMABLE if rejected else sv.SEND_FAILED
        try:
            value = children.json_output(result)
        except ValueError:
            _report_failure("伝言の送信結果を解釈できない")
            return None
        delivery = value.get("delivery") if isinstance(value, dict) else None
        if (
            delivery_id is not None
            and delivery == "reply_failed"
            and self.wake_status(session_id, delivery_id) == supervisor_records.WakeResult.RETRY
        ):
            return sv.SEND_FAILED
        if delivery not in supervisor_records.DELIVERED and isinstance(value, dict):
            detail = json.dumps(
                {key: value[key] for key in ("delivery", "delivery_evidence", "error") if value.get(key) is not None},
                ensure_ascii=False,
            )
            _report_failure(f"伝言の配送が成立していない: {redact_secrets(detail)[:500]}")
        return delivery if isinstance(delivery, str) and delivery else None

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return children.agents_server().journal(self.supervisor_id)

    def read_service_load(self) -> service_load.Snapshot | None:
        try:
            directory = progress_service_load.current_directory(children.environment(self.supervisor_id))
            return service_load.read_current(directory, now=time.time())[1]
        except (OSError, ValueError) as error:
            _report_failure(f"agents_serverの負荷を読めない: {error}")
            return None

    def registered_lanes(self) -> set[str] | None:
        listed = lane_records.list_resources()
        if listed["errors"]:
            _report_failure(f"レーンの登録を読めないため、process-loop/lanes/の片付けを見送る: {listed['errors'][0]}")
            return None
        # process-loop/lanes/のディレクトリは割当識別子で名付ける。  # pyfltr: allow-comment
        # 表示番号は他のレーンが使い回すため照合に使わない。  # pyfltr: allow-comment
        return {str(item["record"]["lane"]) for item in listed["records"] if item["record"].get("lane")}

    def _command_path(self, ident: str, suffix: str) -> pathlib.Path:
        return self.directory / "commands" / f"{ident}.{suffix}"

    def start_command(self, ident: str, key: str, since: float) -> None:
        log = self._command_path(ident, "log")
        log.parent.mkdir(parents=True, exist_ok=True)
        arguments = [
            *(key, "--directory", str(self.directory), "--supervisor-id", self.supervisor_id),
            *("--since", str(since), "--result", str(self._command_path(ident, "json"))),
        ]
        with log.open("wb") as stream:
            process = subprocess.Popen(
                [sys.executable, "-m", "agent_toolkit._atk.loop.periodic_commands", *arguments],
                env=children.environment(self.supervisor_id),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        self._commands[ident] = process
        # 起動し直した後のスーパーバイザーも、子が動いているかを確かめられるようにする。  # pyfltr: allow-comment
        if (identity := ProcessIdentity.of(process.pid)) is not None:
            atomic_write(self._command_path(ident, "process"), json.dumps(identity.payload()))

    def _command_process(self, ident: str) -> ProcessIdentity | None:
        if (process := self._commands.get(ident)) is not None and process.poll() is not None:
            return None
        try:
            identity = ProcessIdentity.parse(json.loads(self._command_path(ident, "process").read_text(encoding="utf-8")))
        except OSError, ValueError:
            return None
        return identity if identity.exists() else None

    def command_result(self, ident: str) -> supervisor_records.CommandResult | supervisor_records.CommandState:
        # 子は結果を書いてから終わるので、動いているかを先に確かめる。  # pyfltr: allow-comment
        running = self._command_process(ident) is not None
        try:
            value = json.loads(self._command_path(ident, "json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return supervisor_records.CommandState.RUNNING if running else supervisor_records.CommandState.LOST
        return supervisor_records.CommandResult(**value)

    def stop_command(self, ident: str) -> None:
        if (identity := self._command_process(ident)) is not None:
            process_tree.stop_tree_by_pid(identity.pid)

    def audit_remotes(self) -> list[place_status.RemoteState]:
        return place_status.remote_states()

    def quota_pressed(self, now: float) -> bool:
        from agent_toolkit._atk.serve import process_loop_status  # noqa: PLC0415

        return process_loop_status.claude_quota_pressed(now)

    def publishing_place(self) -> bool:
        return publication_scope.publishing_place()

    def recover_distribution(self, attempted: set[str]) -> Any:
        from agent_toolkit._atk.loop import dotfiles_update  # noqa: PLC0415
        from agent_toolkit._common import storage_locations  # noqa: PLC0415

        repo = storage_locations.home() / "dotfiles"
        if not (repo / ".git").exists():
            return None
        return dotfiles_update.apply_update(repo, attempted=attempted)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        from agent_toolkit._atk.loop import failure_questions  # noqa: PLC0415

        return failure_questions.open_question(_private_notes.default_private_notes(), proposal, title, context=context)

    def close_failure(self, proposal: str, name: str | None) -> None:
        from agent_toolkit._atk.loop import failure_questions  # noqa: PLC0415

        failure_questions.close_question(_private_notes.default_private_notes(), proposal, name)


def _connection(session_id: str) -> str | None:
    """会話の登録に残る接続の種別。従量課金の接続が止まり続けるかの判定に使う。  pyfltr: allow-comment"""
    record = session_registry.resolve(session_id).resume_info
    if record is None:
        return None
    if record.engine == "codex":
        return codex_connection.recorded_explicit_kind(record.codex_model_provider, record.codex_subscription_provider)
    return record.claude_connection


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def run(*, launched_code: bool = False) -> int:
    if not launched_code and (published := published_root(_ROOT)) is not None and published != _ROOT:
        # 作業ツリーなど公開中の配布物の外から起動したら、ロックを取る前に公開中の配布物へ移る。  # pyfltr: allow-comment
        print(f"公開中の配布物{published}で起動し直す（起動したコードは{_ROOT}）", flush=True)
        _execv(restart_argv(published, sys.argv[1:]))
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(directory / "run.lock")
    restarted = os.environ.pop(RESTARTED_ENV, None) is not None
    try:
        # 起動し直しでは、前のプロセスがロックを手放すまで待つ（Windowsのexecvは新旧が一瞬重なる）。  # pyfltr: allow-comment
        lock.acquire(timeout=_RESTART_LOCK_SECONDS if restarted else 0)
    except Timeout:
        pid = (read_heartbeat(directory) or {}).get("pid", "不明")
        outcome.report_success(f"スーパーバイザーは稼働中（PID {pid}）のため、この起動は何もしない")
        return 0
    try:
        if not restarted:
            # 前の実行へ届いた停止の要求で、PCの再起動の後に止まらないようにする。  # pyfltr: allow-comment
            # 配布物の更新による起動し直しは同じ実行の続きなので、要求を残す。  # pyfltr: allow-comment
            (directory / "stop.json").unlink(missing_ok=True)
        loop = _Loop(directory, launched_code=launched_code)
        if not restarted:
            loop.supervisor.end_failure_pause("スーパーバイザーを起動し直した")
        code, target = loop.run()
    finally:
        lock.release()
    if target is not None:
        os.environ[RESTARTED_ENV] = "1"
        _execv(restart_argv(target, sys.argv[1:]))
    return code


def _execv(argv: list[str]) -> None:
    release_inherited_locks()
    os.execv(argv[0], argv)


class _Loop:
    def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
        self.directory = directory
        self.launched_code = launched_code
        self.ops = AgentsOperations(directory)
        self.supervisor = sv.Supervisor(
            directory, self.ops, state_dir=state_paths.state_dir(), box=_private_notes.default_private_notes()
        )
        self.ops.supervisor_id = self.supervisor.supervisor_id
        # 会話の状態を持つ管理領域を初回に記録し、コードの位置が変わった後もその領域を使う。  # pyfltr: allow-comment
        scope = self.supervisor.state.service_scope
        if scope is None:
            scope = children.current_scope(self.supervisor.supervisor_id)
            self.supervisor.record_service_scope(scope)
        children.pin_service_scope(scope)
        # オーケストレーターと担当はスーパーバイザーの会話IDを呼出元に起動するが、  # pyfltr: allow-comment
        # agents_serverがその会話の状態を書く書込主体は`root.json`とは限らず、  # pyfltr: allow-comment
        # `<スーパーバイザーの会話ID>.json`にもなる。  # pyfltr: allow-comment
        # 待機は自分の書込主体の宛先しか回収しないため、両方の書込主体で待つ。  # pyfltr: allow-comment
        self.waiter = sessions.Waiter(directory / "wait.log")
        self.host_waiter = sessions.Waiter(
            directory / "wait-host.log", status_host=self.supervisor.supervisor_id, retry_absent=False
        )
        self._host_absent_backlog: tuple[str, ...] | None = None
        self._host_started_backlog: tuple[str, ...] | None = None
        self.stopping = False
        self.stop_signal: str | None = None

    def run(self) -> tuple[int, pathlib.Path | None]:
        """終了コードと起動し直し先のroot（起動し直さないならNone）を返す。  pyfltr: allow-comment"""
        identity = ProcessIdentity.of(os.getpid())
        atomic_write(
            self.directory / "runner.json",
            json.dumps({"pid": os.getpid(), "process": identity.payload() if identity else None}),
        )
        self._continue_drain()
        started = time.monotonic()
        try:
            if not self._ensure_service(started):
                print("管理サービスの起動待ちを止める", flush=True)
                return 0, None
        except KeyboardInterrupt:
            print(f"管理サービスの起動待ちを中断した（{time.monotonic() - started:.0f}秒経過）", flush=True)
            return 130, None
        for name in ("SIGTERM", "SIGINT"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._signal)
        current = generation(_ROOT)
        print(f"スーパーバイザーを起動した（{current}、コード {_ROOT}、記録 {self.directory}）", flush=True)
        from agent_toolkit._atk.loop import service  # noqa: PLC0415

        migrated = False
        last_release = -60.0
        last_check = 0.0
        last_generation = time.monotonic()
        last_leases: float | None = None
        try:
            while not self.stopping:
                now = time.monotonic()
                if last_leases is None or now - last_leases >= leases.INTERVAL_SECONDS:
                    last_leases = now
                    self._reconcile_leases()
                    if drain.read(self.directory) is None:
                        _claim_publishers()
                woke = self._poll_waiters()
                if woke or self._requested() or now - last_check >= _CHECK_SECONDS:
                    last_check = now
                    if self.supervisor.step(time.time(), current) == "stop":
                        print("スーパーバイザーを止める", flush=True)
                        return 0, None
                if now - last_release >= 60:
                    last_release = now
                    if not migrated:
                        owned = set()
                        for waiter in (self.waiter, self.host_waiter):
                            if waiter.process is not None and waiter.process.poll() is None:
                                owned.add(waiter.process.pid)
                        try:
                            migrated = service.migrate(owned)
                        except OSError, ValueError, RuntimeError:
                            _report_failure("process-loopのunitを更新できないため、次の点検で再試行する")
                    try:
                        scheduled_release.advance(
                            self.directory,
                            self.ops,
                            self.ops.supervisor_id,
                            time.time(),
                            draining=drain.read(self.directory) is not None,
                        )
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        _report_failure(f"定時便の確認を再試行する: {error}")
                if now - last_generation >= _GENERATION_SECONDS:
                    last_generation = now
                    try:
                        target = restart_target(_ROOT, current, launched_code=self.launched_code)
                    except (OSError, ValueError) as error:
                        # 読む間に配布物のファイルが書き換わると失敗する。  # pyfltr: allow-comment
                        _report_failure(f"配布物の変化を確かめられないため、次の確認で読み直す: {error}")
                    else:
                        if target is not None:
                            return 0, target
                time.sleep(_TICK_SECONDS)
            print(f"{self.stop_signal or 'シグナル'}を受けたためスーパーバイザーを止める", flush=True)
            return 0, None
        finally:
            self.waiter.close()
            self.host_waiter.close()

    def _continue_drain(self) -> None:
        """終了待ちの途中で起動し直した時は続ける。

        止まり始めた後に落ちた時は、サービスの起動し直しなら残る仕事を確かめ直し、
        ユーザーの起動なら再開の操作として記録を消す。  pyfltr: allow-comment
        """
        from agent_toolkit._atk.loop import service  # noqa: PLC0415

        record = drain.read(self.directory)
        if record is None:
            return
        if record.stopping:
            if not service.in_service(os.getpid()):
                drain.clear(self.directory)
                return
            drain.mark_stopping(self.directory, record.at, stopping=False)
        print(f"終了待ちを続ける（解除は{drain.RESUME_COMMAND}）", flush=True)

    def _reconcile_leases(self) -> None:
        # 所有者が終わったWIを戻し、旧版のリースを移す。  # pyfltr: allow-comment
        # 結果はスーパーバイザーの記録へ残す（失敗の警告はreconcileが出す）。  # pyfltr: allow-comment
        result = leases.reconcile(self.supervisor.supervisor_id, datetime.datetime.now(datetime.UTC))
        if result is not None and result.updated:
            print(f"WIの所有の記録を更新した: {', '.join(result.updated)}", flush=True)

    def _ensure_service(self, started: float) -> bool:
        print("管理サービスの起動を確かめている", flush=True)
        done = threading.Event()

        def remind() -> None:
            while not done.wait(_WAIT_NOTICE_SECONDS):
                print(f"管理サービスの起動を待っている（{time.monotonic() - started:.0f}秒経過）", flush=True)

        reminder = threading.Thread(target=remind, daemon=True)
        reminder.start()
        try:
            try:
                children.ensure_service(self.supervisor.supervisor_id)
            except service_distribution.AcceptanceOutsideNamespace as error:
                _report_failure(f"別名前空間にある管理サービスの受付を利用できないため、起動できるまで待つ: {error}")
            else:
                return not self.stopping
        finally:
            done.set()
            reminder.join()
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, self._signal)
        stop = self.directory / "stop.json"
        deadline = time.monotonic() + _CHECK_SECONDS
        while not self.stopping:
            if stop.exists():
                drain.clear(self.directory)
                stop.unlink(missing_ok=True)
                return False
            if time.monotonic() >= deadline:
                try:
                    children.ensure_service(self.supervisor.supervisor_id)
                except service_distribution.AcceptanceOutsideNamespace:
                    deadline = time.monotonic() + _CHECK_SECONDS
                else:
                    return not self.stopping
            time.sleep(_TICK_SECONDS)
        return False

    def _signal(self, number: int, _frame: object) -> None:
        self.stop_signal = signal.Signals(number).name
        self.stopping = True

    def _requested(self) -> bool:
        st = self.supervisor.state
        for until in (st.failure_pause_until, st.launch_wait_until):
            if until is not None and time.time() < until:
                return (self.directory / "stop.json").exists()
        starting = st.pending_handoff is not None or st.orchestrator is None
        if starting and not self.supervisor.retries_at_check_interval():
            return True
        return (self.directory / "stop.json").exists() or (self.directory / "handoff.json").exists()

    def _poll_waiters(self) -> bool:
        if self.supervisor.state.orchestrator is None:
            return False
        supervisor_id = self.supervisor.supervisor_id
        woke = self.waiter.poll(supervisor_id, True)
        return self._poll_host_waiter(supervisor_id) or woke

    def _poll_host_waiter(self, supervisor_id: str) -> bool:
        """`<スーパーバイザーの会話ID>.json`の書込主体に回収できる材料がある間だけ、その書込主体で待つ。

        材料が前回0件で終わった子の起動の時から変わらなければ起動しない（古い登録だけが残る時に、無益な起動と0件の行を繰り返さない）。
        比べる基準は子を起動した時の材料とする。子の終了を拾った時の材料は、子が0件と判定した後に現れた結果を含みうる。
        この待機は0件の終了に再起動の待ちを掛けず（`retry_absent=False`）、材料が変われば次の巡回で起動する。
        pyfltr: allow-comment
        """
        waiter = self.host_waiter
        if waiter.busy():
            return False
        try:
            backlog = children.agents_server().backlog(supervisor_id, f"{supervisor_id}.json")
        except OSError as error:
            _report_failure(f"書込主体{supervisor_id}.jsonの待機の材料を確かめられなかった（次の巡回で確かめ直す）: {error}")
            backlog = ()
        if waiter.exit_code() == sessions.ABSENT:
            self._host_absent_backlog = self._host_started_backlog
        wanted = bool(backlog) and backlog != self._host_absent_backlog
        if wanted:
            self._host_started_backlog = backlog
        return waiter.poll(supervisor_id, wanted)
