"""隔離を起動範囲ごとに別定義にすると、範囲によって隔離する次元の集合が異なり、開発機で成功したテストがCIだけで
失敗する。
差し替えをセッション全体へ広げると、xdistのワーカーが祖先から継承する検証枠のロック位置（pyfltrのユーザーキャッシュ配
下）も変わり、ワーカー同士が互いの解放を待つため、収集区間に限る。 pyfltr: allow-comment(判断の理由)
"""

import contextlib
import functools
import ipaddress
import ntpath
import os
import pathlib
import posixpath
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
import typing
import warnings
from collections.abc import Callable, Generator, Iterable, Mapping

import platformdirs
import psutil
import pytest

from agent_toolkit._common import isolated_environment, storage_locations
from agent_toolkit._git import environment as git_environment_names
lazy from agent_toolkit._atk import usage_refresh
lazy from agent_toolkit._atk.managed_temp import auto_sweep
lazy from agent_toolkit._atk.serve import read_thread
lazy from agent_toolkit._atk.wi import background_sync
lazy from agent_toolkit._atk.wi import filenames as wi_filenames
lazy from agent_toolkit._common import session_activity

AGENT_CLI_NAMES = ("codex", "claude", "agy", "opencode")

HOME_ENVIRONMENT_NAMES = isolated_environment.HOME_ENVIRONMENT_NAMES
CONFIG_DIRECTORY_ENVIRONMENT_NAMES = isolated_environment.CONFIG_DIRECTORY_ENVIRONMENT_NAMES
is_development_session_name = isolated_environment.is_development_session_name
_GIT_IDENTITY_NAME = "test"
_GIT_IDENTITY_EMAIL = "test@example.invalid"
_VENV_ENVIRONMENT_NAMES = (
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT",
    "AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT",
    "AGENT_TOOLKIT_LAUNCH_RESTORE",
)


def inherited_session_names() -> list[str]:
    own = _isolation_set_names()
    return [name for name in isolated_environment.development_session_names(tuple(os.environ)) if name not in own]


def _isolation_set_names() -> frozenset[str]:
    return frozenset(
        {
            storage_locations.PRIVATE_NOTES_ENV,
            storage_locations.TEST_ISOLATION_ENV,
            auto_sweep.DISABLE_AUTOMATIC_SWEEP_ENV,
            background_sync.DISABLE_BACKGROUND_SYNC_ENV,
            usage_refresh.DISABLE_USAGE_REFRESH_ENV,
            session_activity.LAUNCHER_PID_ENV,
        }
    )


_HOST_RESTORED_ENVIRONMENT_NAMES = (*HOME_ENVIRONMENT_NAMES, *CONFIG_DIRECTORY_ENVIRONMENT_NAMES, "PATH", "MISE_CEILING_PATHS")
_HOST_VENV_BINARIES = tuple(
    str(path)
    for root in (os.environ.get("VIRTUAL_ENV"),)
    if root
    for path in (pathlib.Path(root) / "bin", pathlib.Path(root) / "Scripts")
)


