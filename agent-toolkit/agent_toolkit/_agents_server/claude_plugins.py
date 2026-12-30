from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers.api import ObservedWatch

from agent_toolkit._agents_server import plugin_binding, plugin_root
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import (
    host_homes,
    json_file,
    plugin_manifest,
    private_directory,
    process_tree,
    watch_observer,
)

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")

_LOADABLE_SCOPES = frozenset({"user", "project", "local"})


_IN_USE_DIRECTORY = ".in_use"
"""`claude plugin list --json`は実行のたびに各導入先のこの配下へ一時ファイルを作成・改名・削除する（CLI 2.1.319
で観測）。
外さないと、再読み込みの一覧取得そのものが次の再読み込みを起こし、一覧取得の所要の周期で再読み込みを繰り返す。
pyfltr: allow-comment(外部制約)
"""


def _link_or_copy(source: str, destination: str) -> None:
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def _tree_fingerprint(source: Path) -> str:
    """監視は導入先の木と設定の親ディレクトリを広く見るため、内容の変わらないイベントでも再読み込みを要求する。
    1回の全量複製はCPUを約0.85秒使い、全セッションが同じイベントで別々に複製するため、複製の前に指紋を比べ、変化がなけれ
    ば複製を省く。 pyfltr: allow-comment(判断の理由)
    """
    digest = hashlib.blake2b(digest_size=16)
    for directory, subdirectories, files in os.walk(source):
        subdirectories[:] = sorted(name for name in subdirectories if name not in plugin_root.STABLE_PLUGIN_ROOT_EXCLUDED)
        base = Path(directory)
        for name in sorted(files):
            if name in plugin_root.STABLE_PLUGIN_ROOT_EXCLUDED:
                continue
            path = base / name
            status = path.lstat()
            target = os.readlink(path) if path.is_symlink() else ""
            digest.update(
                f"{path.relative_to(source).as_posix()}\0{status.st_mode}\0{status.st_size}\0{status.st_mtime_ns}\0{target}\n".encode(
                    "utf-8", "surrogateescape"
                )
            )
        for name in subdirectories:
            if (base / name).is_symlink():
                digest.update(f"{(base / name).relative_to(source).as_posix()}\0->{os.readlink(base / name)}\n".encode())
    return f"{source}:{digest.hexdigest()}"


_MARKETPLACES_FILE = "known_marketplaces.json"


