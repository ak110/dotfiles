"""テストを開発機だけにある状態から切り離す隔離の共通定義。

リポジトリ直下の`conftest.py`（`pytools/`・`scripts/`）と`agent-toolkit/conftest.py`
（`agent_toolkit/`・`skills/`）は、本モジュールのfixtureを自身の名前空間へ代入し、すべてのテストへ自動で適用する。
隔離を起動範囲ごとに別定義にすると、範囲によって隔離する次元の集合が異なり、
開発機で成功したテストがCIだけで失敗する。定義をここへ1つにまとめ、すべての起動範囲へ同じ集合を適用する。

隔離する次元は次の6つとする。

- ホームディレクトリと設定ディレクトリの環境変数（試験モジュールの収集時を含む）
- private-notes（`AGENT_TOOLKIT_PRIVATE_NOTES`）
- 一時ディレクトリ
- Gitのglobal・system設定と、呼び出し元のrepo・indexの指定
- 開発セッションの環境変数（エージェント環境の判定、委譲先とprocess-loopの標識、
  親の`update-dotfiles`の実行状態、`AGENT_TOOLKIT_CONFIG_`で始まる設定の上書き）
- PATH上の開発機専用のエージェントCLI（`codex`・`claude`・`agy`）

試験モジュールが収集時にimportする製品モジュールは、`Path.home()`や`platformdirs`の値を定数へ確定する
（`pytools._internal.claude_common.INSTALLED_PLUGINS_PATH`など）。試験関数の開始時に環境変数を差し替えても
その定数は実ホームを指したまま残るため、`pytest_plugin`が`import_time_home`で収集区間だけホームを一時領域へ向ける。
差し替えをセッション全体へ広げると、xdistのworkerが祖先から継承する検証枠のロック位置
（pyfltrのユーザーキャッシュ配下）も変わり、worker同士が互いの解放を待つため、収集区間に限る。

環境変数`AGENT_TOOLKIT_TEST_GIT`へGitの実行ファイルの絶対パスを指定すると、テストへ渡すPATHの先頭へ
そのGitを`git`の名前で置く。実Gitを起動するテストを、開発用Gitとは異なるバージョン（agent-toolkitが対応する最低バージョンなど）で
実行するために使う。

パッケージを取得して起動するツール（uv、pnpmの`dlx`、corepackなど）を実際に動かすテストは、
`share_package_caches`で取得物の保存先だけをホストと共有する。ホームと設定ディレクトリを隔離したままだと、
テストのたびに空の保存先へ取得し直し、1件あたり数秒から十数秒かかる。

リポジトリ直下から`agent-toolkit/`配下を指定して起動すると両方のconftestが読まれるが、
fixtureの名前が同じであるため、テストに近い側の定義だけが適用される。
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
import traceback
import typing
from collections.abc import Callable, Generator, Iterable, Mapping

import platformdirs
import psutil
import pytest

from agent_toolkit._atk import launch_admission_port  # noqa: E402
from agent_toolkit._common import isolated_environment, storage_locations
lazy from agent_toolkit._agents_server import launch_admission as _launch_admission
lazy from agent_toolkit._agents_server import service_forward
lazy from agent_toolkit._atk import usage_refresh
lazy from agent_toolkit._atk.managed_temp import auto_sweep
lazy from agent_toolkit._atk.wi import background_sync
lazy from agent_toolkit._atk.wi import filenames as wi_filenames
lazy from agent_toolkit._common import session_activity

# 入口（atk.py）を通らずに表示や監査の関数を呼ぶ試験でも、起動と同じ判定を使う。  pyfltr: allow-comment
launch_admission_port.register(lambda: _launch_admission)

AGENT_CLI_NAMES = ("codex", "claude", "agy", "opencode")

TEST_GIT_ENVIRONMENT_NAME = "AGENT_TOOLKIT_TEST_GIT"
HOME_ENVIRONMENT_NAMES = isolated_environment.HOME_ENVIRONMENT_NAMES
CONFIG_DIRECTORY_ENVIRONMENT_NAMES = isolated_environment.CONFIG_DIRECTORY_ENVIRONMENT_NAMES
is_development_session_name = isolated_environment.is_development_session_name
_GIT_IDENTITY_NAME = "test"
_GIT_IDENTITY_EMAIL = "test@example.invalid"
# `git rev-parse --local-env-vars`が示す呼び出し元のGit指定を、設定の差し替えより先に解除する。
# commit hookのGIT_DIRを残すと、一時repoのinitが元repoの設定を書き換える。
_GIT_LOCAL_ENVIRONMENT_NAMES = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)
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
            service_forward.READY_UNBOUNDED_ENV,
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
# 取得物の保存先を指定する環境変数。`share_package_caches`がホストの位置へ向ける。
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


def build_isolated_path(path_value: str, link_root: pathlib.Path) -> str:
    """PATHのうちエージェントCLIを含むディレクトリを、CLI以外の項目へのリンクだけを持つディレクトリへ置き換える。

    ディレクトリごと外すと、同じ場所にある`uv`などテストが使うツールまで解決できなくなるため、
    CLI以外の項目はシンボリックリンクで残す。リンクを作成できない環境（権限のないWindowsなど）では、
    CLIを解決できない状態を優先し、そのディレクトリをPATHから外す。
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
        # Windowsのwhichは名前ごとにPATHEXTを走査する。実在する候補だけを照会し、
        # CLIを含まないPATH項目への同じファイル属性照会の反復を省く。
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


