"""Claude Codeのplugin実体を参照する自ユーザーの稼働中プロセスを走査し、実体を回収してよいかを判定する。

plugin cacheのバージョンディレクトリは、起動中のClaude Codeセッションと、そのセッションが起動したhook・MCPが参照し続ける。
キャッシュの削除や、ファイルが欠けたキャッシュの削除と再導入は、この参照が終わったと判定できた実体に限る。
後継のバージョンの導入時刻や導入済みキャッシュの一覧は、参照の終了を判断する根拠にしない。
"""

import contextlib
import dataclasses
import json
import os
import pathlib
import sys
import typing

import filelock
import psutil
from agent_toolkit._common import atomic_file, delegated_session, process_identity

_ACCESS_DENIED = object()

_TERMINATED_STATUSES = frozenset({psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD})
# `node <package entry point>`形式でClaude Codeを起動する実行体の名前。
_NODE_EXECUTABLE_NAMES = frozenset({"node", "nodejs"})
# Claude Codeがhook・MCPの子プロセスへ渡すplugin rootの環境変数。
_PLUGIN_ROOT_ENV = "CLAUDE_PLUGIN_ROOT"
_RETIRED_HOLDERS = ".dotfiles-retired-holders.json"


def cache_lock(plugin_directory: pathlib.Path) -> filelock.FileLock:
    # Windowsの表記の大小差でも、入れ子が同じ再入可能なインスタンスを取得する。
    directory = pathlib.Path(os.path.normcase(str(plugin_directory.resolve())))
    directory.parent.mkdir(parents=True, exist_ok=True)
    # キャッシュを削除してもロック実体を消さない。入れ子の判定も同じ再入可能なロックを使う。
    return filelock.FileLock(
        directory.parent / f".{directory.name}.dotfiles-cache.lock",
        timeout=10,
        is_singleton=True,
        preserve_lock_file=True,
    )


@dataclasses.dataclass(frozen=True)
class ReferencingProcess:
    """稼働中の自ユーザーのプロセス1件の走査結果。

    `values`はplugin実体を指し得る値（作業ディレクトリ、実行ファイル、command lineの各要素、`CLAUDE_PLUGIN_ROOT`、
    `VIRTUAL_ENV`）である。
    `complete`は、これらの値をすべて取得できたかを示す。
    """

    pid: int
    label: str
    claude: bool
    values: tuple[str, ...]
    complete: bool


def scan() -> tuple[ReferencingProcess, ...]:
    windows = os.name == "nt"
    owner = psutil.Process().username() if windows else os.getuid()
    owner_attribute = "username" if windows else "uids"
    # Windowsのpsutilはゾンビと消滅中を返さず、状態の取得は  # pyfltr: allow-comment
    # 1件ごとに全プロセスの一覧を引くため取得しない。  # pyfltr: allow-comment
    attributes = ["name", "exe", "cmdline", "cwd", "environ", owner_attribute, *(() if windows else ("status",))]
    result: list[ReferencingProcess] = []

    for listed in psutil.process_iter():
        try:
            info = psutil.Process(listed.pid).as_dict(attributes, ad_value=_ACCESS_DENIED)
        except psutil.NoSuchProcess:
            continue
        process_owner = info.get("username") if windows else getattr(info.get("uids"), "real", None)
        if process_owner != owner or info.get("status") in _TERMINATED_STATUSES:
            continue
        result.append(_referencing_process(listed.pid, info))
    return tuple(result)


def _referencing_process(pid: int, info: dict[str, typing.Any]) -> ReferencingProcess:
    name_value, exe_value, cmdline_value = info.get("name"), info.get("exe"), info.get("cmdline")
    cwd_value, environ_value = info.get("cwd"), info.get("environ")
    name = name_value if isinstance(name_value, str) else ""
    exe = exe_value if isinstance(exe_value, str) else ""
    cmdline = [value for value in cmdline_value if isinstance(value, str)] if isinstance(cmdline_value, list) else []
    environ = environ_value if isinstance(environ_value, dict) else {}
    # 有効化した仮想環境から名前で起動したPythonは、Linuxでは実行ファイルが本体へ解決され、command lineにも環境が現れない。
    paths = (
        environ.get(key, "")
        for key in (
            _PLUGIN_ROOT_ENV,
            "VIRTUAL_ENV",
            delegated_session.PLUGIN_ROOT_ENV,
            delegated_session.CALLER_PLUGIN_ROOT_ENV,
        )
    )
    values = tuple(value for value in (cwd_value if isinstance(cwd_value, str) else "", exe, *cmdline, *paths) if value)
    # 作業ディレクトリと環境変数を読めないプロセス（他者が変更できないよう保護された実行体など）は参照先が欠ける。
    complete = all(value is not _ACCESS_DENIED for value in (cwd_value, exe_value, cmdline_value, environ_value))
    identified = bool(name or exe or cmdline)
    claude = not identified or _is_claude(name, exe, cmdline)
    label = _executable_name(name or exe or (cmdline[0] if cmdline else "")) or "不明"
    return ReferencingProcess(pid, f"{label} (pid {pid})", claude, values, complete and identified)


