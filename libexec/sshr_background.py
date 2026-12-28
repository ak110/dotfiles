# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///

import contextlib
import ctypes
import io
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading

# `bin/sshr`と`bin/sshr.cmd`の判定と合わせる。 pyfltr: allow-comment(連動先)
_NOT_BACKGROUND = 200
_RETRY_SECONDS = 5
_OPENED = b"\0opened\n"
# `ssh`のログレベルをDEBUG1にすると増える行。 pyfltr: allow-comment(外部制約)
_LOG_ONLY = (b"debug1: ", b"debug2: ", b"debug3: ", b"Authenticated to ", b"Transferred: ", b"Bytes per second: ")
_WINDOWS = sys.platform == "win32"
# `bin/sshr`と`bin/sshr.cmd`が再接続せずに終わる終了コードとそろえる。 pyfltr: allow-comment(連動先)
_FINISHED = {0} if _WINDOWS else {0, 130, 143}
# ssh(1)で値を取るオプション。 pyfltr: allow-comment(外部制約)
_VALUE_LETTERS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def _split(arguments: list[str]) -> tuple[list[str], set[str]]:
    kept: list[str] = []
    letters: set[str] = set()
    has_host = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--" or (has_host and (argument == "-" or not argument.startswith("-"))):
            break
        index += 1
        if argument == "-" or not argument.startswith("-"):
            has_host = True
            kept.append(argument)
            continue
        option = "-"
        takes_next = False
        for position, letter in enumerate(argument[1:], start=1):
            letters.add(letter)
            if letter in _VALUE_LETTERS:
                option += argument[position:]
                takes_next = position == len(argument) - 1
                break
            # `-q`は、開通を知らせるログも消す。 pyfltr: allow-comment(外部制約)
            if letter not in "fq":
                option += letter
        if option != "-":
            kept.append(option)
        if takes_next:
            kept += arguments[index : index + 1]
            index += 1
    return kept + arguments[index:], letters


def _say(message: str) -> None:
    print(f"[sshr] {message}", file=sys.stderr, flush=True)


def _stop_command(pid: int) -> list[str]:
    return ["taskkill", "/PID", str(pid), "/T", "/F"] if _WINDOWS else ["kill", str(pid)]


def _terminate_owned(process: subprocess.Popen[bytes]) -> None:
    process.terminate()


def _start(arguments: list[str]) -> int:
    kept, letters = _split(arguments)
    if "f" not in letters:
        return _NOT_BACKGROUND
    if letters & {"E", "y"}:
        _say("-f と -E・-y は一緒に使えません（開通を ssh のログで確かめるため）。-E・-y を外してください。")
        return 255
    ssh = shutil.which("ssh")
    if ssh is None:
        _say("ssh が見つかりません。OpenSSH を導入してください。")
        return 127
    resolved = subprocess.run([ssh, "-G", "-f", *kept], stdin=subprocess.DEVNULL, capture_output=True, check=False)
    if resolved.returncode != 0:
        sys.stderr.buffer.write(resolved.stderr)
        return resolved.returncode
    config = {line.split(b" ", 1)[0].decode(errors="replace") for line in resolved.stdout.splitlines()}

    # `ssh`は先に書いた指定を優先する。接続を共有すると、`ssh`は別のプロセスに接続を任せて終わる。 pyfltr: allow-comment(外部制約)
    forced = ["ExitOnForwardFailure=yes", "ControlPath=none", "ControlPersist=no"]
    if "forkafterauthentication" in config:
        forced.append("ForkAfterAuthentication=no")
    if "M" not in letters:
        forced.append("ControlMaster=yes")
    has_command = "N" not in letters and b"sessiontype none" not in resolved.stdout.splitlines()
    keeps_stdout = has_command and not sys.stdout.isatty()
    flags = {"remote": "remoteforward" in config, "verbose": "v" in letters, "stdout": keeps_stdout, "command": has_command}
    command = [
        # uvが作る一時の環境のPythonは、`update-dotfiles`のキャッシュの消去で消える。 pyfltr: allow-comment(外部制約)
        getattr(sys, "_base_executable", sys.executable),
        os.path.abspath(__file__),
        "--supervise",
        ",".join(name for name, enabled in flags.items() if enabled),
        ssh,
        *(part for option in forced for part in ("-o", option)),
        *kept,
    ]
    interrupted: queue.SimpleQueue[None] = queue.SimpleQueue()
    previous = signal.signal(signal.SIGINT, lambda *_: interrupted.put(None))
    supervisor = None
    try:
        try:
            supervisor = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=None if keeps_stdout else subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        finally:
            signal.signal(signal.SIGINT, previous)
        if not interrupted.empty():
            raise KeyboardInterrupt
        return _await_open(supervisor, has_command=has_command)
    except BaseException:
        if supervisor is not None and supervisor.poll() is None:
            if _WINDOWS:
                subprocess.run(_stop_command(supervisor.pid), capture_output=True, check=False)
            else:
                _terminate_owned(supervisor)
            supervisor.wait()
        raise


