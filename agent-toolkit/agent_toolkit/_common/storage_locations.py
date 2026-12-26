"""解決は2つの区分に分ける。
- agent-toolkit自身の保存先（状態、設定、データ、キャッシュ、private-notes）: `AGENT_TOOLKIT_STORAGE_ROOT`の1つの指定
ですべてを付け替えられ、実ユーザーの位置への解決を次のときに拒否する。
- 試験中の標識（`AGENT_TOOLKIT_TEST_ISOLATION`か、pytestが試験中に必ず設定する`PYTEST_CURRENT_TEST`）がある。
後者は、リポジトリの外に置いた試験のように、共通の隔離が掛からない試験でも実データへの書き込みを止める。
- 隔離が混在している。
保存先のどれかが一時領域へ付け替えられているのに、解決しようとした保存先が実ユーザーの位置を指す。
HOME・XDG・private-notesの差し替えの一部を忘れた手動の検証が、実データへ書き込む型である。
- 他のツールが場所を決める保存先（`~/.claude`、`~/.codex`、OpenCodeのDBなど）と、起動器が共有する依存環境:環境変数と
既定の規則で求め、付け替えと拒否の対象にしない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import functools
import hashlib
import ntpath
import os
import pathlib
import posixpath
import sys
import tempfile
from collections.abc import Mapping
from typing import Literal
lazy import ctypes
lazy import uuid

lazy import platformdirs

from agent_toolkit._common import next_action, runtime_environment
from agent_toolkit._common.rejection import Check

APP_NAME = "agent-toolkit"
_HOST_PLATFORM = sys.platform

STORAGE_ROOT_ENV = "AGENT_TOOLKIT_STORAGE_ROOT"

PRIVATE_NOTES_ENV = "AGENT_TOOLKIT_PRIVATE_NOTES"

TEST_ISOLATION_ENV = "AGENT_TOOLKIT_TEST_ISOLATION"

TEST_ENVS = (TEST_ISOLATION_ENV, "PYTEST_CURRENT_TEST")

ALLOW_USER_STORAGE_ENV = "AGENT_TOOLKIT_ALLOW_USER_STORAGE"

ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV = "AGENT_TOOLKIT_ALLOW_ISOLATED_ALLOCATION_REVIEW"

DIRECTORY_ENVIRONMENT_NAMES = (
    "HOME",
    "USERPROFILE",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "APPDATA",
    "LOCALAPPDATA",
)

RESOLUTION_ENVIRONMENT_NAMES = (
    *DIRECTORY_ENVIRONMENT_NAMES,
    STORAGE_ROOT_ENV,
    PRIVATE_NOTES_ENV,
    "WIN_PD_OVERRIDE_LOCAL_APPDATA",
    "WIN_PD_OVERRIDE_APPDATA",
    "TMPDIR",
    "TEMP",
    "TMP",
)
_PLANS_VIEWER_APP_NAME = "claude-plans-viewer"
_FOLDERID_LOCAL_APP_DATA = "f1b32785-6fba-4fcf-9d55-7b8e7f157091"
_FOLDERID_PROFILE = "5e6c858f-0e22-4760-9afe-ea3317b67173"


class UserStorageRefused(next_action.ActionableError):
    def __init__(self, reason: str, *, next_action: str) -> None:
        super().__init__(reason, next_action=next_action)
        # `atk`の入口を通らない単発のPythonとpytestでは、注記だけが次の操作を表示する。 pyfltr: allow-comment(判断の理由)
        self.add_note(self.message.removeprefix(f"{reason}\n"))


def home() -> pathlib.Path:
    caller = runtime_environment.current()
    if caller is None:
        return pathlib.Path.home()
    value = caller.environment.get("USERPROFILE" if os.name == "nt" else "HOME")
    if not value or not pathlib.Path(value).is_absolute():
        raise ValueError("呼出元環境のホームが不明。MCP接続から環境を再提供する")
    return pathlib.Path(value)


def process_home() -> pathlib.Path:
    return pathlib.Path.home()


def home_in(environ: Mapping[str, str]) -> pathlib.Path:
    value = environ.get("USERPROFILE" if sys.platform == "win32" else "HOME")
    return pathlib.Path(value) if value else pathlib.Path.home()


def environment_directory(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    if name not in DIRECTORY_ENVIRONMENT_NAMES:
        raise ValueError(f"保存先の環境変数ではない: {name}")
    return (runtime_environment.environment() if environ is None else environ).get(name) or None


def user_directory(name: str, default: str, environ: Mapping[str, str] | None = None) -> pathlib.Path:
    value = environment_directory(name, environ)
    if value and pathlib.Path(value).is_absolute():
        return pathlib.Path(value)
    return (home() if environ is None else home_in(environ)) / default


def local_app_data(environ: Mapping[str, str] | None = None) -> pathlib.Path:
    value = environment_directory("LOCALAPPDATA", environ)
    if value:
        return pathlib.Path(value)
    return (home() if environ is None else home_in(environ)) / "AppData" / "Local"


MISE_DIRECTORY_NAMES = ("MISE_CONFIG_DIR", "MISE_DATA_DIR", "MISE_STATE_DIR", "MISE_CACHE_DIR")


def mise_directories(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    current = runtime_environment.environment() if environ is None else environ
    if sys.platform == "win32":
        config = data = state = cache = local_app_data(environ)
    else:
        config = user_directory("XDG_CONFIG_HOME", ".config", environ)
        data = user_directory("XDG_DATA_HOME", ".local/share", environ)
        state = user_directory("XDG_STATE_HOME", ".local/state", environ)
        cache = user_directory("XDG_CACHE_HOME", ".cache", environ)
    defaults = dict(zip(MISE_DIRECTORY_NAMES, (config, data, state, cache), strict=True))
    return {name: current.get(name) or str(defaults[name] / "mise") for name in MISE_DIRECTORY_NAMES}


def known_local_app_data() -> pathlib.Path:
    return _known_folder(_FOLDERID_LOCAL_APP_DATA, "Local AppData")


def _known_folder(folder: str, label: str) -> pathlib.Path:
    if _HOST_PLATFORM != "win32":
        raise OSError("Windows専用の既知フォルダーです")
    folder_id = (ctypes.c_uint32 * 4).from_buffer_copy(uuid.UUID(folder).bytes_le)
    get_path = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    get_path.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    get_path.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    path = ctypes.c_void_p()
    kf_flag_dont_verify = 0x4000
    try:
        result = get_path(ctypes.byref(folder_id), kf_flag_dont_verify, None, ctypes.byref(path))
        if result != 0 or not path.value:
            raise OSError(f"SHGetKnownFolderPathで{label}を取得できません (HRESULT=0x{result & 0xFFFFFFFF:08x})")
        return pathlib.Path(ctypes.wstring_at(path.value))
    finally:
        free(path)


def state_dir(*, os_name: str | None = None) -> pathlib.Path:
    """Linuxなどでは`platformdirs`の`user_state_dir`に従い、絶対パスの`XDG_STATE_HOME`だけを受理して、相対値は
    `HOME/.local/state`へ退避する。
    相対値は作業ディレクトリごとに別の場所を指すためである。
    `appauthor=False`はWindowsでappnameが二重階層になる挙動を防ぐ。 pyfltr: allow-comment(判断の理由)
    """
    return _checked(_state_dir(os_name))


def config_dir() -> pathlib.Path:
    return _checked(_config_dir())


def data_dir() -> pathlib.Path:
    return _checked(_data_dir())


def cache_dir() -> pathlib.Path:
    return _checked(_cache_dir(_PLANS_VIEWER_APP_NAME))


def managed_temp_dir() -> pathlib.Path:
    return _checked(_managed_temp_dir())


SESSION_TEMP_PREFIX = "session"


def session_temp_name(session_id: str) -> str:
    return f"{SESSION_TEMP_PREFIX}-{hashlib.sha256(session_id.encode()).hexdigest()[:16]}"


def private_notes_dir(home_directory: pathlib.Path | None = None) -> pathlib.Path:
    return _checked(_private_notes_dir(home_directory))


def implicit_private_notes_dir(home_directory: pathlib.Path | None = None) -> pathlib.Path:
    return _checked(_implicit_private_notes_dir(home_directory))


def private_notes_override() -> str | None:
    return runtime_environment.environment().get(PRIVATE_NOTES_ENV) or None


def _storage_root() -> pathlib.Path | None:
    value = runtime_environment.environment().get(STORAGE_ROOT_ENV)
    if not value:
        return None
    root = pathlib.Path(value)
    if not root.is_absolute():
        raise next_action.ActionableError(
            Check.MISTAKE.explain(f"{STORAGE_ROOT_ENV}が絶対パスではない: {value}"),
            next_action=f"{STORAGE_ROOT_ENV}へ絶対パスを指定して再実行する",
        )
    return root


_XDG_DIRECTORIES = {
    "state": ("XDG_STATE_HOME", ".local/state"),
    "config": ("XDG_CONFIG_HOME", ".config"),
    "data": ("XDG_DATA_HOME", ".local/share"),
    "cache": ("XDG_CACHE_HOME", ".cache"),
}


def _platform_directory(kind: Literal["state", "config", "data", "cache"], app_name: str) -> pathlib.Path:
    """フックはツール呼び出しのたびに保存先を求めるため、Linuxの通常の形では`platformdirs`を読み込まずに同じ規則で求める。
    pyfltr: allow-comment(判断の理由)
    """
    home_directory = os.environ.get("HOME", "")
    if sys.platform == "linux" and posixpath.isabs(home_directory) and "ANDROID_ROOT" not in os.environ:
        name, default = _XDG_DIRECTORIES[kind]
        value = os.environ.get(name, "")
        return pathlib.Path(value if posixpath.isabs(value) else posixpath.join(home_directory, default)) / app_name
    resolvers = {
        "state": platformdirs.user_state_dir,
        "config": platformdirs.user_config_dir,
        "data": platformdirs.user_data_dir,
        "cache": platformdirs.user_cache_dir,
    }
    return pathlib.Path(resolvers[kind](app_name, appauthor=False))


def _state_dir(os_name: str | None = None) -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "state" / APP_NAME
    caller = runtime_environment.current()
    environment = runtime_environment.environment()
    if (os.name if os_name is None else os_name) == "nt":
        if value := environment.get("LOCALAPPDATA"):
            return pathlib.Path(value) / APP_NAME
        if caller is not None:
            return home() / "AppData" / "Local" / APP_NAME
    else:
        xdg_state_home = environment.get("XDG_STATE_HOME")
        if xdg_state_home and not pathlib.Path(xdg_state_home).is_absolute():
            return home() / ".local" / "state" / APP_NAME
        if caller is not None:
            base = pathlib.Path(xdg_state_home) if xdg_state_home else home() / ".local" / "state"
            return base / APP_NAME
    return _platform_directory("state", APP_NAME)


def _config_dir() -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "config" / APP_NAME
    caller = runtime_environment.current()
    if caller is not None:
        env = caller.environment
        if os.name == "nt":
            base = pathlib.Path(env["LOCALAPPDATA"]) if env.get("LOCALAPPDATA") else home() / "AppData" / "Local"
        else:
            base = pathlib.Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else home() / ".config"
        return (base if base.is_absolute() else caller.cwd / base) / APP_NAME
    try:
        return _platform_directory("config", APP_NAME)
    except ImportError:
        # `install.sh`・`install.ps1`は依存の導入前の素のPythonでdotfilesモードを保存する。
        # platformdirsを読めないため、同じ規則で求める。 pyfltr: allow-comment(判断の理由)
        return standard_library_config_dir()


def standard_library_config_dir() -> pathlib.Path:
    if sys.platform == "win32":
        override = os.environ.get("WIN_PD_OVERRIDE_LOCAL_APPDATA", "").strip()
        base = pathlib.Path(override) if ntpath.isabs(override) else known_local_app_data()
    elif posixpath.isabs(value := os.environ.get("XDG_CONFIG_HOME", "")):
        base = pathlib.Path(value)
    elif sys.platform == "darwin":
        base = home() / "Library" / "Application Support"
    else:
        base = home() / ".config"
    return base / APP_NAME


def _data_dir() -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "data" / APP_NAME
    return _platform_directory("data", APP_NAME)


def _cache_dir(app_name: str) -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "cache" / app_name
    return _platform_directory("cache", app_name)


def _managed_temp_dir() -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "cache" / APP_NAME / "managed-temp"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise next_action.ActionableError(
                "LOCALAPPDATAが設定されていない", next_action="LOCALAPPDATAを設定した環境で再実行する"
            )
        return pathlib.Path(base) / APP_NAME / "managed-temp"
    return _platform_directory("cache", APP_NAME) / "managed-temp"


def _private_notes_dir(home_directory: pathlib.Path | None = None) -> pathlib.Path:
    if override := private_notes_override():
        return pathlib.Path(override).expanduser()
    return _implicit_private_notes_dir(home_directory)


def _implicit_private_notes_dir(home_directory: pathlib.Path | None = None) -> pathlib.Path:
    if (root := _storage_root()) is not None:
        return root / "private-notes"
    default = (pathlib.Path.home() if home_directory is None else home_directory) / "private-notes"
    if default.exists():
        return default
    return _platform_directory("data", APP_NAME) / "private-notes"


def account_home() -> pathlib.Path:
    if _HOST_PLATFORM == "win32":
        return _known_folder(_FOLDERID_PROFILE, "Profile")
    import pwd  # noqa: PLC0415

    return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)


def _user_namespace_homes() -> list[pathlib.Path]:
    """`unshare -r`などの中では自分のUIDが0に見え、`account_home`は`/root`を返す。
    名前空間を重ねると元のUIDも読めないため、起動元が持つホームを全部挙げる（別のアカウントのホームを持つこともある）。
    pyfltr: allow-comment(外部制約)
    """
    if _HOST_PLATFORM != "linux":
        return []
    import pwd  # noqa: PLC0415

    try:
        if pathlib.Path("/proc/self/uid_map").read_text(encoding="ascii").split() == ["0", "0", "4294967295"]:
            return []
    except OSError:
        return []
    homes = []
    for entry in pwd.getpwall():
        try:
            if os.stat(entry.pw_dir).st_uid == os.getuid():
                homes.append(pathlib.Path(entry.pw_dir))
        except OSError:
            continue
    return homes


@functools.cache
def real_user_locations() -> frozenset[str]:
    if _HOST_PLATFORM == "win32":
        account = account_home()
        local = known_local_app_data()
        app = local / APP_NAME
        paths = [
            app,
            app / "Cache",
            app / "managed-temp",
            local / _PLANS_VIEWER_APP_NAME / "Cache",
            app / "private-notes",
            account / "private-notes",
        ]
    else:
        paths = [path for account in (account_home(), *_user_namespace_homes()) for path in _posix_locations(account)]
    return frozenset(_key(path) for path in paths)


def _posix_locations(account: pathlib.Path) -> list[pathlib.Path]:
    paths = [
        account / ".local" / "state" / APP_NAME,
        account / ".config" / APP_NAME,
        account / ".local" / "share" / APP_NAME,
        account / ".cache" / APP_NAME / "managed-temp",
        account / ".cache" / _PLANS_VIEWER_APP_NAME,
        account / ".local" / "share" / APP_NAME / "private-notes",
        account / "private-notes",
    ]
    if _HOST_PLATFORM == "darwin":
        support = account / "Library" / "Application Support" / APP_NAME
        caches = account / "Library" / "Caches"
        paths.extend(
            (
                support,
                support / "private-notes",
                caches / APP_NAME / "managed-temp",
                caches / _PLANS_VIEWER_APP_NAME,
            )
        )
    return paths


def _key(path: pathlib.Path | str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _flag(name: str) -> bool:
    return bool(runtime_environment.environment().get(name) or os.environ.get(name))


def _checked(path: pathlib.Path) -> pathlib.Path:
    if _flag(ALLOW_USER_STORAGE_ENV) or _key(path) not in real_user_locations():
        return path
    if any(_flag(name) for name in TEST_ENVS):
        raise UserStorageRefused(
            f"試験中に実ユーザーの保存先を解決しようとした: {path}",
            next_action=(
                "試験の隔離（`agent_toolkit._testing.isolation`）が向ける一時領域を使うよう、"
                + "試験か対象の処理を直す。リポジトリの外に置いた試験は、dotfilesのルートで"
                + "`uv run --frozen pytest -n 0 -c pyproject.toml --rootdir . <試験の絶対パス>`を実行すると隔離が掛かる。"
                + "CLIを手で試す時は`scripts/atk_sandbox.py`で隔離した環境を作る"
            ),
        )
    if relocated := _temporarily_relocated():
        raise UserStorageRefused(
            f"保存先の付け替えが一部だけのため、実ユーザーの保存先を解決しようとした: {path}"
            + f"（一時領域へ付け替え済み: {', '.join(relocated)}）",
            next_action=(
                f"{STORAGE_ROOT_ENV}で全ての保存先を付け替えるか、付け替えを全て外して再実行する。"
                + "CLIを手で試す時は`scripts/atk_sandbox.py`で隔離した環境を作る"
            ),
        )
    return path


def refuse_one_off_write(directory: pathlib.Path) -> None:
    """関数を`python -c`・標準入力・一時領域のスクリプトから試す呼び出しが、実ユーザーの状態を書くのを断る。
    読むだけの調査は止めないよう、保存先を求める時でなく、書く直前に呼ぶ。 pyfltr: allow-comment(判断の理由)
    """
    if not _one_off_program() or _flag(ALLOW_USER_STORAGE_ENV) or _key(directory) not in real_user_locations():
        return
    example = (
        f"$env:{STORAGE_ROOT_ENV} = (New-Item -ItemType Directory (Join-Path $env:TEMP (New-Guid))).FullName; <同じコマンド>"
        if _HOST_PLATFORM == "win32"
        else f'{STORAGE_ROOT_ENV}="$(mktemp -d)" <同じコマンド>'
    )
    raise UserStorageRefused(
        f"単発のPythonから、実ユーザーの保存先へ会話の状態を書こうとした: {directory}",
        next_action=f"保存先を一時領域へ付け替えて試す: `{example}`",
    )


def _one_off_program() -> bool:
    program = getattr(sys.modules.get("__main__"), "__file__", None)
    if program is None or program == "<stdin>":
        return True
    # 配布物そのものが一時領域に置かれることもある。 pyfltr: allow-comment(判断の理由)
    path = _key(program)
    package = _key(pathlib.Path(__file__).parents[2])
    if path.startswith(package + os.sep):
        return False
    return any(path.startswith(root + os.sep) for root in _temporary_roots())


def _temporary_roots() -> list[str]:
    roots = [_key(tempfile.gettempdir())]
    if os.name == "posix":
        roots.extend(_key(path) for path in ("/tmp", "/var/tmp"))  # noqa: S108
    roots.extend(path for path in real_user_locations() if path.endswith(os.sep + "managed-temp"))
    return roots


def _temporarily_relocated() -> tuple[str, ...]:
    environment = runtime_environment.environment()
    caller = runtime_environment.current()
    key = (
        tuple(environment.get(name) for name in RESOLUTION_ENVIRONMENT_NAMES),
        None if caller is None else str(caller.cwd),
        real_user_locations(),
        tempfile.gettempdir(),
    )
    return _relocated_for(key)


@functools.lru_cache(maxsize=16)
def _relocated_for(_key_values: tuple[object, ...]) -> tuple[str, ...]:
    real = real_user_locations()
    temporary = _temporary_roots()
    relocated: list[str] = []
    for label, resolve in (
        ("state", _state_dir),
        ("config", _config_dir),
        ("data", _data_dir),
        ("managed-temp", _managed_temp_dir),
        ("private-notes", _private_notes_dir),
    ):
        try:
            candidate = _key(resolve())
        except ValueError, OSError, ImportError:
            continue
        if candidate not in real and any(candidate.startswith(root + os.sep) for root in temporary):
            relocated.append(label)
    return tuple(relocated)
