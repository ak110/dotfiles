"""hookの本体を、起動部分の処理系から`exec`せずに分岐した子で実行する。  pyfltr: allow-comment

hookはツール呼び出しのたびに起動部分（`scripts/launch.py`）と本体（`hook.py`）の2つのPythonを起動していた。
共有依存環境のPythonは起動部分と同じ処理系の実体を指すため、起動部分が`fork`した子で依存環境へ切り替えて本体を実行すれば、
2つ目の処理系の起動と標準ライブラリの読み込みを省ける。子は新しいセッションに置き、起動部分の時間上限・シグナルの転送・
プロセス群の回収・標準エラーの中継を`exec`する場合と同じ形で受ける。
起動部分は標準ライブラリだけで動くため、本モジュールも標準ライブラリだけを使う。
2026-12-08のeuryaleでの交互の計測（各11〜15回の中央値）で、1回のCPU秒は何もしない呼び出しで0.207から0.172へ、
pretooluseで0.263から0.207へ、posttooluseで0.355から0.268へ下がった。
"""

import contextlib
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, cast


def environment_site_packages(python: Path, environment: Path) -> Path | None:
    """`python`が起動中の処理系と同じ実体なら、共有依存環境`environment`のsite-packagesを返す。  pyfltr: allow-comment

    POSIXで`fork`・`pidfd_open`を使えないとき、処理系の実体か版が違うとき、他のスレッドが動いているときは`None`を返し、
    呼び出し元は従来どおり子のPythonを起動する。
    """
    if os.name == "nt" or not hasattr(os, "fork") or not hasattr(os, "pidfd_open") or threading.active_count() != 1:
        return None
    try:
        if python.resolve() != Path(sys.executable).resolve():
            return None
    except OSError:
        return None
    site_packages = environment / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    return site_packages if site_packages.is_dir() else None


class ForkedProcess:
    def __init__(self, pid: int, stderr: BinaryIO | None) -> None:
        self.pid = pid
        self.stderr = stderr
        self.returncode: int | None = None
        self._pidfd = os.pidfd_open(pid)

    def poll(self) -> int | None:
        if self.returncode is None:
            waited, status = os.waitpid(self.pid, os.WNOHANG)
            if waited == self.pid:
                self.returncode = os.waitstatus_to_exitcode(status)
                os.close(self._pidfd)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        while (code := self.poll()) is None:
            remaining = None if deadline is None else max(deadline - time.monotonic(), 0)
            if remaining == 0:
                raise subprocess.TimeoutExpired([str(self.pid)], timeout or 0)
            poller = select.poll()
            poller.register(self._pidfd, select.POLLIN)
            poller.poll(None if remaining is None else max(int(remaining * 1000), 1))
        return code

    def send_signal(self, signum: int) -> None:
        if self.poll() is None:
            os.kill(self.pid, signum)

    def kill(self) -> None:
        import signal

        self.send_signal(signal.SIGKILL)


def start(
    python: Path,
    arguments: list[str],
    environment: dict[str, str],
    site_packages: Path,
    *,
    stdin: BinaryIO,
    cwd: Path,
    pass_fds: tuple[int, ...],
) -> ForkedProcess:
    """`arguments`（`[python, スクリプト, 引数...]`）を、依存環境へ切り替えた子で実行する。  pyfltr: allow-comment

    子は`subprocess.Popen(..., start_new_session=True, stderr=PIPE)`で起動した場合と同じく、新しいセッションに置き、
    標準入力を`stdin`、作業ディレクトリを`cwd`、標準エラーを返り値の`stderr`へつなぐ。
    `pass_fds`（使用ロック）は分岐で子も持つため、親が強制終了されても子が使う間は依存環境の回収を防ぐ。
    """
    del pass_fds
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_end)
        _run_child(python, arguments, environment, site_packages, stdin=stdin.fileno(), cwd=cwd, stderr=write_end)
    os.close(write_end)
    return ForkedProcess(pid, os.fdopen(read_end, "rb"))