_HOST_ENVIRON = {
    name: host_value for name in _HOST_RESTORED_ENVIRONMENT_NAMES if (host_value := os.environ.get(name)) is not None
}
PACKAGE_CACHE_ENVIRONMENT_NAMES = (
    "npm_config_cache_dir",
    "npm_config_store_dir",
    "pnpm_config_cache_dir",
    "pnpm_config_store_dir",
    "COREPACK_HOME",
)
_HOST_PACKAGE_CACHE_ENVIRON = {
    name: host_value
    for name in (*PACKAGE_CACHE_ENVIRONMENT_NAMES, "PNPM_HOME", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR")
    if (host_value := os.environ.get(name)) is not None
}


def without_parent_venv_path(path_value: str) -> str:
    return os.pathsep.join(entry for entry in path_value.split(os.pathsep) if entry not in _HOST_VENV_BINARIES)


def without_mise_shims(path_value: str) -> str:
    """PATHのうちmiseのshimのディレクトリを、miseが解決した実体のディレクトリへ置き換える。
    shimはmiseを起動し、隔離したHOMEではホストの設定を未信頼として止まるか、隔離した保存先へツールを導入し始める。
    ホストの保存先を試験へ渡すと、削除・導入を行う製品コードの試験がホストのツールを変えうるため、渡さずに済む形にする。
    pyfltr: allow-comment(判断の理由)
    """
    environment = build_host_environ()
    shims = pathlib.Path(storage_locations.mise_directories(environment)["MISE_DATA_DIR"], "shims")
    entries = path_value.split(os.pathsep)
    if not any(entry and pathlib.Path(entry) == shims for entry in entries):
        return path_value
    mise = shutil.which("mise", path=path_value)
    if mise is None:
        return path_value
    resolved = subprocess.run(
        [mise, "bin-paths"], env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if resolved.returncode != 0:
        warnings.warn(f"miseのshimを実体へ置き換えられない: {resolved.stderr.strip()}", stacklevel=2)
        return path_value
    binaries = resolved.stdout.splitlines()
    return os.pathsep.join(
        item for entry in entries for item in (binaries if entry and pathlib.Path(entry) == shims else [entry])
    )


def _host_path_without_agent_clis(link_root: pathlib.Path) -> str:
    return build_isolated_path(without_mise_shims(without_parent_venv_path(_HOST_ENVIRON.get("PATH", ""))), link_root)


def build_isolated_path(path_value: str, link_root: pathlib.Path) -> str:
    """PATHのうちエージェントCLIを含むディレクトリを、CLI以外の項目へのリンクだけを持つディレクトリへ置き換える。
    ディレクトリごと外すと、同じ場所にある`uv`などテストが使うツールまで解決できなくなるため、CLI以外の項目はシンボリ
    ックリンクで残す。 pyfltr: allow-comment(判断の理由)
    """
    entries: list[str] = []
    for index, directory in enumerate(path_value.split(os.pathsep)):
        if not directory:
            entries.append(directory)
            continue
        try:
            items = list(pathlib.Path(directory).iterdir())
        except OSError:
            items = None
        # Windowsのwhichは名前ごとにPATHEXTを走査する。 pyfltr: allow-comment(外部制約)
        names = {item.name.split(".", 1)[0].lower() for item in items} if items is not None else set(AGENT_CLI_NAMES)
        if not any(shutil.which(name, path=directory) for name in AGENT_CLI_NAMES if name in names):
            entries.append(directory)
            continue
        replacement = link_root / str(index)
        replacement.mkdir(parents=True, exist_ok=True)
        try:
            for item in items if items is not None else pathlib.Path(directory).iterdir():
                if item.name.split(".", 1)[0].lower() in AGENT_CLI_NAMES:
                    continue
                (replacement / item.name).symlink_to(item)
        except OSError:
            continue
        entries.append(str(replacement))
    return os.pathsep.join(entries)


@pytest.fixture(name="_isolated_path_value", scope="session")
def isolated_path_value(tmp_path_factory: pytest.TempPathFactory) -> str:
    return _host_path_without_agent_clis(tmp_path_factory.mktemp("isolated-path"))


@pytest.fixture(name="_isolate_development_state", autouse=True)
def isolate_development_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, _isolated_path_value: str
) -> Generator[None]:
    with pytest.MonkeyPatch.context() as patch:
        apply_development_state_isolation(tmp_path, patch, _isolated_path_value)
        yield
        _finish_serve_reads()
        monkeypatch.undo()


def apply_development_state_isolation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, path_value: str) -> None:
    """子だけをホストへ戻すと、親が隔離下で準備・比較する状態と子が読む状態が一致しない。
    pyfltr: allow-comment(判断の理由)
    """
    for name in (*isolated_environment.development_session_names(tuple(os.environ)), *_VENV_ENVIRONMENT_NAMES):
        monkeypatch.delenv(name, raising=False)
    variables = isolated_environment.directory_variables(tmp_path)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    # XDG Base Directory Specification では XDG_RUNTIME_DIR は起動前から 0700 で存在する前提で、
    # systemd-analyze --user verify などが親ディレクトリを作らず失敗する。 pyfltr: allow-comment(外部制約)
    runtime_dir = pathlib.Path(variables["XDG_RUNTIME_DIR"])
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        runtime_dir.chmod(0o700)
    monkeypatch.setenv(storage_locations.TEST_ISOLATION_ENV, "1")
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # miseは作業ディレクトリの祖先から設定を探す。テストの一時領域が実ホームの配下にあると、HOMEを差し替えた子プロセスの
    # miseが祖先の`~/.config/mise/config.toml`を未信頼のプロジェクト設定として読んで失敗するため、探索をテスト領域で止める。
    # pyfltr: allow-comment(外部制約)
    monkeypatch.setenv("MISE_CEILING_PATHS", str(tmp_path))
    for name in git_environment_names.LOCAL_NAMES:
        monkeypatch.delenv(name, raising=False)
    git_environment = {
        "GIT_AUTHOR_NAME": _GIT_IDENTITY_NAME,
        "GIT_AUTHOR_EMAIL": _GIT_IDENTITY_EMAIL,
        "GIT_COMMITTER_NAME": _GIT_IDENTITY_NAME,
        "GIT_COMMITTER_EMAIL": _GIT_IDENTITY_EMAIL,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "*",
    }
    for name, value in git_environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", path_value)
    monkeypatch.setenv(auto_sweep.DISABLE_AUTOMATIC_SWEEP_ENV, "1")
    monkeypatch.setenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV, "1")
    monkeypatch.setenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV, "1")
    monkeypatch.setattr(wi_filenames, "_first_seq", lambda: 1)
    # 待ちへの登録は祖先のClaude・Codexで変わるため、試験の自プロセスを起動元にする。 pyfltr: allow-comment(判断の理由)
    monkeypatch.setenv(session_activity.LAUNCHER_PID_ENV, str(os.getpid()))