class _MarketplaceDigests:
    """Claude CLIはマーケットプレイスの自動更新で各項目の`lastUpdated`だけを書き換える。
    プラグイン入力の意味は変わらないのに、すべての委譲先が一覧取得・指紋・`reload_plugins`を別々に行い、稼働中の
    agents_serverのCPUを使っていた（2026-12-09、24分で156件）。 pyfltr: allow-comment(外部制約)
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._digests: dict[Path, str | None] = {}

    @staticmethod
    def _digest(path: Path) -> str | None:
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        except OSError, ValueError:
            return f"unreadable:{os.urandom(8).hex()}"
        if isinstance(data, dict):
            data = {
                key: {k: v for k, v in value.items() if k != "lastUpdated"} if isinstance(value, dict) else value
                for key, value in data.items()
            }
        return hashlib.blake2b(json.dumps(data, sort_keys=True).encode(), digest_size=16).hexdigest()

    def remember(self, path: Path) -> None:
        with self._lock:
            self._digests.setdefault(path, self._digest(path))

    def changed(self, path: Path) -> bool:
        current = self._digest(path)
        with self._lock:
            known = path in self._digests
            previous = self._digests.get(path)
            self._digests[path] = current
        return not known or previous != current


_marketplace_digests = _MarketplaceDigests()


_WatchKey = tuple[Path, bool]


PLUGIN_PREPARATION_TIMEOUT = 120.0
_PREPARE_ATTEMPTS = 3


class PluginReloadError(RuntimeError):
    pass


class PluginPreparationError(PluginReloadError):
    def __init__(self, message: str, *, stage: str) -> None:
        super().__init__(message)
        self.stage = stage


class _InventoryUnavailable(PluginReloadError):
    pass


class _PluginCleanupError(PluginReloadError):
    pass


def allow_plugin_reload(session: SessionState) -> bool:
    return session.cli_turn_state == "idle" or session.cli_turn_state is None and session.terminal


RELOAD_TIMEOUT_RETRY_LIMIT = 3
RELOAD_TIMEOUT_RETRY_INTERVAL = 30.0


def _control_timeout(error: BaseException) -> bool:
    return isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError)


def _directory_family(root: Path) -> tuple[Path, str]:
    return root.parent.parent, root.name


def _published_directory_install(source: Path, installed: Path, marketplace_names: set[str]) -> bool:
    if _directory_family(source) != _directory_family(installed):
        return False
    marketplace = installed.parent.parent.parent
    catalogue = json_file.read_object(marketplace / ".claude-plugin/marketplace.json")
    if catalogue is None or not isinstance(name := catalogue.get("name"), str) or name not in marketplace_names:
        return False
    plugins = catalogue.get("plugins")
    return isinstance(plugins, list) and any(
        isinstance(entry, dict)
        and entry.get("name") == "agent-toolkit"
        and isinstance(path := entry.get("source"), str)
        and (published := _watch_path(str(marketplace / path))) is not None
        and _directory_family(published) == _directory_family(installed)
        for entry in plugins
    )


class _InstalledPlugin(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    id: str = Field(min_length=1)
    install_path: str = Field(alias="installPath", min_length=1)

    @field_validator("install_path")
    @classmethod
    def _absolute_path(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("Claudeの導入情報には絶対パスが必要")
        return value


def _watch_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    try:
        return Path(value).resolve()
    except OSError, RuntimeError, ValueError:
        return None


def _loaded_location(entry: dict[str, Any]) -> Any:
    """`directory`型のマーケットプレイスでは、`installPath`は読まれない写しを指し、写しがなくても値が残る。
    pyfltr: allow-comment(外部制約)
    """
    return entry.get("readFromFolder") or entry.get("installPath")


def _directory_catalogues(marketplaces: Path) -> set[Path]:
    """`directory`型では、配布元の一覧の`source`の書き換えだけで読み込み元が変わり、CLIの登録は変わらない。
    pyfltr: allow-comment(外部制約)
    """
    entries = (json_file.read_object(marketplaces) or {}).values()
    sources = [entry.get("source") for entry in entries if isinstance(entry, dict)]
    roots = [source.get("path") for source in sources if isinstance(source, dict) and source.get("source") == "directory"]
    return {path / ".claude-plugin/marketplace.json" for root in roots if (path := _watch_path(root)) is not None}


@dataclass(frozen=True)
class _WatchPlugin:
    install_path: Path


class _Changes(FileSystemEventHandler):
    def __init__(self) -> None:

        self.owners: frozenset[ClaudePluginReloader] = frozenset()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        paths = [Path(os.fsdecode(event.src_path))]
        if destination := getattr(event, "dest_path", ""):
            paths.append(Path(os.fsdecode(destination)))
        paths = [path for path in paths if path.name != _MARKETPLACES_FILE or _marketplace_digests.changed(path)]
        for owner in self.owners:
            if matched := next((path for path in paths if owner.matches(path)), None):
                owner.loop.call_soon_threadsafe(owner.mark_changed, matched)


class _SharedWatch:
    """agents_serverのプロセス内の接続が共有する、プラグイン入力の変更監視。
    ウォッチドッグが標準で選ぶObserver（Linuxでは`InotifyObserver`）は監視先ごとにinotifyのインスタンスを確保し、その上限は
    OSアカウント全体で共有される。
    接続ごとにObserverを持つと、同じ監視先も接続の数だけ確保し、数件の並行委譲で上限に届く。
    pyfltr: allow-comment(外部制約)
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._observer: Any = None
        self._watches: dict[_WatchKey, tuple[ObservedWatch, _Changes]] = {}

    @property
    def observer(self) -> Any:
        return self._observer

    def acquire(self, owner: ClaudePluginReloader, keys: set[_WatchKey]) -> None:
        added: list[_WatchKey] = []
        try:
            with self._lock:
                for key in sorted(keys, key=str):
                    self._add(owner, key)
                    added.append(key)
        except BaseException:
            self.release(owner, set(added))
            raise

    def release(self, owner: ClaudePluginReloader, keys: set[_WatchKey]) -> None:
        try:
            with self._lock:
                for key in keys:
                    entry = self._watches.get(key)
                    if entry is None:
                        continue
                    watch, handler = entry
                    handler.owners = handler.owners - {owner}
                    if not handler.owners:
                        del self._watches[key]
                        self._observer.unschedule(watch)
                if not self._watches and self._observer is not None:
                    self._observer.stop()
                    if self._observer.ident is not None:
                        self._observer.join()
                    self._observer = None
        except Exception as cleanup_error:
            raise _PluginCleanupError(
                "プラグイン変更監視の停止を確認できない。接続所有タスクの回収結果と例外ログを確認する"
            ) from cleanup_error

    def _add(self, owner: ClaudePluginReloader, key: _WatchKey) -> None:
        if self._observer is None:
            observer = watch_observer.new_observer()
            observer.start()
            self._observer = observer
        entry = self._watches.get(key)
        if entry is None:
            path, recursive = key
            handler = _Changes()
            try:
                watch = self._observer.schedule(handler, str(path), recursive=recursive)
            except BaseException:
                with contextlib.suppress(KeyError):
                    self._observer.remove_handler_for_watch(
                        handler, ObservedWatch(str(path), recursive=recursive, event_filter=watch_observer.CHANGE_EVENTS)
                    )
                raise
            entry = self._watches[key] = (watch, handler)
        entry[1].owners = entry[1].owners | {owner}


