"""`update-dotfiles`が公開した配布物を求め、常駐をそこへ移し、中身の世代を比べる。

process-loopのスーパーバイザーと`atk serve`は、作業ツリーから起動しても公開中の配布物へ移って動く。
作業ツリーは更新とレーンの取り込みで常駐の稼働中に変わり、新旧のコードが混ざるためである。
配布物を作る側は`pytools/_internal/local_plugin_release.py`にある。
pyfltr: allow-comment(判断の理由)
"""

import hashlib
import json
import os
import pathlib
import subprocess
from typing import NoReturn

from agent_toolkit._common import json_file, plugin_environment, plugin_root_leases
from agent_toolkit._common.service_code_identity import code_digest

LOCAL_MARKETPLACE = ".local-plugin-marketplace"
PUBLISHED_SOURCE = "published-source.json"
_MARKETPLACE_CATALOG = pathlib.Path(".claude-plugin") / "marketplace.json"
_RELEASES = "releases"
_TEST_SUFFIXES = ("_test.py", "_test.ts", ".test.ts", ".test.tsx")
_DISTRIBUTED_TEST_RECORD = "test_durations.json"


def is_test_only(path: pathlib.PurePath) -> bool:
    return path.name.endswith(_TEST_SUFFIXES) or path.name == "conftest.py" or "_testing" in path.parts


def is_distributed(path: pathlib.PurePath) -> bool:
    """所要の記録は、配布先の`atk verify-command`が少数の試験を見分けるために読む。 pyfltr: allow-comment(判断の理由)"""
    return not is_test_only(path) or path.name == _DISTRIBUTED_TEST_RECORD


def generation(plugin_root: pathlib.Path) -> str:
    """フック・MCPの設定・画面の資産・スキルの資料も後任へ届けるため、試験と試験補助（`_testing/`）を除く全てのフ
    ァイルを比べる。
    バージョン番号は含めない。
    公開のたびにバージョンだけが変わり内容が同じ配布物でも交代させていたため、`plugin.json`は`version`を除いて比べる。
    pyfltr: allow-comment(判断の理由)
    """
    files = sorted(
        path
        for path in plugin_root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and not is_test_only(path.relative_to(plugin_root))
    )
    code = code_digest("", ((path.relative_to(plugin_root), _without_version(path)) for path in files))
    lock = plugin_root / "scripts" / "launch.py.lock"
    dependencies = hashlib.sha256(lock.read_bytes()).hexdigest()[:12] if lock.is_file() else "nolock"
    return f"code-{code[:12]}+deps-{dependencies}"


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


def _containing_marketplace(plugin_root: pathlib.Path) -> pathlib.Path | None:
    parents = plugin_root.parents
    if len(parents) > 2 and parents[1].name == _RELEASES and parents[2].name == LOCAL_MARKETPLACE:
        return parents[2]
    return None


def checkout(plugin_root: pathlib.Path) -> pathlib.Path:
    marketplace = _containing_marketplace(plugin_root)
    return plugin_root.parent if marketplace is None else marketplace.parent


def published_root(running: pathlib.Path) -> pathlib.Path | None:
    """`pytools/_internal/local_plugin_release.py`の`marketplace_plugin_root`と同じ読み方で、別パッケージなので
    小さく持つ。 pyfltr: allow-comment(連動先)
    """
    marketplace = checkout(running) / LOCAL_MARKETPLACE
    try:
        catalog = json.loads((marketplace / _MARKETPLACE_CATALOG).read_text(encoding="utf-8"))
        source = next(item["source"] for item in catalog["plugins"] if item["name"] == "agent-toolkit")
        candidate = (marketplace / source).resolve()
    except OSError, ValueError, KeyError, TypeError, StopIteration:
        return None
    return candidate if all(path.is_file() for path in _launch_files(candidate)) else None


def newer_than_copy(running: pathlib.Path) -> pathlib.Path | None:
    marker = json_file.read_object(running.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER) or {}
    source = marker.get("source")
    if not isinstance(source, str) or not is_released(pathlib.Path(source)):
        return None
    published = published_root(pathlib.Path(source))
    return None if published == pathlib.Path(source) else published