def allow_owned_background_sync(monkeypatch: pytest.MonkeyPatch, owned_root: pathlib.Path) -> None:
    root = owned_root.resolve()
    start = background_sync.schedule

    def schedule(notes: pathlib.Path, *, wait_for_worker: bool = False) -> None:
        assert notes.resolve().is_relative_to(root), notes
        start(notes, wait_for_worker=wait_for_worker)

    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    monkeypatch.setattr(background_sync, "schedule_if_stale", lambda _notes: None)
    monkeypatch.setattr(background_sync, "schedule", schedule)


def allow_automatic_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(auto_sweep.DISABLE_AUTOMATIC_SWEEP_ENV)


def allow_usage_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV)


REAL_HOST_MARKER = "real_host"
REFUSED_OPERATIONS = pytest.StashKey[list[str]]()
unrestricted_process_iter = psutil.process_iter
unrestricted_pids = psutil.pids
_PSUTIL_DIRECTORY = os.path.dirname(psutil.__file__)
_STANDARD_LIBRARY_DIRECTORY = os.path.dirname(os.__file__)
_PROCESS_SCAN_COMMANDS = frozenset({"ps", "pgrep", "pidof", "tasklist"})
_SSH_COMMANDS = frozenset({"ssh", "scp", "sftp"})
_INSTALLER_COMMANDS = frozenset({"npx", "winget", "scoop", "choco", "brew", "apt", "apt-get", "dnf"})
_INSTALLER_SUBCOMMANDS = {
    "chezmoi": frozenset({"apply", "init", "update", "upgrade"}),
    "mise": frozenset({"install", "i", "use", "u", "upgrade", "up", "self-update", "plugins", "sync"}),
    "uv": frozenset({"sync", "add", "pip"}),
    "pnpm": frozenset({"install", "i", "add", "update", "up", "dlx"}),
    "npm": frozenset({"install", "i", "ci", "add", "update", "exec"}),
    "corepack": frozenset({"enable", "install", "prepare", "up", "use"}),
    "pip": frozenset({"install"}),
    "pip3": frozenset({"install"}),
}