def build_test_git_directory(git: str, link_root: pathlib.Path) -> pathlib.Path:
    """`git`が指す実行ファイルを`git`の名前で解決できるディレクトリを作成し、そのパスを返す。

    指定先が実行できない場合は、開発用Gitで実行した結果を指定したGitでの結果と取り違えないよう、テストを始めずに失敗させる。
    """
    executable = pathlib.Path(git)
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise pytest.UsageError(f"{TEST_GIT_ENVIRONMENT_NAME}にはGitの実行ファイルの絶対パスを指定する: {git}")
    link_root.mkdir(parents=True, exist_ok=True)
    (link_root / "git").symlink_to(executable)
    version = subprocess.run(
        [str(link_root / "git"), "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if version.returncode != 0 or not version.stdout.startswith("git version "):
        raise pytest.UsageError(f"{TEST_GIT_ENVIRONMENT_NAME}のGitを起動できない（終了{version.returncode}）: {git}")
    return link_root


@pytest.fixture(name="_isolated_path_value", scope="session")
def isolated_path_value(tmp_path_factory: pytest.TempPathFactory) -> str:
    path_value = build_isolated_path(
        without_parent_venv_path(_HOST_ENVIRON.get("PATH", "")), tmp_path_factory.mktemp("isolated-path")
    )
    if git := os.environ.get(TEST_GIT_ENVIRONMENT_NAME):
        directory = build_test_git_directory(git, tmp_path_factory.mktemp("test-git"))
        path_value = os.pathsep.join((str(directory), path_value))
    return path_value


@pytest.fixture(name="_isolate_development_state", autouse=True)
def isolate_development_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, _isolated_path_value: str
) -> Generator[None]:
    # 試験が自分の`monkeypatch.undo()`を途中で呼んでも隔離が外れないよう、専用の差し替えで保つ。  # pyfltr: allow-comment
    # 試験の差し替えを先に戻してから隔離を外し、試験の後に隔離の値を残さない。  # pyfltr: allow-comment
    with pytest.MonkeyPatch.context() as patch:
        apply_development_state_isolation(tmp_path, patch, _isolated_path_value)
        yield
        monkeypatch.undo()


def apply_development_state_isolation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, path_value: str) -> None:
    """6つの次元の隔離を適用する。

    差し替えた環境変数はテストが起動する子プロセスへも継承され、子は既定で`env`を渡さずにこの隔離を使う。
    子だけをホストへ戻すと、親が隔離下で準備・比較する状態と子が読む状態が一致しない。
    `host_environ`や`restore_host_environment`でホストへ戻すのは、ホストの状態自体を検証するテスト
    （miseのshimとして提供される`uv`・`node`の起動、委譲先CLIの実機テストなど）に限る。
    実行ファイルの解決だけなら絶対パスを子へ渡し、取得物のキャッシュだけなら`share_package_caches`を使う。
    """
    for name in (*isolated_environment.development_session_names(tuple(os.environ)), *_VENV_ENVIRONMENT_NAMES):
        monkeypatch.delenv(name, raising=False)
    # 解決処理は未設定だと実行環境の`~/private-notes/`を読み、実物の有無で結果が変わる。
    for name, value in isolated_environment.directory_variables(tmp_path).items():
        monkeypatch.setenv(name, value)
    # 子プロセスへも継承し、実ユーザーの保存先への解決を拒否させる。  # pyfltr: allow-comment
    monkeypatch.setenv(storage_locations.TEST_ISOLATION_ENV, "1")
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # miseは作業ディレクトリの祖先から設定を探す。テストの一時領域が実ホームの配下にあると、HOMEを差し替えた子プロセスの
    # miseが祖先の`~/.config/mise/config.toml`を未信頼のプロジェクト設定として読んで失敗するため、探索をテスト領域で止める。
    monkeypatch.setenv("MISE_CEILING_PATHS", str(tmp_path))
    for name in _GIT_LOCAL_ENVIRONMENT_NAMES:
        monkeypatch.delenv(name, raising=False)
    # 識別情報を環境変数で与え、global・system設定を遮断する。テストが生成した作業ツリーを所有者差で
    # 拒否しないよう、`safe.directory=*`をコマンドスコープの設定として与える。
    # 環境変数は`git config user.*`より優先されるため、既存のリポジトリ生成箇所の設定は残してよい。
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
    # CIにはエージェントCLIがない。開発機でも同じ条件にし、偽の実装へ差し替えていないテストを開発機で失敗させる。
    monkeypatch.setenv("PATH", path_value)
    # 明示操作を残し、試験から起動する別のCLIにも自動処理を止める環境を渡す。  # pyfltr: allow-comment
    monkeypatch.setenv(auto_sweep.DISABLE_AUTOMATIC_SWEEP_ENV, "1")
    monkeypatch.setenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV, "1")
    monkeypatch.setenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV, "1")
    # その秒の最初の連番を固定し、追加したWIの名前を試験が予測できるようにする。  # pyfltr: allow-comment
    monkeypatch.setattr(wi_filenames, "_first_seq", lambda: 1)
    # 管理サービスのreadyを30秒で打ち切らず、高負荷のcold導入でも合否を変えない。  # pyfltr: allow-comment
    # 停止はpytest-timeoutで検出する。  # pyfltr: allow-comment
    # 上限を確かめる試験は呼出元の環境を明示した辞書で渡し、この既定を継承しない。  # pyfltr: allow-comment
    monkeypatch.setenv(service_forward.READY_UNBOUNDED_ENV, "1")
    # 待ちへの登録は祖先のClaude・Codexで変わるため、試験の自プロセスを起動元にする。  # pyfltr: allow-comment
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
# 拒否の差し替えより前の実装。試験が自分の起動したプロセスだけを選ぶ補助と、`own_process_tree`が使う。  # pyfltr: allow-comment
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
    """起動する実行ファイルが、`root`の下に試験が作った偽のスクリプトかを返す。  pyfltr: allow-comment

    試験が一時領域に作った偽のコマンド（`ssh`など）は実ホストを使わないため、名前だけで拒否しない。
    一時領域へコピーした実物や、一時領域の外を指すリンクは偽物とみなさない。
    """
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
    """`/proc`そのものの一覧（全プロセスの列挙）を求める引数かを返す。  pyfltr: allow-comment

    `/proc/<pid>`の下の読み取りは対象外。
    """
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
    """markerのない試験から、実OSのプロセス走査・実インストーラー・SSH・外部への接続を拒否する。  pyfltr: allow-comment

    拒否した操作は記録し、製品の処理が例外を捕まえて続けた場合も試験の終了時に失敗させる。
    実プロセスやOSの状態そのものが契約の試験は`real_host`のmarkerを付けて通常の実行に残し、
    走査の結果や接続先を入力として渡せる試験はその入力を差し替える。
    """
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
            f"markerの無い試験が{kind}を使おうとした: {detail!r} 呼出元={caller}"
            + f"（実OSが契約の試験は@pytest.mark.{REAL_HOST_MARKER}を付ける）"
        )
        refused.append(message)
        return AssertionError(message)

    def process_iter(*args: object, **kwargs: object) -> object:
        # psutil自身の`Process.children()`などが内部で使う走査は、自分の子孫を求めるため通す。  # pyfltr: allow-comment
        if sys._getframe(1).f_code.co_filename.startswith(_PSUTIL_DIRECTORY):
            return unrestricted_process_iter(*args, **kwargs)  # type: ignore[arg-type]
        raise refuse("実OSのプロセス走査", "psutil.process_iter")

    def pids() -> list[int]:
        if sys._getframe(1).f_code.co_filename.startswith(_PSUTIL_DIRECTORY):
            return unrestricted_pids()
        raise refuse("実OSのプロセス走査", "psutil.pids")

    def guard_listing(original: Callable[..., typing.Any], name: str) -> Callable[..., typing.Any]:
        # psutilは`/proc`の一覧から自分の子孫を求めるため通す。  # pyfltr: allow-comment
        # `Path.iterdir`・`os.walk`・`glob`もこの2関数を経由する。  # pyfltr: allow-comment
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

    # 試験の`monkeypatch.undo()`で拒否が外れないよう、専用の差し替えで保つ。  # pyfltr: allow-comment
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
    """プロセスの走査を、pytest自身とその子孫だけに限った入力へ差し替える。  pyfltr: allow-comment

    試験が起動したプロセスの検出・回収を確かめる試験は、共用ホストの無関係なプロセスを読まずに
    同じ契約を確かめられる。無関係なプロセスの属性も読まないため、長い引数のプロセスなどで合否が変わらない。
    独立したセッションへ切り離した子孫などホスト全体の走査が契約の試験は、代わりに`real_host`のmarkerを付ける。
    markerを付けた試験では、ファイル単位でこのfixtureを指定していても差し替えない。
    """
    if request.node.get_closest_marker(REAL_HOST_MARKER) is not None:
        return
    monkeypatch.setattr(psutil, "process_iter", _own_process_iter)
    monkeypatch.setattr(psutil, "pids", _own_pids)