def serving_root(launched: pathlib.Path) -> pathlib.Path:
    """`atk serve`が動く場所を返す。

    本モジュールより前のバージョンの配布物は、稼働中の世代を答えられず、`update-dotfiles`が反映を確かめられない。
    作業ツリーが先に新しくなり、公開中の配布物がまだ古い間は、起動した場所のまま動かす。
    pyfltr: allow-comment(判断の理由)
    """
    published = published_root(launched)
    if published is None or not (published / "agent_toolkit" / "_common" / pathlib.Path(__file__).name).is_file():
        return launched
    return published


def is_released(plugin_root: pathlib.Path) -> bool:
    return _containing_marketplace(plugin_root) is not None


def serving_generation(plugin_root: pathlib.Path) -> str:
    """`atk serve`が稼働中のバージョンとして答え、`update-dotfiles`が照合する値を返す。

    中身が配布物と同じでも、作業ツリーから動く間は次の更新で混ざるため、別の値にする。
    pyfltr: allow-comment(判断の理由)
    """
    return generation(plugin_root) + ("" if is_released(plugin_root) else "+checkout")


def published_source(dotfiles: pathlib.Path) -> str | None:
    commit = (json_file.read_object(dotfiles / LOCAL_MARKETPLACE / PUBLISHED_SOURCE) or {}).get("commit")
    return commit if isinstance(commit, str) and commit else None


def _launch_files(plugin_root: pathlib.Path) -> list[pathlib.Path]:
    names = ["scripts/launch.py", "agent_toolkit/atk.py", *(["scripts/atk.cmd"] if os.name == "nt" else [])]
    return [plugin_root / name for name in names]


def restart_argv(plugin_root: pathlib.Path, arguments: list[str]) -> list[str]:
    """起動器は依存環境のPythonへ`execve`するので、PIDも祖先も変わらない。
    Windowsの`os.execv`は新しいプロセスを起こして今のプロセスを終えるため、親が残らず、通常のランチャーを使う。
    pyfltr: allow-comment(外部制約)
    """
    script = plugin_root / "agent_toolkit" / "atk.py"
    if os.name == "nt":
        if plugin_environment.native_launcher() is None:
            return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/c", str(plugin_root / "scripts" / "atk.cmd"), *arguments]
        return plugin_environment.launch_tool_command(plugin_root, "--prepare-if-missing", str(script), *arguments)
    launch = plugin_root / "scripts" / "launch.py"
    return [str(plugin_environment.base_python()), str(launch), "--prepare-if-missing", str(script), *arguments]


def restart(plugin_root: pathlib.Path, arguments: list[str]) -> NoReturn:
    """Windowsの`os.execv`は引数を空白でつなぐだけなので、空白を含む引数は引用符で囲んで渡す。
    pyfltr: allow-comment(外部制約)
    """
    argv = restart_argv(plugin_root, arguments)
    release_inherited_locks()
    plugin_root_leases.release_own_uses()
    os.execv(argv[0], [subprocess.list2cmdline([value]) for value in argv] if os.name == "nt" else argv)


def restart_in_foreground(plugin_root: pathlib.Path, arguments: list[str]) -> int:
    """端末から起動した人へ、サーバーが終わるまで制御を返さず、終了コードを渡す。

    Windowsの`os.execv`は今のプロセスを先に終えるため、子として起こして待つ。
    Ctrl+Cは同じコンソールの子にも届くので、待つ側は子が終わるまで待ち続ける。
    pyfltr: allow-comment(外部制約)
    """
    if os.name != "nt":
        restart(plugin_root, arguments)
    with subprocess.Popen(restart_argv(plugin_root, arguments)) as process:
        plugin_root_leases.release_own_uses()
        while True:
            try:
                return process.wait()
            except KeyboardInterrupt:
                continue


def release_inherited_locks(fd_directory: pathlib.Path = pathlib.Path("/proc/self/fd")) -> None:
    """起動し直し先の起動器は新しい世代の環境のロックを取り直すので、古い環境のロックを持ち越すと、起動し直しのたびに記
    述子が増え、古い環境を回収できなくなる。 pyfltr: allow-comment(判断の理由)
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