def real_host_operation(args: object) -> str | None:
    if isinstance(args, (str, bytes)):
        parts = os.fsdecode(args).split()
    elif isinstance(args, (list, tuple)):
        parts = [os.fsdecode(item) if isinstance(item, (str, bytes, os.PathLike)) else str(item) for item in args]
    else:
        return None
    if not parts:
        return None
    name = ntpath.basename(posixpath.basename(parts[0])).lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        name = name.removesuffix(suffix)
    if name in _PROCESS_SCAN_COMMANDS:
        return "実OSのプロセス走査"
    if name in _SSH_COMMANDS and not (name == "ssh" and "-G" in parts):
        return "SSH"
    if name in _INSTALLER_COMMANDS:
        return "実インストーラー"
    if name in _INSTALLER_SUBCOMMANDS and len(parts) > 1 and parts[1] in _INSTALLER_SUBCOMMANDS[name]:
        return "実インストーラー"
    if name == "uv" and parts[1:3] in (["tool", "install"], ["tool", "upgrade"], ["python", "install"]):
        return "実インストーラー"
    if name.startswith("python") and parts[1:3] == ["-m", "pip"] and "install" in parts[3:]:
        return "実インストーラー"
    return None


def resolves_under(args: object, environment: Mapping[str, str] | None, root: pathlib.Path, executable: object = None) -> bool:
    if isinstance(executable, (str, bytes, os.PathLike)):
        command = os.fsdecode(executable)
    elif isinstance(args, (str, bytes)):
        command = next(iter(os.fsdecode(args).split()), "")
    elif isinstance(args, (list, tuple)) and args and isinstance(args[0], (str, bytes, os.PathLike)):
        command = os.fsdecode(args[0])
    else:
        return False
    if not command:
        return False
    search_path = os.environ.get("PATH") if environment is None else environment.get("PATH", os.defpath)
    located = command if os.sep in command or "/" in command else shutil.which(command, path=search_path)
    if located is None:
        return False
    target = pathlib.Path(located).resolve()
    if not target.is_relative_to(root.resolve()):
        return False
    if target.suffix.lower() in (".cmd", ".bat", ".ps1"):
        return True
    try:
        with target.open("rb") as stream:
            return stream.read(2) == b"#!"
    except OSError:
        return False


def lists_procfs(path: object) -> bool:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False
    return posixpath.normpath(os.fsdecode(os.fspath(path))) == "/proc"


def _is_standard_library(filename: str) -> bool:
    return filename.startswith(_STANDARD_LIBRARY_DIRECTORY) and "-packages" not in filename


def _called_from_psutil() -> bool:
    frame = sys._getframe(2)
    while frame is not None and _is_standard_library(frame.f_code.co_filename):
        frame = frame.f_back
    return frame is not None and frame.f_code.co_filename.startswith(_PSUTIL_DIRECTORY)


def _is_loopback(host: object) -> bool:
    text = os.fsdecode(host) if isinstance(host, (str, bytes)) else ""
    if text == "localhost" or text.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or (mapped is not None and mapped.is_loopback)