@contextlib.contextmanager
def isolated_development_state(root: pathlib.Path) -> Generator[None]:
    root.mkdir(parents=True, exist_ok=True)
    # 同じrootへ入り直すと既存のリンクの作成が失敗し、CLIと同じディレクトリのツールがPATHから外れるため、区間ごとに作る。
    links = pathlib.Path(tempfile.mkdtemp(prefix="isolated-path-", dir=root))
    with pytest.MonkeyPatch.context() as monkeypatch:
        path_value = build_isolated_path(without_parent_venv_path(_HOST_ENVIRON.get("PATH", "")), links)
        apply_development_state_isolation(root, monkeypatch, path_value)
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
    """`environ`のホームと設定ディレクトリから、pnpmとcorepackが使う取得物の保存先を環境変数の形で返す。

    `PACKAGE_CACHE_ENVIRONMENT_NAMES`の変数が`environ`にあればその値を使い、なければ各ツールの規則で求める。
    pnpmはキャッシュを`cacheDir`、ストアを`storeDir`の公式資料（https://pnpm.io/settings/other 、
    https://pnpm.io/settings/store ）の順で決め、corepackは実装（`COREPACK_HOME`、`XDG_CACHE_HOME`、
    `LOCALAPPDATA`、ホーム配下の順）で決める。`platform`は`sys.platform`の値を受け取る。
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
    """uv、pnpm、corepackの取得物の保存先だけを、隔離前のホストの位置へ向ける。

    ホーム、設定ディレクトリ、`XDG_CACHE_HOME`は隔離したまま保ち、pyfltrの実行記録などはテストの一時ディレクトリへ残る。
    設定した環境変数はテストが起動する子プロセスへも継承される。
    """
    for name, value in host_package_cache_environ().items():
        monkeypatch.setenv(name, value)


@pytest.fixture(name="share_mise_storage")
def share_mise_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """miseの保存先と信頼登録だけを、隔離前のホストの位置へ向ける。  pyfltr: allow-comment

    隔離した位置のままでは、作業領域から親をたどって見つかるホストのmiseの設定が未信頼になり、shimの起動が止まる。
    ホームと設定ディレクトリは隔離したまま保ち、設定した環境変数はテストが起動する子プロセスへも継承される。
    """
    for name, value in storage_locations.mise_directories(build_host_environ()).items():
        monkeypatch.setenv(name, value)


@contextlib.contextmanager
def import_time_home(home: pathlib.Path) -> Generator[None]:
    """区間の間だけホームと設定ディレクトリの環境変数を`home`配下へ向け、区間の終了時に戻す。

    `AGENT_TOOLKIT_RUNTIME_DATA`は`pytest_plugin`の`pytest_configure`が配布CLIの依存環境として固定するため変えない。
    区間内でimportされたモジュールが確定した定数は、区間の終了後も`home`配下を指す。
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


