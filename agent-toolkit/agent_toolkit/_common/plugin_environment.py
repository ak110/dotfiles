"""依存導入前にscripts/launch.pyが使うため、標準ライブラリだけに依存する。 pyfltr: allow-comment(判断の理由)"""

import errno
import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
lazy import logging
lazy import shutil
lazy import sysconfig
lazy import tomllib

from agent_toolkit._common import inherited_venv, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.native_launch import launch_tool_command as launch_tool_command
from agent_toolkit._common.native_launch import launch_uv_arguments as launch_uv_arguments
from agent_toolkit._common.native_launch import launch_uv_cache as launch_uv_cache
from agent_toolkit._common.native_launch import native_launcher as native_launcher
lazy from agent_toolkit._common import delegated_session, plugin_manifest, shell_tokens, windows_powershell

RUNTIME_DATA_ENV = "AGENT_TOOLKIT_RUNTIME_DATA"
RUNTIME_ENVIRONMENT_ENV = inherited_venv.PLUGIN_RUNTIME_ENVIRONMENT_KEY
DEPENDENCY_SCRIPT = Path("scripts/launch.py")
_READY_FILE = ".agent-toolkit-dependencies-ready"
_PREPARE_LOCK_TIMEOUT = 300.0
_PREPARE_LOCK_INTERVAL = 0.1
LAUNCH_UV_CACHE = ".launch-uv-cache"
_SESSION_START_ENV_FILE = re.compile(r"sessionstart-hook-[0-9]+\.sh")
_WINDOWS_MACHINES = {"win-amd64": "AMD64", "win-arm64": "ARM64", "win32": "x86"}


def runtime_data(environment: Mapping[str, str]) -> Path:
    """端末・Claude Code・Codexと導入後のウォームアップが同じ配布バージョンの環境を共用できるよう、ホストごとに異なる
    plugin dataはユーザーデータ領域へ書き込めない場合だけ使う。 pyfltr: allow-comment(判断の理由)
    """
    if value := environment.get(RUNTIME_DATA_ENV):
        return Path(value).expanduser().resolve()
    home = storage_locations.home_in(environment)
    if sys.platform == "win32":
        base = Path(storage_locations.environment_directory("LOCALAPPDATA", environment) or home / "AppData/Local")
    elif sys.platform == "darwin":
        base = home / "Library/Application Support"
    else:
        base = Path(storage_locations.environment_directory("XDG_DATA_HOME", environment) or home / ".local/share")
    candidates = [base / "agent-toolkit"]
    candidates.extend(Path(value) for name in ("CLAUDE_PLUGIN_DATA", "PLUGIN_DATA") if (value := environment.get(name)))
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if _writable_directory(resolved):
            return resolved
    return candidates[0].expanduser().resolve()