def _await_open(supervisor: subprocess.Popen[bytes], *, has_command: bool) -> int:
    assert supervisor.stderr is not None
    result: queue.SimpleQueue[bool | OSError] = queue.SimpleQueue()
    threading.Thread(target=_relay, args=(supervisor.stderr, result), daemon=True).start()
    # Windowsでは、読み取りや期限のない待機をCtrl+Cで中断できない。 pyfltr: allow-comment(外部制約)
    while True:
        with contextlib.suppress(queue.Empty):
            opened = result.get(timeout=0.2)
            break
    if isinstance(opened, OSError):
        raise opened
    if not opened:
        code = supervisor.wait()
        if code != 0:
            _say(f"接続できませんでした (exit={code})。")
        return code
    _say("接続しました。切断されたら裏で再接続します（入力の要らない認証が必要です）。")
    if has_command:
        _say("再接続のたびに、接続先のコマンドをもう一度実行します。")
    search = "タスクマネージャーのコマンドライン列で sshr_background を探す" if _WINDOWS else "pgrep -af sshr_background"
    _say(f"終了するには: {' '.join(_stop_command(supervisor.pid))}（番号の調べ方: {search}）")
    return 0


def _relay(stream: io.BufferedIOBase, result: queue.SimpleQueue[bool | OSError]) -> None:
    try:
        with stream:
            for line in stream:
                if line == _OPENED:
                    result.put(True)
                    return
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()
        result.put(False)
    except OSError as error:
        result.put(error)


class _Supervisor:
    def __init__(self, flags: list[str], command: list[str]) -> None:
        self._flags = flags
        self._command = command
        self._stdout = None if "stdout" in flags else subprocess.DEVNULL
        self._ssh: subprocess.Popen[bytes] | None = None
        self._opened = False
        # `threading.Event`は、待機中のシグナルハンドラーからの通知で固まりうる。 pyfltr: allow-comment(外部制約)
        self._stop: queue.SimpleQueue[None] = queue.SimpleQueue()

    def run(self) -> int:
        # 初回の`ssh`は端末につながったままなので、後のCtrl+Cも届く。無視の設定は子に引き継がれる。 pyfltr: allow-comment(外部制約)
        if sys.platform == "win32":
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)
        else:
            for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTSTP):
                signal.signal(number, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, lambda *_: self._request_stop())
        code = self._connect_first()
        while self._opened and code not in _FINISHED and self._stop.empty():
            with contextlib.suppress(queue.Empty):
                self._stop.get(timeout=_RETRY_SECONDS)
                break
            code = self._reconnect()
        return code

    def _request_stop(self) -> None:
        self._stop.put(None)
        if self._ssh is not None:
            _terminate_owned(self._ssh)

    def _wait(self, ssh: subprocess.Popen[bytes]) -> int:
        self._ssh = ssh
        if not self._stop.empty():
            _terminate_owned(ssh)
        code = ssh.wait()
        return code if _WINDOWS or code >= 0 else 128 - code

    def _connect_first(self) -> int:
        ssh = subprocess.Popen(
            [self._command[0], "-o", "LogLevel=DEBUG1", *self._command[1:]],
            stdin=subprocess.DEVNULL,
            stdout=self._stdout,
            stderr=subprocess.PIPE,
        )
        reader = threading.Thread(target=self._watch, args=(ssh,), daemon=True)
        reader.start()
        code = self._wait(ssh)
        # ProxyCommandの子は、`ssh`の終了後も標準エラーを開いたままにすることがある。 pyfltr: allow-comment(外部制約)
        reader.join(5)
        # Windowsの`ssh`は、端末のウィンドウを閉じて接続を失った時も0で終わる。 pyfltr: allow-comment(外部制約)
        return 255 if _WINDOWS and self._opened and code == 0 and "command" not in self._flags else code

    def _watch(self, ssh: subprocess.Popen[bytes]) -> None:
        assert ssh.stderr is not None
        # `-R`の受け付けの応答は、対話の開始より後に届く。 pyfltr: allow-comment(外部制約)
        marker = b"all expected forwarding replies received" if "remote" in self._flags else b"Entering interactive session."
        for line in ssh.stderr:
            if self._opened:
                continue
            is_debug = line.startswith(_LOG_ONLY)
            is_opened = is_debug and line.rstrip().endswith(marker)
            try:
                if "verbose" in self._flags or not is_debug:
                    os.write(2, line)
                if is_opened:
                    os.write(2, _OPENED)
            except OSError:
                _terminate_owned(ssh)
                return
            if is_opened:
                self._opened = True
                self._detach()

    def _detach(self) -> None:
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 2) if "stdout" in self._flags else (0, 1, 2):
            os.dup2(null, descriptor)
        os.close(null)
        if sys.platform == "win32":
            ctypes.windll.kernel32.FreeConsole()
        else:
            os.setsid()

    def _reconnect(self) -> int:
        # BatchModeは、ProxyJumpで起動される`ssh`には引き継がれない。 pyfltr: allow-comment(外部制約)
        environment = os.environ | {"SSH_ASKPASS": os.devnull, "SSH_ASKPASS_REQUIRE": "force"}
        return self._wait(
            subprocess.Popen(
                [self._command[0], "-o", "BatchMode=yes", *self._command[1:]],
                stdin=subprocess.DEVNULL,
                stdout=self._stdout,
                stderr=subprocess.DEVNULL,
                env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        )


def _main() -> int:
    if sys.argv[1:2] == ["--supervise"]:
        return _Supervisor(sys.argv[2].split(","), sys.argv[3:]).run()
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    try:
        return _start(sys.argv[1:])
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        with open(os.devnull, "wb") as null:
            os.dup2(null.fileno(), 2)
        return 1


if __name__ == "__main__":
    sys.exit(_main())