_shared_watch = _SharedWatch()


class _LoadedPlugin(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    version: str | None = None


class _ReloadResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    plugins: list[Any]
    error_count: int = Field(ge=0)


def _describe_expected(expected: dict[Path, tuple[str, str | None]]) -> str:
    return json.dumps(
        [{"name": name, "version": version, "path": str(path)} for path, (name, version) in sorted(expected.items())],
        ensure_ascii=False,
    )


def _describe_loaded(plugins: list[Any]) -> str:
    entries = [
        {key: entry.get(key) for key in ("name", "version", "path", "source")}
        if isinstance(entry, dict)
        else {"type": type(entry).__name__}
        for entry in plugins
    ]
    return json.dumps(entries, ensure_ascii=False)


class ClaudePluginReloader:
    def __init__(self, options: dict[str, Any], loop: asyncio.AbstractEventLoop) -> None:
        self.options = options
        self.loop = loop
        self._changed = asyncio.Event()
        self._generation = 0
        self._applied_generation = 0
        self._closed = False
        self._skill_generations: list[Path] = []
        self._fallback_roots: set[Path] = set()

        self._watch_keys: set[_WatchKey] | None = None
        self._roots: set[Path] = set()
        self._files: set[Path] = set()
        self._area: Path | None = None
        self._mirror: Path | None = None
        self.resource_root: Path | None = None
        self._shared_root: Path | None = None
        self._toolkit_index: int | None = None
        self._source: Path | None = None
        self._follow_installation = False
        self._reload_pending = False
        self._timeout_failures = 0
        self._retry_not_before = 0.0
        self._staged_fingerprint: str | None = None
        self._trigger: Path | None = None
        self.updated = False
        self.prepare_stage: str = "init"
        self._prepared = False
        self._outdated = False
        self.unreclaimed: list[process_tree.ReclaimError] = []

    @property
    def dirty(self) -> bool:
        return self._generation != self._applied_generation

    @property
    def plugin_path(self) -> Path | None:
        plugins = self.options.get("plugins", [])
        return self._shared_root or self.resource_root or (Path(plugins[0]["path"]) if plugins else None)

    @property
    def pending(self) -> bool:
        return self._reload_pending

    async def __aenter__(self) -> ClaudePluginReloader:
        try:
            await self.prepare()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def prepare(self) -> None:
        if self._prepared:
            return
        await run_file_operation(self._prepare)
        self._prepared = True
        if self._watch_keys is None:
            self._changed.clear()
        elif self._outdated:
            self.mark_changed()

    def _prepare(self) -> None:
        self.prepare_stage = "inspect_options"
        explicit_root = None
        for index, item in enumerate(self.options.get("plugins", [])):
            root = Path(item["path"])
            manifest = plugin_manifest.read(root)
            if manifest.get("name") == "agent-toolkit":
                if self._toolkit_index is not None:
                    raise PluginReloadError("明示toolkitが複数ある。SDK options.pluginsを確認する")
                self._toolkit_index = index
                explicit_root = root.resolve()
                self._source = plugin_root.plugin_source_root(root).resolve()

                version = manifest.get("version")
                self._follow_installation = isinstance(version, str) and self._source.name == version

        # 一覧を読んでから複製するまでに更新が進むと、古い配布物は消える。監視を始めるまでの更新は、通知も届かない。
        # どちらも、読み込み元の登録が変わったことで見分ける。 pyfltr: allow-comment(判断の理由)
        registration = self._registration()
        remaining = _PREPARE_ATTEMPTS
        while True:
            remaining -= 1
            self.prepare_stage = "plugin_list"
            try:
                installed = self._inventory()
            except _InventoryUnavailable as error:
                # 保持複製の導入元（`self._source`）は既に消えている場合があり、複製元にできない。
                # pyfltr: allow-comment(判断の理由)
                self._follow_installation = False
                self._disable_watch(error)
                return
            try:
                source = self._adopt(installed, explicit_root)
                break
            except OSError, PluginReloadError:
                previous, registration = registration, self._registration()
                if not remaining or registration == previous:
                    raise
        self.prepare_stage = "watch"
        self._set_watch_paths(installed, source)
        try:
            keys = self._watch_targets()
            _shared_watch.acquire(self, keys)
        except OSError as error:
            self._disable_watch(error)
        else:
            self._watch_keys = keys
            self._outdated = self._registration() != registration
        self.prepare_stage = "done"

    def _adopt(self, installed: list[_InstalledPlugin | _WatchPlugin], explicit_root: Path | None) -> Path | None:
        if self._source is not None and self._source != explicit_root and not self._follow_installation:
            roots = self._installed_roots(installed)
            if len(roots) == 1:
                current = roots.pop()
                marketplaces = {item.id.partition("@")[2] for item in installed if isinstance(item, _InstalledPlugin)}
                self._follow_installation = current == self._source or _published_directory_install(
                    self._source, current, marketplaces
                )
        source = self._select_source(installed)
        if self._follow_installation:
            if self._area is None:
                self._area = managed_temp.create_managed_temp("claude-plugin-input")
                (self._area / managed_temp.OWNER_FILE).write_text(managed_temp.owner_token(), encoding="ascii")
            self._mirror = self._area / "agent-toolkit"
            assert source is not None
            self.prepare_stage = "fingerprint"
            fingerprint = _tree_fingerprint(source)
            self.prepare_stage = "stage"
            staged = self._stage(source)
            self._switch(staged)
            self.resource_root = staged
            self._shared_root = self._share(source)
            self._staged_fingerprint = fingerprint
            assert self._toolkit_index is not None
            plugins = [dict(item) for item in self.options["plugins"]]
            plugins[self._toolkit_index]["path"] = str(self._mirror)
            self.options["plugins"] = plugins
        return source

    def _plugins_directory(self) -> Path:
        return host_homes.claude_config_dir({**os.environ, **self.options.get("env", {})}) / "plugins"

    def _registration(self) -> dict[Path, bytes | None]:
        plugins = self._plugins_directory()
        contents: dict[Path, bytes | None] = {}
        for path in (plugins / "installed_plugins.json", *_directory_catalogues(plugins / _MARKETPLACES_FILE)):
            try:
                contents[path] = path.read_bytes()
            except OSError:
                contents[path] = None
        return contents

    async def wait_for_change(self) -> None:
        await self._changed.wait()
        while True:
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=0.2)
            except TimeoutError:
                return

    def mark_changed(self, path: Path | None = None) -> None:
        if not self._closed and self._watch_keys is not None:
            if self._trigger is None:
                self._trigger = path
            self._generation += 1
            self._changed.set()

    def request_reload(self) -> None:
        self._reload_pending = True
        self._timeout_failures = 0
        self._retry_not_before = 0.0

    def wants_reload(self, session: SessionState | None) -> bool:
        return (
            self._reload_pending
            and not self._closed
            and session is not None
            and allow_plugin_reload(session)
            and self.loop.time() >= self._retry_not_before
        )

    async def reload_if_idle(self, client: Any, session: SessionState | None) -> None:
        if session is not None and allow_plugin_reload(session):
            await self.reload_pending(client, session.session_id)

    async def reload_pending(self, client: Any, session_id: str) -> None:
        if not self._reload_pending or self._closed or self.loop.time() < self._retry_not_before:
            return
        cwd = self.options.get("cwd")
        if cwd and not await run_file_operation(Path(cwd).is_dir):
            return
        self._reload_pending = False
        trigger, self._trigger = self._trigger, None
        try:
            await self.reload(client)
        except _PluginCleanupError:
            raise
        except Exception as error:  # noqa: BLE001  # 任意更新の境界。会話の失敗と分け、例外ログに残す
            if isinstance(error, _InventoryUnavailable) and cwd and not await run_file_operation(Path(cwd).is_dir):
                self.request_reload()
                return
            if _control_timeout(error):
                self._timeout_failures += 1
                if self._timeout_failures < RELOAD_TIMEOUT_RETRY_LIMIT:
                    self._reload_pending = True
                    self._trigger = trigger
                    self._retry_not_before = self.loop.time() + RELOAD_TIMEOUT_RETRY_INTERVAL
                    _LOG.warning(
                        "claude_plugin_reload_timed_out session_id=%s failures=%d retry_after=%.0fs",
                        session_id,
                        self._timeout_failures,
                        RELOAD_TIMEOUT_RETRY_INTERVAL,
                    )
                    return
            _LOG.exception("claude_plugin_reload_failed session_id=%s", session_id)
        else:
            self._timeout_failures = 0
            _LOG.info("claude_plugins_reloaded session_id=%s trigger=%s", session_id, trigger)

    def matches(self, path: Path) -> bool:
        if any(part in plugin_root.STABLE_PLUGIN_ROOT_EXCLUDED or part == _IN_USE_DIRECTORY for part in path.parts):
            return False
        if self._area is not None and path.is_relative_to(self._area):
            return False
        return any(path.is_relative_to(root) or root.is_relative_to(path) for root in self._roots) or any(
            path == file or file.is_relative_to(path) for file in self._files
        )

    def _inventory(self) -> list[_InstalledPlugin | _WatchPlugin]:
        command = [str(self.options.get("cli_path") or "claude")]
        if (sources := self.options.get("setting_sources")) is not None:
            command.extend(["--setting-sources", ",".join(sources)])
        if (settings := self.options.get("settings")) is not None:
            command.extend(["--settings", str(settings)])
        command.extend(["plugin", "list", "--json"])
        try:
            result = process_tree.run_with_timeout(
                command,
                cwd=self.options["cwd"],
                env={**os.environ, **self.options.get("env", {})},
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )
        except process_tree.ReclaimError as error:
            self.unreclaimed.append(error)
            raise _PluginCleanupError(
                "Claudeの導入一覧の子プロセスの停止を確認できない。"
                f"{error}。残存プロセスを終了してから同じcwd・設定のclaude plugin list --jsonを確認する"
            ) from error
        except subprocess.TimeoutExpired as error:
            raise _InventoryUnavailable(
                "Claudeの導入一覧が時間上限に達した（子プロセスは回収済み）。同じcwdと設定でclaude plugin list --jsonを確認する"
            ) from error
        except OSError as error:
            raise _InventoryUnavailable(
                f"Claudeの導入一覧を取得できない（{type(error).__name__}）。同じcwdと設定でclaude plugin list --jsonを確認する"
            ) from error
        if result.returncode:
            raise _InventoryUnavailable(
                f"Claudeの導入一覧を取得できない（終了コード{result.returncode}）。"
                "同じcwdと設定でclaude plugin list --jsonを確認する"
            )
        try:
            entries = TypeAdapter(list[Any]).validate_json(result.stdout)
        except ValidationError as error:
            raise _InventoryUnavailable(
                "Claudeの導入一覧の構造が不正。同じcwdと設定でclaude plugin list --jsonを確認する"
            ) from error
        cwd = Path(self.options["cwd"]).resolve()
        sources = self.options.get("setting_sources")
        items: list[_InstalledPlugin | _WatchPlugin] = []
        for entry in entries:
            plugin_id = entry.get("id") if isinstance(entry, dict) else None
            if isinstance(plugin_id, str) and plugin_id.startswith("agent-toolkit@"):
                plugin = self._toolkit_entry(entry, cwd, sources)
            else:
                plugin = self._watch_entry(entry, cwd, sources)
            if plugin is not None:
                items.append(plugin)
        return items

    @staticmethod
    def _toolkit_entry(entry: dict[str, Any], cwd: Path, sources: list[str] | None) -> _InstalledPlugin | None:
        scope = TypeAdapter(str).validate_python(entry.get("scope"), strict=True)
        if scope not in _LOADABLE_SCOPES or sources is not None and scope not in sources:
            return None
        if not TypeAdapter(bool).validate_python(entry.get("enabled"), strict=True):
            return None
        if scope != "user":
            project = TypeAdapter(str | None).validate_python(entry.get("projectPath"), strict=True)
            if project is None or (cwd / project).resolve() != cwd:
                return None
            if not Path(project).is_absolute():
                raise PluginReloadError("利用対象のprojectPathには絶対パスが必要。Claudeの導入状態を確認する")
        return _InstalledPlugin.model_validate({**entry, "installPath": _loaded_location(entry)})

    @staticmethod
    def _watch_entry(entry: Any, cwd: Path, sources: list[str] | None) -> _WatchPlugin | None:
        if not isinstance(entry, dict):
            _LOG.debug("プラグイン監視の対象外: 一覧項目がオブジェクトでない")
            return None
        scope, enabled = entry.get("scope"), entry.get("enabled")
        if not isinstance(scope, str) or scope not in _LOADABLE_SCOPES or sources is not None and scope not in sources:
            _LOG.debug("プラグイン監視の対象外: スコープが利用対象でない")
            return None
        if enabled is not True:
            _LOG.debug("プラグイン監視の対象外: enabledがtrueでない")
            return None
        if scope != "user" and _watch_path(entry.get("projectPath")) != cwd:
            _LOG.debug("プラグイン監視の対象外: projectPathが対象と一致しない")
            return None
        path = _watch_path(_loaded_location(entry))
        if path is None:
            _LOG.debug("プラグイン監視の対象外: 有効な読み込み元がない")
            return None
        return _WatchPlugin(path)

    @staticmethod
    def _installed_roots(installed: list[_InstalledPlugin | _WatchPlugin]) -> set[Path]:
        return {Path(item.install_path).resolve() for item in installed if isinstance(item, _InstalledPlugin)}

    def _select_source(self, installed: list[_InstalledPlugin | _WatchPlugin]) -> Path | None:
        if not self._follow_installation:
            return self._source
        candidates = self._installed_roots(installed)
        if len(candidates) != 1:
            raise PluginReloadError("有効toolkitの導入先が一意でない。同じcwdと設定でclaude plugin list --jsonを確認する")
        source = candidates.pop()
        if not source.is_dir():
            raise PluginReloadError(f"toolkitの導入先が存在しない: {source}。Claudeの導入状態を確認する")
        return source

    def _stage(self, source: Path | None) -> Path:
        assert self._area is not None and source is not None
        generation = private_directory.make_temporary(self._area, "generation-")
        try:
            shutil.copytree(
                source,
                generation,
                dirs_exist_ok=True,
                symlinks=True,
                ignore=shutil.ignore_patterns(*plugin_root.STABLE_PLUGIN_ROOT_EXCLUDED),
            )
            plugin_binding.bind(generation, plugin_root.SERVER_PLUGIN_ROOT)
        except BaseException:
            shutil.rmtree(generation)
            raise
        return generation

    def _share(self, source: Path) -> Path | None:
        """案内に載せるルートを、内容が同じなら会話を再開しても変わらない共有の写しにする。

        世代の写しはターンごとに別名で作って消すため、案内に使うと、毎ターン送り直しになり、前の案内のパスも消える。
        pyfltr: allow-comment(判断の理由)
        """
        try:
            return plugin_root.resolve_stable_plugin_root(source, independent=True)
        except (OSError, ValueError, managed_temp.ManagedTempError) as error:
            _LOG.warning("配布物の共有の写しを用意できないため、会話用の写しを案内する: source=%s error=%s", source, error)
            assert self.resource_root is not None
            self._fallback_roots.add(self.resource_root)
            return None

    def record_skill(self) -> None:
        if self.resource_root is not None and self.resource_root not in self._skill_generations:
            self._skill_generations.append(self.resource_root)

    def _switch(self, generation: Path) -> None:
        assert self._area is not None and self._mirror is not None
        candidate = None
        previous = self._area / "previous"
        try:
            candidate = private_directory.make_temporary(self._area, "mirror-")
            shutil.copytree(generation, candidate, dirs_exist_ok=True, symlinks=True, copy_function=_link_or_copy)
            if self._mirror.exists():
                if previous.exists():
                    shutil.rmtree(previous)
                os.replace(self._mirror, previous)
            try:
                os.replace(candidate, self._mirror)
            except BaseException:
                if previous.exists():
                    os.replace(previous, self._mirror)
                raise
        except BaseException:
            shutil.rmtree(generation)
            raise
        finally:
            if candidate is not None and candidate.exists():
                shutil.rmtree(candidate)

    def _restore(self) -> None:
        assert self._area is not None and self._mirror is not None
        previous = self._area / "previous"
        if previous.exists():
            rejected = self._area / "rejected"
            if self._mirror.exists():
                os.replace(self._mirror, rejected)
            os.replace(previous, self._mirror)
            if rejected.exists():
                shutil.rmtree(rejected)

    def _set_watch_paths(self, installed: list[_InstalledPlugin | _WatchPlugin], source: Path | None) -> None:
        self._roots = {
            item.install_path if isinstance(item, _WatchPlugin) else Path(item.install_path).resolve() for item in installed
        }
        if source is not None:
            self._roots.add(source)
        plugins = self._plugins_directory()
        self._files = {plugins / name for name in ("installed_plugins.json", _MARKETPLACES_FILE)}
        self._files |= _directory_catalogues(plugins / _MARKETPLACES_FILE)
        _marketplace_digests.remember(plugins / _MARKETPLACES_FILE)
        sources = self.options.get("setting_sources")
        if sources is None or "user" in sources:
            self._files.add(plugins.parent / "settings.json")
        cwd = Path(self.options["cwd"]).resolve()
        for directory in (cwd, *cwd.parents):
            for scope, name in (("project", "settings.json"), ("local", "settings.local.json")):
                if sources is None or scope in sources:
                    self._files.add(directory / ".claude" / name)
        settings = self.options.get("settings")
        if settings is not None and not str(settings).lstrip().startswith("{"):
            self._files.add((cwd / str(settings)).resolve())

    def _watch_targets(self) -> set[_WatchKey]:
        watches: dict[Path, bool] = {}
        for root in self._roots:
            if root.is_dir():
                watches[root] = True
        for target in self._roots | self._files:
            if (parent := next((candidate for candidate in target.parents if candidate.is_dir()), None)) is not None:
                watches.setdefault(parent, False)
        return set(watches.items())

    async def reload(self, client: Any) -> dict[str, Any]:
        generation = self._generation
        installed = await run_file_operation(self._inventory)
        source = self._select_source(installed)
        staged: Path | None = None
        requested = False
        switched = False
        fingerprint: str | None = None

        def mark_switched(_result: None) -> None:
            nonlocal switched
            switched = True

        try:
            if self._mirror is not None:
                assert source is not None
                fingerprint = await run_file_operation(_tree_fingerprint, source)
            if fingerprint is not None and fingerprint != self._staged_fingerprint:
                staged = await run_file_operation(self._stage, source)
                await run_file_operation(self._switch, staged, on_success=mark_switched)
            expected = await run_file_operation(self._expected_plugins)
            requested = True
            response = await client._query._send_control_request({"subtype": "reload_plugins"})
            self._validate_response(response, expected)
        except BaseException:
            if switched:
                await run_file_operation(self._restore)
            # 要求を送った後は、応答がなくても、CLIのフックの起動先がこの世代へ替わっていることがある。
            # pyfltr: allow-comment(判断の理由)
            if staged is not None and not requested:
                await run_file_operation(functools.partial(shutil.rmtree, staged, ignore_errors=True))
            raise
        if staged is not None:
            assert source is not None
            self.resource_root = staged
            self._shared_root = await run_file_operation(self._share, source)
            self._staged_fingerprint = fingerprint
            assert self._area is not None
            await run_file_operation(shutil.rmtree, self._area / "previous")
        self._set_watch_paths(installed, source)
        if self._watch_keys is not None:
            try:
                await run_file_operation(self._reschedule)
            except OSError as error:
                await run_file_operation(self._disable_watch, error)
        self._applied_generation = generation
        self.updated = True
        if self.dirty and self._watch_keys is not None:
            self._changed.set()
        else:
            self._changed.clear()
        return response

    def _expected_plugins(self) -> dict[Path, tuple[str, str | None]]:
        expected: dict[Path, tuple[str, str | None]] = {}
        for item in self.options.get("plugins", []):
            root = Path(item["path"]).resolve()
            try:
                manifest = plugin_manifest.read(root)
            except FileNotFoundError as error:
                raise PluginReloadError(f"明示プラグインのマニフェストがない: {root}。SDK options.pluginsを確認する") from error
            except plugin_manifest.PluginManifestError as error:
                raise PluginReloadError(f"プラグインのマニフェストが不正: {root}。nameとversionを確認する") from error
            name, version = manifest.get("name"), manifest.get("version")
            if not isinstance(name, str) or not name or version is not None and not isinstance(version, str):
                raise PluginReloadError(f"プラグインのマニフェストが不正: {root}。nameとversionを確認する")
            expected[root] = name, version
        return expected

    def _validate_response(self, response: Any, expected: dict[Path, tuple[str, str | None]]) -> None:
        try:
            result = _ReloadResponse.model_validate(response)
        except ValidationError as error:
            raise PluginReloadError("reload_pluginsの応答形式が不正。対応するCLIとSDKのバージョンを確認する") from error
        if result.error_count:
            raise PluginReloadError(
                f"reload_pluginsが{result.error_count}件のエラーを返した。プラグインとCLIの診断ログを確認する"
            )
        loaded: set[Path] = set()
        for entry in result.plugins:
            path = _watch_path(entry.get("path")) if isinstance(entry, dict) else None
            if path is None or path not in expected:
                _LOG.debug("reload_pluginsの明示入力以外の結果を検証しない")
                continue
            try:
                item = _LoadedPlugin.model_validate(entry)
            except ValidationError as error:
                raise PluginReloadError("reload_pluginsの利用対象が不正。CLIの診断ログを確認する") from error
            if expected[path] != (item.name, item.version):
                raise PluginReloadError(
                    f"reload_pluginsのプラグイン名・バージョン・pathが入力と一致しない: {item.name}。"
                    f"期待した入力: {_describe_expected(expected)}。"
                    f"応答の全項目: {_describe_loaded(result.plugins)}。"
                    "導入状態を確認する"
                )
            loaded.add(path)
        if missing := expected.keys() - loaded:
            raise PluginReloadError(
                f"reload_pluginsの応答に必要なプラグインがない: {sorted(map(str, missing))}。"
                f"期待した入力: {_describe_expected(expected)}。"
                f"応答の全項目: {_describe_loaded(result.plugins)}。"
                "導入状態を確認する"
            )

    def _reschedule(self) -> None:

        assert self._watch_keys is not None
        keys = self._watch_targets()
        _shared_watch.acquire(self, keys - self._watch_keys)
        _shared_watch.release(self, self._watch_keys - keys)
        self._watch_keys = keys

    def _disable_watch(self, error: Exception) -> None:
        if self._watch_keys is not None:
            keys, self._watch_keys = self._watch_keys, None
            _shared_watch.release(self, keys)
        _LOG.warning(
            "プラグイン変更監視を無効にし、確定済み入力で委譲を継続する: %s。"
            "同じcwd・設定のclaude plugin list --jsonとこの診断を確認し、"
            "原因の解消後に新しい委譲を開始すると監視を再開する",
            error,
        )

    def _discard_input(self, area: Path) -> None:
        # ClaudeのSkillが会話に残した基点は再開後も使う。参照資料と役割判定用のマニフェストは掃引に任せる。
        # pyfltr: allow-comment(判断の理由)
        retained = self._fallback_roots.copy()
        if self._skill_generations:
            assert self._mirror is not None
            retained.add(self._mirror)
            latest = self._skill_generations[-1]
            if latest != self.resource_root:
                for name in ("skills", ".claude-plugin"):
                    shutil.rmtree(self._mirror / name)
                    shutil.copytree(latest / name, self._mirror / name, symlinks=True, copy_function=_link_or_copy)
            # SDKの基点は固定なので、同名の資料は最後に使った世代を優先し、移動前の資料も残す。
            # pyfltr: allow-comment(判断の理由)
            for older in reversed(self._skill_generations[:-1]):
                for source in (older / "skills").rglob("*"):
                    target = self._mirror / source.relative_to(older)
                    if source.is_file() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        _link_or_copy(str(source), str(target))
        if not retained:
            shutil.rmtree(area)
            return
        for directory in (area, *retained):
            for item in directory.iterdir():
                if item in retained or item.name in {managed_temp.OWNER_FILE, "skills", ".claude-plugin"}:
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()

    async def close(self, *, retain_input: bool = False) -> None:
        self._closed = True
        try:
            keys, self._watch_keys = self._watch_keys or set(), None
            await run_file_operation(_shared_watch.release, self, keys)
        finally:
            if self._area is not None and not retain_input:
                try:
                    await run_file_operation(self._discard_input, self._area)
                except OSError:
                    _LOG.warning("会話のプラグインの写しを消せません。期限後の回収に任せます: %s", self._area, exc_info=True)
                self._area = None