@pytest.fixture(name="_forbid_real_host", autouse=True)
def forbid_real_host(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    if request.node.get_closest_marker(REAL_HOST_MARKER) is not None:
        yield
        return
    refused: list[str] = []
    request.node.stash[REFUSED_OPERATIONS] = refused

    def refuse(kind: str, detail: object) -> AssertionError:
        caller = next(
            (
                f"{frame.filename}:{frame.lineno} {frame.name}"
                for frame in reversed(traceback.extract_stack()[:-2])
                if frame.filename != __file__
                and f"{os.sep}psutil{os.sep}" not in frame.filename
                and f"{os.sep}subprocess.py" not in frame.filename
                and f"{os.sep}asyncio{os.sep}" not in frame.filename
                and not _is_standard_library(frame.filename)
            ),
            "",
        )
        message = (
            f"マーカーの無い試験が{kind}を使おうとした: {detail!r} 呼出元={caller}"
            + f"（実OSが契約の試験は@pytest.mark.{REAL_HOST_MARKER}を付ける）"
        )
        refused.append(message)
        return AssertionError(message)

    def process_iter(*args: object, **kwargs: object) -> object:
        # psutil自身の`Process.children()`などが内部で使う走査は、自分の子孫を求めるため通す。
        # pyfltr: allow-comment(外部制約)
        if sys._getframe(1).f_code.co_filename.startswith(_PSUTIL_DIRECTORY):
            return unrestricted_process_iter(*args, **kwargs)  # type: ignore[arg-type]
        raise refuse("実OSのプロセス走査", "psutil.process_iter")

    def pids() -> list[int]:
        if sys._getframe(1).f_code.co_filename.startswith(_PSUTIL_DIRECTORY):
            return unrestricted_pids()
        raise refuse("実OSのプロセス走査", "psutil.pids")

    def guard_listing(original: Callable[..., typing.Any], name: str) -> Callable[..., typing.Any]:
        # psutilは`/proc`の一覧から自分の子孫を求めるため通す。
        # `Path.iterdir`・`os.walk`・`glob`もこの2関数を経由する。 pyfltr: allow-comment(外部制約)
        def listing(path: object = ".", *args: object, **kwargs: object) -> object:
            if lists_procfs(path) and not _called_from_psutil():
                raise refuse("実OSのプロセス走査", f"/procの一覧（{name}）")
            return original(path, *args, **kwargs)

        return listing

    popen_init = typing.cast(Callable[..., None], subprocess.Popen.__init__)

    temporary_root = typing.cast(pytest.TempPathFactory, request.getfixturevalue("tmp_path_factory")).getbasetemp()

    def guarded_popen_init(self: object, args: object, *rest: object, **kwargs: object) -> None:
        environment = typing.cast(Mapping[str, str] | None, kwargs.get("env"))
        executable = kwargs.get("executable")
        if (kind := real_host_operation(args)) and not resolves_under(args, environment, temporary_root, executable):
            raise refuse(kind, args)
        popen_init(self, args, *rest, **kwargs)

    def guard_connect(original: Callable[..., object]) -> Callable[..., object]:
        def connect(self: socket.socket, address: object, *rest: object) -> object:
            if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) and not _is_loopback(address[0]):
                raise refuse("実ネットワーク", address)
            return original(self, address, *rest)

        return connect

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psutil, "process_iter", process_iter)
        patch.setattr(psutil, "pids", pids)
        patch.setattr(os, "listdir", guard_listing(os.listdir, "os.listdir"))
        patch.setattr(os, "scandir", guard_listing(os.scandir, "os.scandir"))
        patch.setattr(subprocess.Popen, "__init__", guarded_popen_init)
        patch.setattr(socket.socket, "connect", guard_connect(socket.socket.connect))
        patch.setattr(socket.socket, "connect_ex", guard_connect(socket.socket.connect_ex))
        yield
        monkeypatch.undo()
    if refused:
        pytest.fail("\n".join(refused), pytrace=False)


def _finish_serve_reads() -> None:
    """製品は、サーバーを止めても読み取りの途中のスレッドを待たない。
    先に環境変数を戻すと、残った読み取りが実ホストの記録を読む。 pyfltr: allow-comment(判断の理由)
    """
    for thread in threading.enumerate():
        if thread.name == read_thread.THREAD_NAME:
            thread.join()


def _own_pids() -> list[int]:
    current = psutil.Process()
    try:
        children = current.children(recursive=True)
    except psutil.Error:
        children = []
    return sorted({current.pid, *(child.pid for child in children)})


def _own_process_iter(attrs: Iterable[str] | None = None, ad_value: object = None) -> Generator[psutil.Process]:
    for pid in _own_pids():
        try:
            process = psutil.Process(pid)
            if attrs is not None:
                process.info = process.as_dict(attrs=list(attrs) or None, ad_value=ad_value)  # ty: ignore[missing-attribute]
        except psutil.NoSuchProcess:
            continue
        yield process