def restore_live_agents_environment(monkeypatch: pytest.MonkeyPatch, state_base: pathlib.Path) -> None:
    restore_host_environment(monkeypatch)
    monkeypatch.setenv("XDG_STATE_HOME", str(state_base))
    monkeypatch.setenv("LOCALAPPDATA", str(state_base))


def assert_development_state_isolated(tmp_path: pathlib.Path) -> None:
    """テストが何も設定していない状態で、6つの次元が`tmp_path`配下へ向くか除かれていることを確かめる。

    各起動範囲の固定テストが呼ぶ。隔離が適用されない範囲では、開発機は実物を読みCIは持たないため、
    同じテストの成否が実行環境で変わる。
    """
    home = tmp_path / "home"
    for name in HOME_ENVIRONMENT_NAMES:
        assert os.environ[name] == str(home), name
    for name in CONFIG_DIRECTORY_ENVIRONMENT_NAMES:
        assert pathlib.Path(os.environ[name]).is_relative_to(tmp_path), name
    # WindowsのKnownFolder APIは通常のAPPDATA指定より優先される。公開overrideを含め、
    # 入力値だけでなくplatformdirsが実際に返す保存先を確かめる。
    directories = platformdirs.PlatformDirs("isolation-probe", appauthor=False)
    for name in ("user_config_dir", "user_data_dir", "user_state_dir", "user_cache_dir", "site_data_dir"):
        # POSIXのsite_data_dirはシステム共通であり、ユーザー領域の環境変数では差し替わらない。
        if name == "site_data_dir" and sys.platform != "win32":
            continue
        assert pathlib.Path(getattr(directories, name)).is_relative_to(tmp_path), name
    assert os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] == str(tmp_path / "private-notes")
    assert tempfile.gettempdir() == str(tmp_path)
    assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull
    assert os.environ["GIT_CONFIG_SYSTEM"] == os.devnull
    for name in _GIT_LOCAL_ENVIRONMENT_NAMES:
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