def _writable_directory(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return os.access(path, os.W_OK)


def base_python(python_executable: Path | None = None) -> Path:
    """`home`には別のPythonバージョンを指す`python`が置かれることがあるため、バージョン番号を含む名前を同名より
    先に探す。 pyfltr: allow-comment(外部制約)
    """
    executable = python_executable or Path(sys.executable)
    seen: set[Path] = set()
    while True:
        resolved = executable.resolve()
        seen.add(resolved)
        config = executable.parent.parent / "pyvenv.cfg"
        if not config.is_file() or not resolved.is_relative_to(config.parent.resolve()):
            return resolved
        settings: dict[str, str] = {}
        for line in config.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator:
                settings.setdefault(key.strip(), value.strip())
        # 標準の`venv`は`executable`と`version`、uvは`version_info`を書く。
        # Windowsでvenvから作ると`executable`もvenvを指すため、本体まで解決を続ける。 pyfltr: allow-comment(外部制約)
        candidates = [Path(settings["executable"])] if settings.get("executable") else []
        if home := settings.get("home"):
            version = (settings.get("version_info") or settings.get("version") or "").split(".")
            if len(version) >= 2:
                candidates.append(Path(home) / f"python{version[0]}.{version[1]}{executable.suffix}")
            candidates.append(Path(home) / executable.name)
        candidate = next((path for path in candidates if path.is_file() and path.resolve() not in seen), None)
        if candidate is None:
            return resolved
        executable = candidate


def dependency_lock(root: Path) -> Path:
    script = root / DEPENDENCY_SCRIPT
    return script.with_name(script.name + ".lock")


def project_environment(root: Path, environment: Mapping[str, str], *, python_executable: Path | None = None) -> Path:
    """ロックファイルは依存宣言（マニフェスト）と解決オプションも記録し、同期は宣言との一致を`--locked`で確かめるため、ロックファイルの
    内容だけで依存構成を識別する。 pyfltr: allow-comment(判断の理由)
    """
    return _current_environment(dependency_digest(root.resolve()), environment, python_executable)


def _current_environment(digest: str, environment: Mapping[str, str], python_executable: Path | None) -> Path:
    payload = {
        "lock": digest,
        # 作業ディレクトリの仮想環境と共有環境自身は、同じPython本体の別パスとして現れる。
        # 呼び出し元の文脈によらず同じ共有環境を得るため、Python本体だけで識別する。 pyfltr: allow-comment(判断の理由)
        "python": str(base_python(python_executable)),
        "platform": {"os": sys.platform, "machine": _machine()},
    }
    return _environment_from_payload(payload, environment)


def _machine() -> str:
    """Windowsの`platform.machine()`はWMIへ照会し、失敗すると`PROCESSOR_ARCHITECTURE`の値を使う。
    照会の成否と、起動経路ごとに渡る環境変数の違いで値が変わるため、Windowsでは実行中のPythonのビルド対象を使い、従来
    の`platform.machine()`と同じ表記へ対応付けて既存の共有環境の識別を保つ。 pyfltr: allow-comment(外部制約)
    """
    if sys.platform == "win32":
        name = sysconfig.get_platform()
        return _WINDOWS_MACHINES.get(name, name)
    return os.uname().machine


def _environment_from_payload(payload: object, environment: Mapping[str, str]) -> Path:
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded)
    return runtime_data(environment) / "environments" / digest.hexdigest()


def legacy_project_environment(root: Path, environment: Mapping[str, str], *, python_executable: Path) -> Path:
    """依存の固定内容が`uv.lock`だった旧形式のバージョンが使う共有環境を返す。

    現行のキーでは旧形式のバージョンの環境を特定できないため、Claude CodeかCodexの登録が旧形式のバージョンを指す間は、
    回収の側がこのキーで照合して環境を残す。 pyfltr: allow-comment(判断の理由)
    """
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project", {})
    build = data.get("build-system", {})
    if not isinstance(project, dict) or not isinstance(build, dict):
        raise ValueError(f"旧形式の依存定義を確認できない: {root}")
    tool = data.get("tool", {})
    return _environment_from_payload(
        {
            "dependency_project": {
                "project": {
                    key: project[key] for key in ("requires-python", "dependencies", "optional-dependencies") if key in project
                },
                "dependency-groups": data.get("dependency-groups", {}),
                "build-system": {key: build[key] for key in ("requires", "build-backend") if key in build},
                "uv": tool.get("uv", {}) if isinstance(tool, dict) else {},
            },
            "lock": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
            "python": str(base_python(python_executable)),
            "platform": {"os": sys.platform, "machine": _machine()},
        },
        environment,
    )


def dependency_digest(root: Path) -> str:
    return hashlib.sha256(dependency_lock(root).read_bytes()).hexdigest()


