"""管理サービスとprocess-loopを、普段の環境から切り離した保存先で実プロセスとして動かす土台。  pyfltr: allow-comment

調べる版の`atk`とMCPの起動部分だけを使い、製品のコードを読み込まない。
担当は、製品が返す担当のIDで指す。会話のIDは、偽のエンジンの記録から探す。
環境は空から作る。普段の会話、ホーム、保存先、systemd、エージェントCLIは、場面の中から参照できない。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping
from typing import Any

import psutil

from agent_toolkit._common import isolated_environment, storage_locations

ENGINE = pathlib.Path(__file__).with_name("chaos_engine.py")
_PASSED = ("LANG", "LC_ALL", "TERM")
_BLOCKED = ("claude", "agy", "opencode", "systemctl", "loginctl", "gh")
"""場面の中では使えない外部の操作。失敗するだけの同名のコマンドを先に置き、普段の環境へ届かせない。  pyfltr: allow-comment"""
type Session = str | Mapping[str, str] | None
_STAGES = ("EXECUTE", "REVIEW", "REVIEW_FAST", "CHORES", "CHORES_FAST", "ORCHESTRATE", "WRITE")
_SCAN_SECONDS = 0.05


class SceneFailed(AssertionError):
    """守る条件が破れた。  pyfltr: allow-comment"""


class NotReady(RuntimeError):
    """場面の準備ができなかった。条件の成否は分からない。  pyfltr: allow-comment"""


def until[T](check: Callable[[], T], seconds: float, what: str, error: type[Exception] = NotReady) -> T:
    deadline = time.monotonic() + seconds
    while not (value := check()):
        if time.monotonic() > deadline:
            raise error(f"{seconds:.0f}秒待っても成り立たない: {what}")
        time.sleep(_SCAN_SECONDS)
    return value


class Host:
    """委譲元の会話。MCPの接続を1本持つ。  pyfltr: allow-comment"""

    def __init__(self, world: World, session: str | Mapping[str, str]) -> None:
        self.world = world
        self.session = session
        self.process = subprocess.Popen(
            world.python("scripts/launch.py", "agent_toolkit/agents_server_mcp.py"),
            cwd=world.work,
            env=world.environment(session),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=(world.logs / "mcp.err").open("ab"),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._answers: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._next = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()
        self.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.1.355"}},
            seconds=180,
        )
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            message = json.loads(line)
            if (answers := self._answers.get(message.get("id"))) is not None and "method" not in message:
                answers.put(message)

    def _write(self, message: Mapping[str, Any]) -> None:
        assert self.process.stdin is not None
        with self._lock:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.process.stdin.flush()

    def request(self, method: str, params: Mapping[str, Any], seconds: float = 120) -> dict[str, Any]:
        with self._lock:
            self._next += 1
            ident = self._next
        self._answers[ident] = queue.Queue()
        self._write({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        try:
            return self._answers[ident].get(timeout=seconds)
        except queue.Empty:
            raise NotReady(f"{method}の応答が{seconds:.0f}秒届かない") from None

    def tool(self, name: str, arguments: Mapping[str, Any], seconds: float = 120) -> dict[str, Any]:
        answer = self.request("tools/call", {"name": name, "arguments": arguments}, seconds)
        if "error" in answer:
            return {"is_error": True, "text": json.dumps(answer["error"], ensure_ascii=False)}
        result = answer["result"]
        text = "\n".join(part.get("text", "") for part in result.get("content", []))
        structured = result.get("structuredContent")
        body = structured if isinstance(structured, dict) else {}
        return {**body, "is_error": bool(result.get("isError")), "text": text}

    def close(self) -> None:
        with contextlib.suppress(OSError):
            assert self.process.stdin is not None
            self.process.stdin.close()
        try:
            self.process.wait(20)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()


class World:
    """1つの場面が使う隔離した環境。`plugin`は調べる版の`agent-toolkit`。  pyfltr: allow-comment"""

    def __init__(self, plugin: pathlib.Path, root: pathlib.Path, shared: World | None = None) -> None:
        self.plugin = plugin.resolve()
        self.root = root.resolve()
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.logs = self.root / "logs"
        self.faults = self.root / "faults"
        self.storage = self.root / "storage"
        self.hosts: list[Host] = []
        self._supervisor: subprocess.Popen[bytes] | None = None
        self._base = self._environment()
        for path in (self.home, self.work, self.logs, self.faults, self.storage, self.root / "tmp", self.root / "bin"):
            path.mkdir(parents=True, exist_ok=True)
        self._commands()
        self.remote = self.root / "notes-remote.git"
        self._notes(shared)

    def _environment(self) -> dict[str, str]:
        variables = {name: value for name in _PASSED if (value := os.environ.get(name)) is not None}
        variables.update(isolated_environment.directory_variables(self.root))
        # 普段の環境では、保存先の指定の有無によらず同じ場所になる。  # pyfltr: allow-comment
        # 違えると、管理サービス自身の判定だけが別の場所を読む。  # pyfltr: allow-comment
        for name, directory in (("CONFIG", "config"), ("CACHE", "cache"), ("DATA", "data"), ("STATE", "state")):
            variables[f"XDG_{name}_HOME"] = str(self.storage / directory)
        mise = storage_locations.mise_directories()
        shims = str(pathlib.Path(mise["MISE_DATA_DIR"]) / "shims")
        real_home = str(pathlib.Path.home())
        search = [part for part in os.environ["PATH"].split(os.pathsep) if part != shims and not part.startswith(real_home)]
        uv = next(
            (
                path
                for part in os.environ["PATH"].split(os.pathsep)
                if (path := pathlib.Path(part, "uv")).is_file() and part != shims
            ),
            None,
        )
        if uv is None:
            raise NotReady("miseのshimではないuvがPATHにない")
        self._uv = uv.resolve()
        variables.update(
            {
                "PATH": os.pathsep.join((str(self.root / "bin"), *search)),
                "TMPDIR": str(self.root / "tmp"),
                "AGENT_TOOLKIT_STORAGE_ROOT": str(self.storage),
                "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                "CODEX_HOME": str(self.home / ".codex"),
                "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "UV_CACHE_DIR": _host("uv", "cache", "dir"),
                "UV_PYTHON_INSTALL_DIR": _host("uv", "python", "dir"),
                # ほかの作業の負荷で同時に動く数を絞ると、担当どうしが重ならない。  # pyfltr: allow-comment
                "AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY": "off",
                **{f"AGENT_TOOLKIT_CONFIG_{stage}_MODEL": "codex:chaos/low" for stage in _STAGES},
                "CHAOS_LOG": str(self.logs / "engine.jsonl"),
                "CHAOS_FAULTS": str(self.faults),
            }
        )
        return variables

    def _commands(self) -> None:
        binaries = self.root / "bin"
        _script(binaries / "codex", f'exec "{pathlib.Path(sys.executable).resolve()}" "{ENGINE}" "$@"')
        for name in _BLOCKED:
            _script(binaries / name, f'echo "{name} $*" >> "{self.logs}/blocked.log"\nexit 1')
        # 担当の中から場面を動かすと、製品は常駐をscope経由で始める。systemdへ頼まず、直に始める。  # pyfltr: allow-comment
        _script(binaries / "systemd-run", 'while [ "$1" != "--" ]; do [ $# -gt 0 ] || exit 1; shift; done\nshift\nexec "$@"')
        for name in ("uv", "uvx"):
            (binaries / name).symlink_to(self._uv.with_name(name))

        _script(binaries / "atk", f'exec "{self.plugin}/scripts/atk" "$@"')

    def _notes(self, shared: World | None) -> None:
        notes = self._base[storage_locations.PRIVATE_NOTES_ENV]
        commands = [
            ["git", "config", "--global", "user.name", "chaos"],
            ["git", "config", "--global", "user.email", "chaos@example.invalid"],
        ]
        if shared is None:
            commands += [
                ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(self.remote)],
                ["git", "init", "--quiet", "--initial-branch=main", notes],
                ["git", "-C", notes, "remote", "add", "origin", str(self.remote)],
                ["git", "-C", notes, "commit", "--quiet", "--allow-empty", "-m", "init"],
                ["git", "-C", notes, "push", "--quiet", "--set-upstream", "origin", "main"],
            ]
        else:
            # 別のホストの役。送り先だけを共有し、リンクを外している間は送り先と通信できない。  # pyfltr: allow-comment
            self.remote.symlink_to(shared.remote)
            commands.append(["git", "clone", "--quiet", str(self.remote), notes])
        for command in commands:
            subprocess.run(command, env=self._base, cwd=self.work, check=True, capture_output=True)

    @contextlib.contextmanager
    def offline(self) -> Generator[None]:
        """別のホストの役が、WIの送り先へ届かない間を作る。  pyfltr: allow-comment"""
        target = self.remote.readlink()
        self.remote.unlink()
        try:
            yield
        finally:
            self.remote.symlink_to(target)

    def environment(self, session: Session = None) -> dict[str, str]:
        """`session`は、人の会話のIDか、`inside`が返す担当の環境。省くと会話の外の端末にする。  pyfltr: allow-comment"""
        if isinstance(session, str):
            session = {"CLAUDE_CODE_SESSION_ID": session, "CLAUDECODE": "1", "AI_AGENT": "claude-code"}
        return {**self._base, **(session or {})}

    def python(self, script: str, *arguments: str) -> list[str]:
        launch = [str(self.root / "bin" / "uv"), "run", "--no-config", "--no-project", "--python", "3.15", "python"]
        return [*launch, str(self.plugin / script), *arguments]

    def atk(self, *arguments: str, session: Session = None, seconds: float = 120) -> tuple[int, str]:
        with self.spawn(*arguments, session=session) as process:
            try:
                out, _ = process.communicate(timeout=seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                out, _ = process.communicate()
                return -1, out
        return process.returncode, out

    def atk_command(self, *arguments: str) -> list[str]:
        entry = str(self.plugin / "agent_toolkit" / "atk.py")
        return self.python("scripts/launch.py", "--prepare-if-missing", entry, *arguments)

    def spawn(self, *arguments: str, session: Session = None) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self.atk_command(*arguments),
            cwd=self.work,
            env=self.environment(session),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def prepare(self) -> None:
        code, out = self.atk("info", seconds=300)
        if code != 0 or str(self.storage) not in out and str(self.root) not in out:
            raise NotReady(f"隔離した環境で`atk info`が動かない（終了{code}）: {out[-2000:]}")

    def host(self, session: Session = None) -> Host:
        host = Host(self, session or str(uuid.uuid4()))
        self.hosts.append(host)
        return host

    def engine(self, event: str | None = None) -> list[dict[str, Any]]:
        try:
            lines = (self.logs / "engine.jsonl").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        rows = [json.loads(line) for line in lines]
        return [row for row in rows if event is None or row["event"] == event]

    def turns(self, worker: str) -> list[dict[str, Any]]:
        return [row for row in self.engine("turn") if row["worker"] == worker]

    def finish(self, worker: str) -> None:
        """担当の今のturnを、決めた時間を待たずに終える。  pyfltr: allow-comment"""
        turns = len(self.engine("turn-end"))
        (self.faults / f"end-{worker}").touch()
        until(lambda: len(self.engine("turn-end")) > turns, 30, "turnの終わり")

    def inside(self, worker: str) -> dict[str, str]:
        """担当の中で動くコマンドの環境。担当のCLIが受け取った環境に、Codexがシェルへ足すものを足す。  pyfltr: allow-comment"""
        latest = self.turns(worker)[-1]
        return {**psutil.Process(latest["pid"]).environ(), "CODEX_CI": "1", "CODEX_THREAD_ID": latest["thread"]}

    def inner_host(self, worker: str) -> Host:
        """担当の会話の中のMCP。Codexは会話IDを渡さず、起動の依頼で指定された環境変数を足す。  pyfltr: allow-comment"""
        environment = psutil.Process(self.turns(worker)[-1]["pid"]).environ()
        added = next(row["env"] for row in reversed(self.engine("mcp")) if row["worker"] == worker)
        return self.host({**environment, **added})

    def supervise(self) -> str:
        """process-loopを動かし、最初のオーケストレーターのIDを返す。求めるまでturnを終えない。  pyfltr: allow-comment"""
        (self.faults / "plan").write_text('{"sleep": 900}', encoding="utf-8")
        self._launch_supervisor()
        try:
            return self._recorded(until(self.orchestrators, 400, "オーケストレーターの起動")[0])
        except NotReady as error:
            error.add_note((self.logs / "run.log").read_text(encoding="utf-8")[-3000:])
            raise

    def _launch_supervisor(self) -> None:
        with (self.logs / "run.log").open("ab") as stream:
            self._supervisor = subprocess.Popen(
                self.atk_command("wi", "process-loop", "run", "--launched-code"),
                cwd=self.work,
                env=self.environment(),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )

    def stopped(self, seconds: float) -> int:
        """停止を求めたスーパーバイザーの終了コード。  pyfltr: allow-comment"""
        assert self._supervisor is not None
        return self._supervisor.wait(seconds)

    def restart_supervisor(self) -> None:
        """スーパーバイザーを後始末の機会を与えずに止め、起動し直す。担当とオーケストレーターは残す。  pyfltr: allow-comment"""
        assert self._supervisor is not None
        with contextlib.suppress(psutil.Error):
            tree = [self._supervisor, *psutil.Process(self._supervisor.pid).children(recursive=True)]
            for process in tree:
                if self._keeps(process):
                    continue
                with contextlib.suppress(psutil.Error):
                    process.kill()
        self._supervisor.wait()
        self._launch_supervisor()

    @staticmethod
    def _keeps(process: psutil.Process | subprocess.Popen[bytes]) -> bool:
        """スーパーバイザーが起動した担当のプロセスか。systemdの下では別のスコープに残る。  pyfltr: allow-comment"""
        with contextlib.suppress(psutil.Error):
            command = " ".join(psutil.Process(process.pid).cmdline())
            return "_agents_server.runner" in command or "_agents_server.steward" in command or "app-server" in command
        return False

    def _recorded(self, worker: str) -> str:
        """記録の前に操作すると、オーケストレーターの操作と見なされない。  pyfltr: allow-comment"""
        until(lambda: worker in self.atk("wi", "process-loop", "status", "--local")[1], 120, "オーケストレーターの記録")
        return worker

    def rotate(self, current: str) -> str:
        """オーケストレーターに交代を申し出させ、次のオーケストレーターのIDを返す。  pyfltr: allow-comment"""
        note = self.work / "handoff.md"
        note.write_text("# 引き継ぎ\n\n続きを行う。\n", encoding="utf-8")
        code, out = self.atk("wi", "process-loop", "handoff", "--file", str(note), session=self.inside(current))
        if code != 0:
            raise NotReady(f"交代を申し出られない（終了{code}）: {out[-2000:]}")
        before = len(self.orchestrators())
        self.finish(current)
        until(lambda: len(self.orchestrators()) > before, 200, "オーケストレーターの交代")
        return self._recorded(self.orchestrators()[-1])

    def kill_all(self, host: Host) -> None:
        """委譲元のMCP、管理サービス、担当のCLIを、後始末の機会を与えずに強制終了する。  pyfltr: allow-comment"""
        host.kill()
        while left := self.processes():
            for process in left:
                with contextlib.suppress(psutil.Error):
                    process.kill()
            time.sleep(_SCAN_SECONDS)

    def interrupt_service(self, host: Host) -> None:
        """管理サービスを終えさせ、委譲元のMCPも強制終了する。担当のプロセスは残す。  pyfltr: allow-comment"""
        for process in self.services():
            process.send_signal(signal.SIGINT)
        until(lambda: not self.services(), 60, "管理サービスの終了")
        host.kill()

    def git(self, *arguments: str, at: pathlib.Path) -> str:
        command = ["git", "-C", str(at), *arguments]
        return subprocess.run(
            command, env=self._base, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
        ).stdout

    def orchestrators(self) -> list[str]:
        """起動したオーケストレーターのIDを、起動した順に返す。  pyfltr: allow-comment"""
        started = {row["worker"] for row in self.engine("turn")}
        rows = [row["worker"] for row in self.engine("thread") if str(row["cwd"]).endswith("/process-loop/supervisor/work")]
        return [worker for worker in rows if worker in started]

    def repository(self) -> pathlib.Path:
        """WIの対象にするリポジトリを作る。送り先も場面の中に置く。  pyfltr: allow-comment"""
        path = self.root / "target"
        remote = str(self.root / "target.git")
        for command in (
            ["git", "init", "--quiet", "--bare", "--initial-branch=main", remote],
            ["git", "init", "--quiet", "--initial-branch=main", str(path)],
            ["git", "-C", str(path), "remote", "add", "origin", "https://github.com/example/chaos"],
            ["git", "-C", str(path), "config", "remote.origin.pushurl", remote],
            ["git", "-C", str(path), "config", "protocol.https.allow", "never"],
            ["git", "-C", str(path), "commit", "--quiet", "--allow-empty", "-m", "init"],
            ["git", "-C", str(path), "push", "--quiet", "--set-upstream", "origin", "main"],
        ):
            subprocess.run(command, env=self._base, cwd=self.work, check=True, capture_output=True)
        return path

    def item(self, repository: pathlib.Path, title: str) -> str:
        """AWIを1件投入し、ファイル名を返す。  pyfltr: allow-comment"""
        body = self.work / "body.md"
        body.write_text(f"# {title}\n\n## 反映内容\n\n- {title}\n", encoding="utf-8")
        code, out = self.atk("wi", "add", "--target-repo", str(repository), "--body-file", str(body))
        if code != 0 or (name := re.search(r"\d{8}-\d{6}-\d{3}\.md", out)) is None:
            raise NotReady(f"WIを投入できない（終了{code}）: {out[-2000:]}")
        return name[0]

    def processes(self) -> list[psutil.Process]:
        """この場面の環境で動くプロセスだけを、環境変数の保存先で見分けて返す。  pyfltr: allow-comment"""
        found = []
        for process in psutil.process_iter():
            with contextlib.suppress(psutil.Error, OSError):
                if process.environ().get("CHAOS_LOG") == self._base["CHAOS_LOG"]:
                    found.append(process)
        return found

    def services(self) -> list[psutil.Process]:
        return self._running(lambda command: "/services/agents-server" in command and "--agents-service" not in command)

    def runners(self) -> list[psutil.Process]:
        """担当ごとのプロセスと、それを起動する常駐。  pyfltr: allow-comment"""
        modules = ("agent_toolkit._agents_server.runner", "agent_toolkit._agents_server.steward")
        return self._running(lambda command: any(module in command for module in modules))

    def _running(self, match: Callable[[str], bool]) -> list[psutil.Process]:
        found = []
        for process in self.processes():
            with contextlib.suppress(psutil.Error):
                if match(" ".join(process.cmdline())):
                    found.append(process)
        return found

    def close(self) -> None:
        """自分で起動したものを、残らず止める。  pyfltr: allow-comment"""
        if self._supervisor is not None:
            self._supervisor.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._supervisor.wait(30)
        for host in self.hosts:
            host.close()
        for process in self.processes():
            with contextlib.suppress(psutil.Error):
                process.terminate()
        with contextlib.suppress(NotReady):
            until(lambda: not self.processes(), 15, "終了")
        while left := self.processes():
            for process in left:
                with contextlib.suppress(psutil.Error):
                    process.kill()
            time.sleep(_SCAN_SECONDS)


def _script(path: pathlib.Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _host(*command: str) -> str:
    return subprocess.run(
        command, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
    ).stdout.strip()


@contextlib.contextmanager
def world(plugin: pathlib.Path, root: pathlib.Path, *, shared: World | None = None, keep: bool = False) -> Generator[World]:
    current = World(plugin, root, shared)
    try:
        current.prepare()
        yield current
    finally:
        current.close()
        if not keep:
            shutil.rmtree(root)