def _run_child(
    python: Path,
    arguments: list[str],
    environment: dict[str, str],
    site_packages: Path,
    *,
    stdin: int,
    cwd: Path,
    stderr: int,
) -> NoReturn:
    # 子は親のスタックを巻き戻さず（使用ロックの解放は親だけが行う）、必ずos._exitで終える。  pyfltr: allow-comment
    code = 1
    try:
        os.setsid()
        os.dup2(stdin, 0)
        os.dup2(stderr, 2)
        os.close(stderr)
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(environment)
        _enter_environment(python, Path(arguments[1]), environment, site_packages)
        code = _run_script(Path(arguments[1]), arguments[2:])
    except BaseException:  # noqa: BLE001 -- 子の失敗は標準エラーへ書いて終了状態で返す
        import traceback

        traceback.print_exc()
    finally:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        os._exit(code)


def _enter_environment(python: Path, script: Path, environment: dict[str, str], site_packages: Path) -> None:
    """依存環境のPythonで`script`を起動した時と同じ`sys.path`・接頭辞・実行ファイルへ切り替える。  pyfltr: allow-comment"""
    import site

    base = Path(sys.base_prefix)
    standard = [entry for entry in sys.path if entry and _is_standard_library(Path(entry), base)]
    python_path = [entry for entry in environment.get("PYTHONPATH", "").split(os.pathsep) if entry]
    sys.path[:] = [str(script.parent), *python_path, *standard]
    venv = str(site_packages.parents[2])
    sys.prefix = sys.exec_prefix = venv
    sys.executable = str(python)
    site.PREFIXES[:] = [venv]
    site.ENABLE_USER_SITE = False
    site.addsitedir(str(site_packages))
    # 起動部分が読んだ配布物のモジュールは起動部分の環境で状態を持ちうるため、本体に読み直させる。  pyfltr: allow-comment
    for name in [name for name in sys.modules if name == "agent_toolkit" or name.startswith("agent_toolkit.")]:
        del sys.modules[name]
    stdin = sys.stdin
    sys.stdin = sys.__stdin__ = open(  # noqa: SIM115 -- 処理系の標準入力と同じく終了まで開いたままにする
        0, encoding=getattr(stdin, "encoding", None), errors=getattr(stdin, "errors", None), closefd=False
    )
    stderr = sys.stderr
    sys.stderr = sys.__stderr__ = open(  # noqa: SIM115 -- 標準エラーを付け替えたfdから開き直す
        2,
        "w",
        encoding=getattr(stderr, "encoding", None),
        errors=getattr(stderr, "errors", None),
        closefd=False,
        buffering=1,
    )


def _is_standard_library(entry: Path, base: Path) -> bool:
    return entry.is_relative_to(base) and "site-packages" not in entry.parts


def _run_script(script: Path, arguments: list[str]) -> int:
    from importlib.machinery import SourceFileLoader
    from types import ModuleType

    sys.argv[:] = [str(script), *arguments]
    code = 0
    try:
        # `runpy.run_path`は毎回コンパイルするため、importと同じ形でコンパイル結果を再利用する。  pyfltr: allow-comment
        compiled = SourceFileLoader("__main__", str(script)).get_code("__main__")
        assert compiled is not None
        module = ModuleType("__main__")
        module.__file__ = str(script)
        sys.modules["__main__"] = module
        exec(compiled, module.__dict__)  # noqa: S102 -- 起動対象のスクリプトを処理系と同じく実行する
    except SystemExit as exc:
        code = _exit_code(exc.code)
    except KeyboardInterrupt:
        import signal

        _finish()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
    except BaseException:  # noqa: BLE001 -- 処理系と同じく例外を表示して1で終える
        import traceback

        traceback.print_exc()
        code = 1
    _finish()
    return code


def _finish() -> None:
    """処理系の終了と同じく、非daemonのスレッドを待ってからatexitの処理を実行する。  pyfltr: allow-comment"""
    import atexit

    cast(Any, threading)._shutdown()
    cast(Any, atexit)._run_exitfuncs()


def _exit_code(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value & 0xFF
    print(value, file=sys.stderr)
    return 1