def registered_roots(target: Path) -> dict[Path, str]:
    try:
        value = json.loads((target / ".agent-toolkit-registered-roots.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(root, str)
        and Path(root).is_absolute()
        and isinstance(digest, str)
        and len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
        for root, digest in value.items()
    ):
        raise ValueError("共有環境の配布元登録が不正")
    return {Path(root): digest for root, digest in value.items()}


def register_source(root: Path, target: Path, environment: Mapping[str, str], *, python_executable: Path) -> None:
    roots = registered_roots(target)
    root = root.resolve(strict=True)
    digest = dependency_digest(root)
    if _current_environment(digest, environment, python_executable) != target:
        raise ValueError(f"準備から登録までに依存の固定内容が変わった: {root}")
    if roots.get(root) != digest:
        roots[root] = digest
        atomic_write(
            target / ".agent-toolkit-registered-roots.json",
            json.dumps({str(path): value for path, value in roots.items()}, ensure_ascii=False, sort_keys=True),
        )


def launch_environment(root: Path, environment: Mapping[str, str], *, selected: Path | None = None) -> dict[str, str]:
    result = dict(environment)
    inherited_venv.strip_inherited_venv(result)
    caller = dict(result)
    if "UV_PROJECT_ENVIRONMENT" in result:
        result[inherited_venv.CALLER_PROJECT_ENVIRONMENT_KEY] = result["UV_PROJECT_ENVIRONMENT"]
    selected_text = str(project_environment(root, environment) if selected is None else selected)
    result[RUNTIME_DATA_ENV] = str(runtime_data(environment))
    result[RUNTIME_ENVIRONMENT_ENV] = selected_text
    result["UV_PROJECT_ENVIRONMENT"] = selected_text
    inherited_venv.record_launch_changes(result, caller)
    return result


def python_path(environment: Path) -> Path:
    return environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def prepared_python(root: Path, environment: Mapping[str, str]) -> Path | None:
    return prepared_environment_python(project_environment(root, environment))


def prepared_environment_python(selected: Path) -> Path | None:
    executable = python_path(selected)
    if (selected / _READY_FILE).is_file() and executable.is_file():
        return executable
    return None


@contextmanager
def prepare_lock(environment: Path) -> Generator[None]:
    lock = environment.with_name(environment.name + ".prepare-lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as stream:
        _lock_file(stream, lock)
        try:
            yield
        finally:
            _unlock_file(stream)


def _lock_file(stream: BinaryIO, lock: Path) -> None:
    deadline = time.monotonic() + _PREPARE_LOCK_TIMEOUT
    stream.seek(0)
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                return
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EDEADLK}:
                    raise
                _wait_for_prepare_lock(lock, deadline, error)
    import fcntl  # noqa: PLC0415

    while True:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            _wait_for_prepare_lock(lock, deadline, error)


def _wait_for_prepare_lock(lock: Path, deadline: float, error: OSError) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(
            f"共有依存環境の準備のロックが{_PREPARE_LOCK_TIMEOUT:.0f}秒以内に解放されませんでした: {lock}"
        ) from error
    time.sleep(min(_PREPARE_LOCK_INTERVAL, remaining))


def _unlock_file(stream: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    import fcntl  # noqa: PLC0415

    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def publish_prepared_environment(root: Path, environment: Mapping[str, str], *, selected: Path | None = None) -> Path:
    target = project_environment(root, environment) if selected is None else selected
    atomic_write(target / _READY_FILE, "ready\n")
    record_source(root, target)
    return target


def record_source(root: Path, target: Path) -> None:
    try:
        _record_source(root, target)
    except (OSError, ValueError, TypeError) as error:
        logging.getLogger(__name__).warning(
            "共有環境とバージョンの対応を保存できませんでした: %s。%s と %s の内容・読み書き権限を確認してください。"
            "壊れたバージョン対応のJSONは退避して削除し、配布マニフェストの破損はプラグインの再インストールで復元してください。"
            "原因を解消してから元のプラグイン準備操作を再実行してください。起動可能な環境は保持しています",
            error,
            target / ".agent-toolkit-sources.json",
            root / ".claude-plugin/plugin.json",
        )


def _record_source(root: Path, target: Path) -> None:
    path = target / ".agent-toolkit-sources.json"
    try:
        sources = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sources = {}
    if not isinstance(sources, dict):
        raise ValueError(f"バージョン対応がオブジェクトではありません: {path}")
    manifest = plugin_manifest.read_if_present(root) or {}
    sources[str(root.resolve())] = manifest.get("version")
    atomic_write(path, json.dumps(sources, ensure_ascii=False, sort_keys=True))


def cli_environment(root: Path, environment: Mapping[str, str]) -> dict[str, str]:
    """`root`の`atk`が最初に解決される環境を返す。

    起動元の`PATH`には、消えうる一時ディレクトリや旧バージョンの`scripts`が積まれている。
    `root`の`scripts`が後ろにあっても、先頭へ移して旧い`atk`の実行を防ぐ。
    pyfltr: allow-comment(判断の理由)
    """
    result = dict(environment)
    scripts = str(root.resolve() / "scripts")
    path = result.get("PATH", "")
    entries = [entry for entry in path.split(os.pathsep) if entry != scripts] if path else []
    result["PATH"] = os.pathsep.join([scripts, *entries])
    result[RUNTIME_DATA_ENV] = str(runtime_data(environment))
    return result


ADJUST_SEARCH = r"""if [ -n "${BASH_VERSION-}" ]; then
  _atk_grep=$(declare -f grep 2>/dev/null) || _atk_grep=
  case "$_atk_grep" in
    *" -G --ignore-files --hidden "*)
      _atk_grep=${_atk_grep// -G --ignore-files --hidden / -G -J2 --ignore-files --hidden }
      eval "_atk_claude_grep ${_atk_grep#grep }"
      grep() {
        case "$*" in
          *"{"*"}"*) ;;
          *) _atk_claude_grep "$@"; return ;;
        esac
        local _atk_error _atk_status=0
        { _atk_error=$(_atk_claude_grep "$@" 2>&1 >&3 3>&-) || _atk_status=$?; } 3>&1
        case "$_atk_status:$_atk_error" in
          2:*"exceeds complexity limits"*)
            if [[ ! " $*" =~ \ -([[:alnum:]]*E|-ext) ]]; then
              local _atk_word _atk_out _atk_previous=
              for _atk_word in "$@"; do
                shift
                _atk_out=$_atk_word
                if [[ "$_atk_word" == *"\{"* || "$_atk_previous" =~ ^-([[:alnum:]]*e|-regexp)$ ]]; then
                  _atk_out=
                  while [ -n "$_atk_word" ]; do
                    case "$_atk_word" in
                      "\\"[\(\){}\|+?]*) _atk_out+=${_atk_word:1:1}; _atk_word=${_atk_word:2} ;;
                      "\\"?*) _atk_out+=${_atk_word:0:2}; _atk_word=${_atk_word:2} ;;
                      [\(\){}\|+?]*) _atk_out+="\\${_atk_word:0:1}"; _atk_word=${_atk_word:1} ;;
                      *) _atk_out+=${_atk_word:0:1}; _atk_word=${_atk_word:1} ;;
                    esac
                  done
                fi
                _atk_previous=$_atk_out
                set -- "$@" "$_atk_out"
              done
            fi
            _atk_claude_grep -P "$@"
            return ;;
        esac
        [ -z "$_atk_error" ] || printf '%s\n' "$_atk_error" >&2
        return "$_atk_status"
      } ;;
  esac
  _atk_find=$(declare -f find 2>/dev/null) || _atk_find=
  case "$_atk_find" in
    *" -S dfs -regextype findutils-default "*)
      eval "${_atk_find// -S dfs -regextype findutils-default / -S dfs -j2 -regextype findutils-default }" ;;
  esac
  unset _atk_grep _atk_find
fi
"""
"""Claude Codeは`grep`を組み込みの`ugrep`、`find`を組み込みの`bfs`を呼ぶ関数へ差し替える。
指定がなければ`ugrep`は論理CPUと同じ数、`bfs`は最大8本のスレッドを使う。
環境変数でもCPUの割り当てでも減らせないため、関数の本文へスレッドの数を足す。後ろに付く`-J`の指定が勝つ。
`ugrep`は`.{0,200}語.{0,200}`のような式を複雑すぎるとして拒否する。
拒否は標準入力を読む前に起きるため、その時だけ`-P`で引き直す。
`-P`は`-E`のない`\\{0,200\\}`の式を0件にするため、先に`{0,200}`の書き方へ直す。
標準の`grep`へ渡す案は、60MBの記録で2分以内に終わらない式があり、`.gitignore`の対象も探すため採らない。
`rg`は60MBの記録で0.3秒（`-P`は30秒）と速いが、オプションの違いで結果が変わるため使わない。
関数の文面が変わったバージョンでは何も変えず、差し替えた関数をそのまま使わせる。
測定はdocs/development/design-agents-server.md「同時に動かす委譲先の上限」にある。
pyfltr: allow-comment(外部制約)
"""


def claude_exports(scripts: str, data: str) -> str:
    """ヒアドキュメントか`< ファイル`を含むコマンドでは、Claude CodeのBashの標準入力が閉じないソケットのまま残り、入力を
    渡し忘れた`cat`などが時間の上限まで止まるため、先に空にする。 pyfltr: allow-comment(外部制約)
    """
    return f'\nexport PATH={scripts}:"$PATH"\nexport {RUNTIME_DATA_ENV}={data}\nexec </dev/null\n'


def persist_claude_environment(root: Path, environment: Mapping[str, str]) -> None:
    if not (value := environment.get("CLAUDE_ENV_FILE")):
        return
    root = root.resolve()
    scripts = shlex.quote(str(root / "scripts"))
    if os.name == "nt":
        # BashのPATHではドライブのコロンも区切りになるため、Git Bashの表記へ変換する。 pyfltr: allow-comment(外部制約)
        scripts = f'"$(cygpath -u {scripts})"'
    exports = claude_exports(scripts, shlex.quote(str(runtime_data(environment))))
    if delegated_session.is_delegated(environment):
        exports += ADJUST_SEARCH
    if (root / "agent_toolkit/_hooks/git_commit_msg.py").is_file():
        from agent_toolkit._common import commit_hook_environment  # noqa: PLC0415

        hooks = commit_hook_environment.claude_directory(storage_locations.process_home())
        with prepare_lock(hooks):
            exports += commit_hook_environment.install_claude(
                hooks,
                root,
                base_python=base_python() if os.name == "nt" else None,
                prepared=prepared_python(root, environment) if os.name == "nt" else None,
            )

    path = Path(value)
    with path.open("a", encoding="utf-8", newline="\n") as output:
        output.write(exports)
    if not _SESSION_START_ENV_FILE.fullmatch(path.name):
        return
    # Claudeは同じ会話の断片を名前順に読むため、後ろの断片にも新しい値を残す。 pyfltr: allow-comment(外部制約)
    for sibling in path.parent.iterdir():
        if (
            sibling.name > path.name
            and _SESSION_START_ENV_FILE.fullmatch(sibling.name)
            and not sibling.is_symlink()
            and sibling.is_file()
        ):
            with sibling.open("a", encoding="utf-8", newline="\n") as output:
                output.write(exports)


def launcher_command(root: Path, *, windows: bool | None = None) -> tuple[str, str]:
    is_windows = os.name == "nt" if windows is None else windows
    scripts = root / "scripts"
    argument_note = ""
    if is_windows:
        entry = scripts / shell_tokens.ATK_POWERSHELL
        if windows_powershell.can_run_script(entry):
            argument_note = (
                "\n空白や記号を含む値は単一引用符で囲み、値の中の ' は '' と書く。"
                "atkに渡す区切りも '--' と入力する（例: wi grep -F '--' '--needle'）。"
            )
        elif (executable := scripts / shell_tokens.ATK_EXECUTABLE).is_file():
            entry = executable
            argument_note = (
                "\n空白・改行・記号を含む値は単一引用符で囲む。"
                '" を含む値と、日本語の標準入力は、PowerShellが別の値に変えるため、UTF-8のファイルで渡す。'
            )
        else:
            entry = scripts / shell_tokens.ATK_BATCH
            argument_note = (
                "\n空白を含む値は単一引用符で囲む。"
                '改行・%・^・|・&・<・>・" を含む値と、日本語の標準入力は、cmd.exeかPowerShellが別の値に変えるため、'
                "UTF-8のファイルで渡す。"
            )
        return "& '" + str(entry).replace("'", "''") + "'", argument_note
    return shlex.quote(str(scripts / shell_tokens.ATK_POSIX)), argument_note


def cli_instructions(root: Path, *, windows: bool | None = None) -> str:
    is_windows = os.name == "nt" if windows is None else windows
    command, argument_note = launcher_command(root, windows=is_windows)
    version_note = "CLIはこの配布物と、そのバージョンの依存環境を使う。"
    if not is_windows and shutil.which(shell_tokens.ATK_POSIX):
        command = shell_tokens.ATK_POSIX
        version_note = "SSHの接続先でも`atk`で呼び、`releases/`の下のバージョンは選ばない。"
    shell = "Windows PowerShell 5.1で" if is_windows else ""
    if is_windows:
        argument_note += (
            "\nPowerShellではUTF-8の文書を Get-Content -LiteralPath '<絶対パス>' -Encoding utf8 -ErrorAction Stop で読む。"
            "JSONなら -Raw | ConvertFrom-Json、行範囲なら | Select-Object -Skip <開始行-1> -First <行数> を続ける。"
            "BOMなしで保存する時は [IO.File]::WriteAllText($絶対パス, $本文, [Text.UTF8Encoding]::new($false)) を使う。"
        )
    return (
        f"起動部分: {command}\n{shell}この起動部分へサブコマンドと引数を続けよ。"
        "長い出力は`atk`が保存先を示すので、原則としてパイプやリダイレクト（`2>&1`を含む）を使わず"
        "単独で呼ぶ（`--help`は絞ってよい）。Claude Codeでは、`atk agents wait`以外をパイプやファイルへ送ってよく、全文が届く"
        "（例外と詳細は`agent-toolkit:run-commands/SKILL.md`「`atk`の呼び出し」を参照）。"
        f"{version_note}{argument_note}"
    )