@pytest.fixture(name="own_process_tree")
def own_process_tree(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker(REAL_HOST_MARKER) is not None:
        return
    monkeypatch.setattr(psutil, "process_iter", _own_process_iter)
    monkeypatch.setattr(psutil, "pids", _own_pids)


@contextlib.contextmanager
def isolated_development_state(root: pathlib.Path) -> Generator[None]:
    root.mkdir(parents=True, exist_ok=True)
    # 同じルートへ入り直すと既存のリンクの作成が失敗し、CLIと同じディレクトリのツールがPATHから外れるため、区間ごとに作る。
    # pyfltr: allow-comment(判断の理由)
    links = pathlib.Path(tempfile.mkdtemp(prefix="isolated-path-", dir=root))
    with pytest.MonkeyPatch.context() as monkeypatch:
        apply_development_state_isolation(root, monkeypatch, _host_path_without_agent_clis(links))
        yield


def build_host_environ() -> dict[str, str]:
    environ = dict(os.environ)
    for name in (*_HOST_RESTORED_ENVIRONMENT_NAMES, *_VENV_ENVIRONMENT_NAMES):
        environ.pop(name, None)
    environ.update(_HOST_ENVIRON)
    environ["PATH"] = without_parent_venv_path(environ.get("PATH", ""))
    environ[storage_locations.ALLOW_USER_STORAGE_ENV] = "1"
    return environ


@pytest.fixture(name="host_environ")
def host_environ() -> Callable[[], dict[str, str]]:
    return build_host_environ


def package_cache_environ(environ: Mapping[str, str], platform: str) -> dict[str, str]:
    """pnpmはキャッシュを`cacheDir`、ストアを`storeDir`の公式資料（https://pnpm.io/settings/other 、
    https://pnpm.io/settings/store ）の順で決め、corepackは実装（`COREPACK_HOME`、`XDG_CACHE_HOME`、`LOCALAPPDATA`、
    ホーム配下の順）で決める。 pyfltr: allow-comment(外部制約)
    """
    windows = platform == "win32"
    path = ntpath if windows else posixpath
    home = environ.get("USERPROFILE" if windows else "HOME", "")
    local_app_data = environ.get("LOCALAPPDATA") or path.join(home, "AppData", "Local")
    if "XDG_CACHE_HOME" in environ:
        cache_dir = path.join(environ["XDG_CACHE_HOME"], "pnpm")
    elif windows:
        cache_dir = path.join(local_app_data, "pnpm-cache")
    elif platform == "darwin":
        cache_dir = path.join(home, "Library", "Caches", "pnpm")
    else:
        cache_dir = path.join(home, ".cache", "pnpm")
    if "PNPM_HOME" in environ:
        store_dir = path.join(environ["PNPM_HOME"], "store")
    elif "XDG_DATA_HOME" in environ:
        store_dir = path.join(environ["XDG_DATA_HOME"], "pnpm", "store")
    elif windows:
        store_dir = path.join(local_app_data, "pnpm", "store")
    elif platform == "darwin":
        store_dir = path.join(home, "Library", "pnpm", "store")
    else:
        store_dir = path.join(home, ".local", "share", "pnpm", "store")
    corepack_base = (
        environ.get("XDG_CACHE_HOME")
        or environ.get("LOCALAPPDATA")
        or path.join(home, *(("AppData", "Local") if windows else (".cache",)))
    )
    derived = {
        "npm_config_cache_dir": environ.get("pnpm_config_cache_dir") or cache_dir,
        "npm_config_store_dir": environ.get("pnpm_config_store_dir") or store_dir,
        "pnpm_config_cache_dir": environ.get("npm_config_cache_dir") or cache_dir,
        "pnpm_config_store_dir": environ.get("npm_config_store_dir") or store_dir,
        "COREPACK_HOME": path.join(corepack_base, "node", "corepack"),
    }
    return {name: environ.get(name) or derived[name] for name in PACKAGE_CACHE_ENVIRONMENT_NAMES}


@functools.cache
def host_package_cache_environ() -> dict[str, str]:
    environ = dict(os.environ)
    for name in (*_HOST_RESTORED_ENVIRONMENT_NAMES, "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"):
        environ.pop(name, None)
    environ.update(_HOST_ENVIRON)
    environ.update(_HOST_PACKAGE_CACHE_ENVIRON)

    def uv_directory(*command: str) -> str:
        return subprocess.run(
            ["uv", *command], capture_output=True, text=True, encoding="utf-8", errors="replace", env=environ, check=True
        ).stdout.strip()

    return {
        **package_cache_environ(environ, sys.platform),
        "UV_CACHE_DIR": uv_directory("cache", "dir"),
        "UV_PYTHON_INSTALL_DIR": uv_directory("python", "dir"),
    }


@pytest.fixture(name="share_package_caches")
def share_package_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in host_package_cache_environ().items():
        monkeypatch.setenv(name, value)


@pytest.fixture(name="share_mise_storage")
def share_mise_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔離した位置のままでは、作業領域から親をたどって見つかるホストのmiseの設定が未信頼になり、shimの起動が止まる。
    pyfltr: allow-comment(判断の理由)
    """
    for name, value in storage_locations.mise_directories(build_host_environ()).items():
        monkeypatch.setenv(name, value)


@contextlib.contextmanager
def import_time_home(home: pathlib.Path) -> Generator[None]:
    """`AGENT_TOOLKIT_RUNTIME_DATA`は`pytest_plugin`の`pytest_configure`が配布CLIの依存環境として固定するため変えない。
    pyfltr: allow-comment(連動先)
    """
    with pytest.MonkeyPatch.context() as patch:
        for name in HOME_ENVIRONMENT_NAMES:
            patch.setenv(name, str(home))
        for name in CONFIG_DIRECTORY_ENVIRONMENT_NAMES:
            if name != "AGENT_TOOLKIT_RUNTIME_DATA":
                patch.setenv(name, str(home / name.lower()))

        for name in isolated_environment.development_session_names(tuple(os.environ)):
            patch.delenv(name, raising=False)
        yield


def restore_host_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    environ = build_host_environ()
    for name in (*_VENV_ENVIRONMENT_NAMES, *_HOST_RESTORED_ENVIRONMENT_NAMES, storage_locations.ALLOW_USER_STORAGE_ENV):
        if name in environ:
            monkeypatch.setenv(name, environ[name])
        else:
            monkeypatch.delenv(name, raising=False)


def assert_development_state_isolated(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    for name in HOME_ENVIRONMENT_NAMES:
        assert os.environ[name] == str(home), name
    for name in CONFIG_DIRECTORY_ENVIRONMENT_NAMES:
        assert pathlib.Path(os.environ[name]).is_relative_to(tmp_path), name
    runtime_dir = pathlib.Path(os.environ["XDG_RUNTIME_DIR"])
    assert runtime_dir.is_dir()
    if os.name != "nt":
        assert (runtime_dir.stat().st_mode & 0o777) == 0o700
    # WindowsのKnownFolder APIは通常のAPPDATA指定より優先される。 pyfltr: allow-comment(外部制約)
    directories = platformdirs.PlatformDirs("isolation-probe", appauthor=False)
    for name in ("user_config_dir", "user_data_dir", "user_state_dir", "user_cache_dir", "site_data_dir"):
        # POSIXのsite_data_dirはシステム共通であり、ユーザー領域の環境変数では差し替わらない。
        # pyfltr: allow-comment(外部制約)
        if name == "site_data_dir" and sys.platform != "win32":
            continue
        assert pathlib.Path(getattr(directories, name)).is_relative_to(tmp_path), name
    assert os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] == str(tmp_path / "private-notes")
    assert tempfile.gettempdir() == str(tmp_path)
    assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull
    assert os.environ["GIT_CONFIG_SYSTEM"] == os.devnull
    for name in git_environment_names.LOCAL_NAMES:
        if name != "GIT_CONFIG_COUNT":
            assert name not in os.environ, name
    assert not inherited_session_names()
    assert os.environ[storage_locations.TEST_ISOLATION_ENV] == "1"
    for name in _VENV_ENVIRONMENT_NAMES:
        assert name not in os.environ, name
    for name in AGENT_CLI_NAMES:
        assert shutil.which(name) is None, name
    try:
        subprocess.run(["codex", "--version"], capture_output=True, check=False)  # noqa: S607
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("子プロセスから`codex`を起動できた")