def holding_reasons(
    processes: tuple[ReferencingProcess, ...],
    directory: pathlib.Path,
    *,
    sessions_may_reference: bool = True,
    retired: bool = False,
) -> list[str]:
    """`directory`を回収してはいけない理由を返す。空なら参照の終了を判定できている。

    次のいずれかに当たる間は保持する。

    - 自ユーザーのプロセスの`ReferencingProcess.values`のいずれかが`directory`の配下を指す
    - `sessions_may_reference`が真で、Claude Codeセッションが稼働中。
      回収候補（`retired=True`）は、初回の回収判定で保存した世代が残る間だけ保持する。
      以後に起動したセッションは登録済みの導入先を解決し、他のキャッシュの明示参照は上の直接参照で保護する
    - Claude Codeのプロセス（Claude Codeか判定できないプロセスを含む）の参照先を取得できない
    """
    with cache_lock(directory.parent):
        targets = _path_strings(directory)
        reasons: list[str] = []
        if sessions_may_reference and retired:
            try:
                reasons.extend(
                    f"回収対象のキャッシュを参照する可能性のあるPID {identity.pid}が稼働中"
                    for identity in _retired_holders(directory, processes)
                    if identity.exists()
                )
            except (OSError, ValueError, TypeError, psutil.Error) as error:
                reasons.append(
                    f"回収対象のキャッシュの保持者記録を確認できない: {error}。"
                    "アクセス権と記録を確認してupdate-dotfilesを再実行する"
                )
        for process in processes:
            if any(_refers(value, target) for value in process.values for target in targets):
                reasons.append(f"{process.label}が参照中")
            elif not process.claude:
                continue
            elif not process.complete:
                reasons.append(f"Claude Code {process.label}の参照先を取得できない")
            elif sessions_may_reference and not retired:
                reasons.append(f"Claude Code {process.label}が稼働中")
        return reasons


def direct_references(processes: tuple[ReferencingProcess, ...], directory: pathlib.Path) -> list[str]:
    """`ReferencingProcess.values`のいずれかで`directory`の配下を指すプロセスを返す。

    pluginの実体ではない作業ツリー内の生成物を回収する判定に使い、plugin cacheのロックとセッション稼働による保持は含めない。
    """
    targets = _path_strings(directory)
    return [
        process.label for process in processes if any(_refers(value, target) for value in process.values for target in targets)
    ]


def mark_current(directory: pathlib.Path) -> None:
    with cache_lock(directory.parent):
        (directory / _RETIRED_HOLDERS).unlink(missing_ok=True)


def _retired_holders(
    directory: pathlib.Path, processes: tuple[ReferencingProcess, ...]
) -> tuple[process_identity.ProcessIdentity, ...]:
    path = directory / _RETIRED_HOLDERS
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        holders = []
        for process in processes:
            if not process.claude:
                continue
            try:
                holders.append(process_identity.ProcessIdentity.capture(psutil.Process(process.pid)))
            except psutil.NoSuchProcess:
                continue
        # 起動時に解決したキャッシュは後から変わらない。  pyfltr: allow-comment
        # 初回観測の全Claudeを候補とし、導入履歴や壁時計に依存せず参照中の実体を守る。  pyfltr: allow-comment
        # 後から起動した世代は加えず、長期稼働中の保持が新規起動で延びるのを防ぐ。  pyfltr: allow-comment
        atomic_file.atomic_write(
            path, json.dumps({"version": 1, "processes": [item.payload() for item in holders]}), fsync=True
        )
        return tuple(holders)
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("version"), int)
        or isinstance(value["version"], bool)
        or value["version"] != 1
        or not isinstance(value.get("processes"), list)
    ):
        raise ValueError(f"回収対象のキャッシュの保持者記録が不正: {path}")
    return tuple(
        process_identity.ProcessIdentity.parse(
            item, require_start_id=sys.platform.startswith("linux") or sys.platform == "darwin"
        )
        for item in value["processes"]
    )


def _path_strings(directory: pathlib.Path) -> tuple[str, ...]:
    candidates = [str(directory)]
    with contextlib.suppress(OSError):
        candidates.append(str(directory.resolve()))
    return tuple(dict.fromkeys(candidate.rstrip("/\\") for candidate in candidates))


def _refers(value: str, target: str) -> bool:
    start = value.find(target)
    while start >= 0:
        end = start + len(target)
        if end == len(value) or value[end] in "/\\":
            return True
        start = value.find(target, start + 1)
    return False


def _is_claude(name: str, exe: str, cmdline: list[str]) -> bool:
    # ネイティブ版はバージョン番号がファイル名になるため、起動に使った名前でも判定する。  pyfltr: allow-comment
    if any(_executable_name(value).lower() == "claude" for value in (name, exe, cmdline[0] if cmdline else "")):
        return True
    is_node = any(_executable_name(value).lower() in _NODE_EXECUTABLE_NAMES for value in (name, exe))
    return is_node and len(cmdline) >= 2 and "@anthropic-ai/claude-code" in cmdline[1].replace("\\", "/").lower()


def _executable_name(value: str) -> str:
    if not value:
        return ""
    return pathlib.PurePosixPath(value.replace("\\", "/")).name.removesuffix(".exe")
