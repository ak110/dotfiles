"""計画ファイル画面のHTTPの応答を組み立てる処理（一覧、検索、本文とレビュー指摘管理表の描画、付属計画間のリンク、監視の開始と停止）。

URLと処理の対応付けは`_atk/serve/app.py`が行い、本モジュールは応答の組み立てだけを持つ。
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import hashlib
import html as html_lib
import pathlib
import re
import socket
import threading
import typing

import markdown_it
import markdown_it.renderer
import markdown_it.token
import markdown_it.utils
import watchdog.events
import watchdog.observers
import watchdog.observers.api

from agent_toolkit._atk import review_table_format as _review_table_format
from agent_toolkit._atk.serve.plans.local_scan import PlansEventHandler, scan_files, search_files
from agent_toolkit._atk.serve.plans.remote import (
    RemoteSearchCoordinator,
    RemoteSearchSuperseded,
    RemoteWatcher,
    default_ssh_runner,
    fetch_remote_file,
    is_safe_remote_relpath,
    search_remote_files,
)
from agent_toolkit._atk.serve.plans.rendering import MarkdownCache, MarkdownCacheKey, make_md_renderer, markdown_to_html
from agent_toolkit._atk.serve.plans.roots import (
    DEFAULT_REMOTE_SEARCH_LIMIT,
    BroadcastState,
    FileEntry,
    SshRunner,
    deliver_root_status,
    logger,
)
from agent_toolkit._atk.serve.remote import read_failure_payload
from agent_toolkit._common import watch_observer as _watch_observer
from agent_toolkit._common.async_operations import run_sync_operation
from agent_toolkit._common.frontmatter import normalize_newlines, parse_frontmatter
from agent_toolkit._plan import bundle_kinds as _bundle_kinds
from agent_toolkit._plan.creation_times import cleanup_creation_time_temporaries
from agent_toolkit._plan.structure import parse_plan_metadata
from agent_toolkit._plan.structure.parsing import is_awi_plan, is_wi_list_plan
from agent_toolkit._plan.viewer_files import (
    LEGACY_SOURCE_ID,
    NEW_SOURCE_ID,
    WI_LISTS_SAVED_SOURCE_ID,
    RootSpec,
    default_root_specs,
    explicit_root_spec,
    host_info,
    normalize_root_specs,
    resolve_under_root,
    root_info,
    root_status,
    root_warning,
)


@dataclasses.dataclass(frozen=True)
class PlansContext:
    root: pathlib.Path
    roots: tuple[RootSpec, ...]
    hostname: str
    remote_hosts: list[str]
    allowed_remote_hosts: set[str]
    runner: SshRunner
    search_coordinator: RemoteSearchCoordinator
    renderer: markdown_it.MarkdownIt
    markdown_cache: MarkdownCache
    state: BroadcastState


def create_context(
    *,
    root: pathlib.Path | None = None,
    roots: typing.Iterable[RootSpec] | None = None,
    hostname: str | None = None,
    remote_hosts: typing.Iterable[str] | None = None,
    ssh_runner: SshRunner | None = None,
    remote_search_limit: int = DEFAULT_REMOTE_SEARCH_LIMIT,
) -> PlansContext:
    """計画ファイル画面の依存と初期接続状態を生成する。

    `root`を指定するとそのrootだけを対象にし、`roots`を指定すると指定されたroot群を対象にする。
    いずれも渡さない場合はprivate-notesと`~/.claude/plans`の2rootを解決する。
    `hostname`はローカル分のファイルエントリに`host`ラベルとして付与し、リモートホストと重複しないことの確認にも使う。
    """

    cleanup_creation_time_temporaries()
    renderer = make_md_renderer()
    markdown_cache = MarkdownCache()
    state = BroadcastState()
    if roots is not None:
        root_specs = normalize_root_specs(roots)
    elif root is not None:
        root_specs = normalize_root_specs((explicit_root_spec(root),))
    else:
        root_specs = default_root_specs()
    if not root_specs:
        raise ValueError("処理対象WI一覧の参照先がありません")
    resolved_root = root_specs[0].path
    resolved_hostname = hostname if hostname is not None else socket.gethostname()
    remote_host_list = list(remote_hosts) if remote_hosts else []
    if resolved_hostname in remote_host_list:
        raise ValueError("ローカルホスト名がリモートホストの指定と重複しています")
    runner: SshRunner = ssh_runner if ssh_runner is not None else default_ssh_runner

    state.host_status[resolved_hostname] = "connected"
    for host in remote_host_list:
        state.host_status[host] = "connecting"

    state.host_info[resolved_hostname] = host_info(resolved_root)
    state.root_info[resolved_hostname] = {spec.source_id: root_info(spec) for spec in root_specs}
    state.root_status[resolved_hostname] = {
        spec.source_id: root_status(spec.warning or root_warning(spec.path)) for spec in root_specs
    }

    return PlansContext(
        root=resolved_root,
        roots=root_specs,
        hostname=resolved_hostname,
        remote_hosts=remote_host_list,
        allowed_remote_hosts=set(remote_host_list),
        runner=runner,
        search_coordinator=RemoteSearchCoordinator(remote_search_limit),
        renderer=renderer,
        markdown_cache=markdown_cache,
        state=state,
    )


def _scan_local_root(spec: RootSpec, host: str, stop: threading.Event | None = None) -> tuple[list[FileEntry], str | None]:
    if spec.warning is not None:
        return [], spec.warning
    return scan_files(spec.path, host, spec.source_id, migrate_legacy_ctime=spec.migrate_legacy_ctime, stop=stop)


async def create_context_async(**kwargs: typing.Any) -> PlansContext:
    return await run_sync_operation(create_context, **kwargs)


def _oldest_host_per_file(entries: list[FileEntry]) -> list[FileEntry]:
    """共有の保存先だけ集約する。 pyfltr: allow-comment

    更新の起点とする作成ホストを残し、新旧の保存先が異なる同名ファイルは区別する。
    ローカルの作業先と設定した独自の参照先はホスト間で同期される前提がない。
    """
    kept: list[FileEntry] = []
    oldest: dict[tuple[str, str], FileEntry] = {}
    for entry in entries:
        if entry.source_id not in (NEW_SOURCE_ID, WI_LISTS_SAVED_SOURCE_ID):
            kept.append(entry)
            continue
        key = (entry.source_id, entry.path)
        current = oldest.get(key)
        if current is None or (entry.ctime_epoch, entry.host) < (current.ctime_epoch, current.host):
            oldest[key] = entry
    return kept + list(oldest.values())


async def all_entries(context: PlansContext) -> list[FileEntry]:
    """ローカルとリモートの一覧を、同期で重複した分を1件へ絞ってから作成日時の降順で返す。"""

    local_results = await asyncio.gather(
        *(asyncio.to_thread(_scan_local_root, spec, context.hostname, context.state.stop_requested) for spec in context.roots)
    )
    local_entries = [entry for entries, _ in local_results for entry in entries]
    local_status = {
        spec.source_id: root_status(warning) for spec, (_, warning) in zip(context.roots, local_results, strict=True)
    }
    async with context.state.lock:
        previous_status = context.state.root_status.get(context.hostname)
        context.state.root_status[context.hostname] = local_status
    if previous_status != local_status:
        await deliver_root_status(context.state, context.hostname, local_status)
    async with context.state.lock:
        remote_entries: list[FileEntry] = []
        for cached in context.state.remote_files.values():
            remote_entries.extend(cached)
    merged = _oldest_host_per_file(local_entries + remote_entries)
    merged.sort(key=lambda entry: (-entry.ctime_epoch, entry.host, entry.source_id, entry.path))
    return merged


def listed_plan_path(rel: str) -> str:
    path = pathlib.PurePosixPath(rel)
    main_name = _bundle_kinds.main_name_of(path.name)
    return rel if main_name is None else str(path.with_name(main_name))


async def search_entries(
    context: PlansContext, query: str, *, failures: dict[str, int] | None = None, targets: tuple[str, ...] = ()
) -> list[FileEntry] | None:
    entries = await all_entries(context)
    if not query:
        return entries
    local_roots = () if targets else context.roots
    local_results = await asyncio.gather(
        *(
            asyncio.to_thread(search_files, spec.path, query, spec.source_id, stop=context.state.stop_requested)
            for spec in local_roots
        )
    )
    local_matches = {
        candidate
        for spec, paths in zip(local_roots, local_results, strict=True)
        for path in paths
        for candidate in ((spec.source_id, path), (spec.source_id, listed_plan_path(path)))
    }

    hosts = targets or tuple(context.remote_hosts)
    results = await asyncio.gather(
        *(_search_remote(context, host, query) for host in hosts),
        return_exceptions=True,
    )
    remote_matches: dict[str, set[tuple[str, str]]] = {}
    for host, result in zip(hosts, results, strict=True):
        if isinstance(result, RemoteSearchSuperseded):
            return None
        if isinstance(result, PlanFileError) and failures is not None:
            failures[host] = result.status
            continue
        if isinstance(result, BaseException):
            raise result
        matched_host, matched_paths = result
        remote_matches[matched_host] = {
            candidate
            for source_id, path in matched_paths
            for candidate in ((source_id, path), (source_id, listed_plan_path(path)))
        }
    return [
        entry
        for entry in entries
        if (entry.source_id, entry.path)
        in (local_matches if entry.host == context.hostname else remote_matches.get(entry.host, set()))
    ]


async def _search_remote(context: PlansContext, host: str, query: str) -> tuple[str, set[tuple[str, str]]]:
    try:
        raw_paths = await search_remote_files(
            host,
            query,
            context.runner,
            context.state.remote_watchers.get(host),
            coordinator=context.search_coordinator,
        )
    except RemoteSearchSuperseded:
        # 打ち切りは失敗として扱わず、別の検索語の結果で埋めないため呼び出し元へ伝える。
        raise
    except Exception as error:  # noqa: BLE001  # 警告に残して読取エラーへ変換し再送出する
        logger.warning("リモート本文検索失敗 host=%s: %s", host, error)
        raise _remote_read_error(error) from error
    source_ids = set(context.state.root_info.get(host, {}))
    fallback_source = next(iter(source_ids)) if len(source_ids) == 1 else ""
    paths: set[tuple[str, str]] = set()
    value: str | tuple[str, str]
    for value in raw_paths:
        if isinstance(value, tuple) and len(value) == 2:
            paths.add((str(value[0]), str(value[1])))
        else:
            paths.add((fallback_source, str(value)))
    return host, paths


async def resolve_source_id(context: PlansContext, host: str, source_id: str, rel: str) -> str | None:
    if host == context.hostname:
        known = {spec.source_id for spec in context.roots}
        if source_id:
            return source_id if source_id in known else None
        candidates = [
            spec.source_id
            for spec in context.roots
            if await run_sync_operation(resolve_under_root, spec.path, rel, spec.source_id) is not None
        ]
    else:
        known = set(context.state.root_info.get(host, {}))
        if source_id:
            return source_id if not known or source_id in known else None
        candidates = [entry.source_id for entry in context.state.remote_files.get(host, []) if entry.path == rel]
        if not candidates:
            candidates = list(known)
    unique = list(dict.fromkeys(candidates))
    if len(unique) == 1:
        return unique[0]
    if len(unique) > 1:
        return None

    return ""


_REVIEW_PATH_HINT_CHARS = 12


def _review_location(value: str) -> tuple[str, str] | None:
    _, separator, name = value.replace("\\", "/").rpartition("/")
    if not separator or not name:
        return None
    match = re.fullmatch(r"(.+?)(:\d+(?::\d+)?(?:[-–]\d+)?)", name)
    return (value.removesuffix(match[2]), match[2]) if match else (value, "")


def _compact_review_path(path: str, shared: int) -> str:
    name = path.rsplit("/", 1)[-1]
    if shared < len(name) <= _REVIEW_PATH_HINT_CHARS:
        return "…/" + name
    split = len(path) - shared
    if not split:
        return path
    if path[split - 1].isalnum():
        token_tail = re.split(r"[\W_]", path[split:], maxsplit=1)[0]
        split += min(len(token_tail), _REVIEW_PATH_HINT_CHARS // 2)
    fragment = path[:split].rstrip("/").rsplit("/", 1)[-1][-_REVIEW_PATH_HINT_CHARS:]
    if split <= len(path) - len(name):
        return f"…/{fragment}/…/{name[-_REVIEW_PATH_HINT_CHARS:]}"
    extension = pathlib.PurePosixPath(name).suffix
    if split == len(path):
        return "…/" + fragment
    marker = "" if path[split:] == extension else "…"
    return f"…/{fragment}{marker}{extension}"


def _review_location_labels(values: typing.Iterable[str]) -> dict[str, tuple[str, str]]:
    locations = {value: parts for value in values if (parts := _review_location(value)) is not None}
    paths = {path: path.replace("\\", "/")[::-1] for path, _ in locations.values()}
    reversed_paths = sorted(set(paths.values()))
    shared_lengths = dict.fromkeys(reversed_paths, 0)
    # 逆順に並べると、最も長く語尾が一致する候補は前後だけで足りる。  pyfltr: allow-comment
    for left, right in zip(reversed_paths, reversed_paths[1:], strict=False):
        shared = next((i for i, (a, b) in enumerate(zip(left, right, strict=False)) if a != b), min(len(left), len(right)))
        shared_lengths[left] = max(shared_lengths[left], shared)
        shared_lengths[right] = max(shared_lengths[right], shared)

    hints = {path: _compact_review_path(reverse[::-1], shared_lengths[reverse]) for path, reverse in paths.items()}
    counts = collections.Counter(hints.values())
    # 元パスと衝突する候補も除く。省略を解除した行との間に新しい重複を作らないため。  pyfltr: allow-comment
    labels = {path: hint if counts[hint] == 1 and (hint == path or hint not in paths) else path for path, hint in hints.items()}
    return {value: (labels[path], line) for value, (path, line) in locations.items()}


def _review_cell(value: str, location: tuple[str, str] | None) -> str:
    escaped = html_lib.escape(value)
    if location is None:
        return f"<td>{escaped}</td>"
    hint, line = map(html_lib.escape, location)
    return (
        '<td><details class="review-path"><summary>'
        f'<span class="review-path-name">{hint}</span>{line}</summary>'
        f"<div>{escaped}</div></details></td>"
    )


def review_table_html(text: str) -> str:
    try:
        rows = _review_table_format.display_rows(text)
    except ValueError:
        return f"<pre>{html_lib.escape(text)}</pre>\n"

    order = ("issue", "response", "location", "level", "round", "track", "no-response-reason")
    indices = [_review_table_format.COLUMNS.index(name) for name in order]
    columns = "".join(f'<col class="review-{name}">' for name in order)
    head = "".join(f'<th scope="col">{html_lib.escape(_review_table_format.COLUMN_LABELS[i])}</th>' for i in indices)
    location_index = _review_table_format.COLUMNS.index("location")
    labels = _review_location_labels(row[location_index] for row in rows)
    body = "".join(
        "<tr>"
        + "".join(_review_cell(row[index], labels.get(row[index]) if index == location_index else None) for index in indices)
        + "</tr>"
        for row in rows
    )
    return (
        f'<table class="review-table">\n<colgroup>{columns}</colgroup>\n'
        f"<thead><tr>{head}</tr></thead>\n<tbody>{body}</tbody>\n</table>\n"
    )


def is_review_table_path(rel: str) -> bool:
    return _bundle_kinds.is_review_table_name(pathlib.PurePosixPath(rel).name)


def _plan_paths(rel: str, source_id: str = "") -> tuple[tuple[str, str], ...]:
    attachments = tuple(kind for kind in _bundle_kinds.LINKED_ATTACHMENTS if kind.current or source_id != LEGACY_SOURCE_ID)
    kind = next((kind for kind in attachments if kind.matches(rel)), None)
    if kind is None:
        if not _bundle_kinds.MAIN.matches(rel):
            return ()
        kind = _bundle_kinds.MAIN
    stem = rel.removesuffix(kind.suffix)
    return tuple((member.name_for(stem), member.display_name) for member in (_bundle_kinds.MAIN, *attachments))


async def plan_links_html(context: PlansContext, host: str, source_id: str, rel: str) -> str:
    plan_paths = _plan_paths(rel, source_id)
    if not plan_paths:
        return ""
    existence = await asyncio.gather(
        *(
            asyncio.sleep(0, result=True) if plan_rel == rel else _plan_exists(context, host, source_id, plan_rel)
            for plan_rel, _label in plan_paths
        )
    )
    existing = [plan for plan, exists in zip(plan_paths, existence, strict=True) if exists]
    if len(existing) < 2:
        return ""
    parts: list[str] = []
    for plan_rel, label in existing:
        if plan_rel == rel:
            parts.append(html_lib.escape(label))
            continue
        escaped = html_lib.escape(plan_rel, quote=True)
        parts.append(f'<a href="#" data-plan-path="{escaped}">{html_lib.escape(label)}</a>')
    return f'<nav class="detail-link">{" | ".join(parts)}</nav>\n'


async def _plan_exists(context: PlansContext, host: str, source_id: str, plan_rel: str) -> bool:
    if host == context.hostname:
        spec = next((item for item in context.roots if item.source_id == source_id), None)
        return (
            spec is not None and await run_sync_operation(resolve_under_root, spec.path, plan_rel, spec.source_id) is not None
        )
    if not is_safe_remote_relpath(plan_rel):
        return False
    watcher = context.state.remote_watchers.get(host)
    try:
        await fetch_remote_file(host, plan_rel, context.runner, watcher, source_id=source_id)
    except Exception as error:  # noqa: BLE001  # 取得不可を偽の戻り値で示し、原因をdebugに残す
        logger.debug("付属計画の取得不可 host=%s path=%s: %s", host, plan_rel, error)
        return False
    return True


class PlanFileError(Exception):
    """計画ファイルの取得に失敗したことを、HTTPステータスとともに示す。"""

    def __init__(self, status: int, message: str, *, kind: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


def _remote_read_error(error: Exception) -> PlanFileError:
    failure = read_failure_payload(error)
    status = int(failure["read_failure"])
    message = {404: "not found", 503: "remote read unavailable"}.get(status, "remote read failed")
    return PlanFileError(status, message, kind=str(failure["read_failure_kind"]))


async def resolve_text(
    context: PlansContext,
    host: str,
    source_id: str,
    rel: str,
) -> str:
    if host == context.hostname:
        spec = next((item for item in context.roots if item.source_id == source_id), None)
        target = await run_sync_operation(resolve_under_root, spec.path, rel, spec.source_id) if spec is not None else None
        if target is None:
            raise PlanFileError(404, "not found")
        return await asyncio.to_thread(_read_text, target)
    if not is_safe_remote_relpath(rel):
        raise PlanFileError(400, "invalid path")
    watcher = context.state.remote_watchers.get(host)
    try:
        return await fetch_remote_file(host, rel, context.runner, watcher, source_id=source_id)
    except FileNotFoundError as error:
        logger.warning("リモートファイル取得失敗 host=%s path=%s: %s", host, rel, error)
        raise PlanFileError(404, "not found") from error
    except PermissionError as error:
        raise PlanFileError(403, "permission denied") from error
    except Exception as error:  # noqa: BLE001  # 警告に残して読取エラーへ変換し再送出する
        logger.warning("リモートファイル取得失敗 host=%s path=%s: %s", host, rel, error)
        raise _remote_read_error(error) from error


def _read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _awi_plan_html(text: str, body_html: str) -> str:
    metadata, _errors = parse_plan_metadata(text)
    if metadata is None:
        return body_html
    related = (
        "、".join(
            f'<span data-wi-reference="{html_lib.escape(name)}">{html_lib.escape(name)}</span>'
            for name, _summary in metadata.related_wi
        )
        or "なし"
    )
    fields = "".join(
        f"<dt>{html_lib.escape(name)}</dt><dd>{html_lib.escape(value)}</dd>"
        for name, value in metadata.values.items()
        if name != "関連WI"
    )
    fields += f"<dt>関連WI</dt><dd>{related}</dd>"
    return f"<dl>{fields}</dl>{body_html}"


async def render_file_html(context: PlansContext, host: str, source_id: str, rel: str) -> str:
    text = await resolve_text(context, host, source_id, rel)

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache_key: MarkdownCacheKey = (host, source_id, rel, digest)
    rendered = context.markdown_cache.get(cache_key)
    if rendered is None:
        if is_review_table_path(rel):
            rendered = review_table_html(text)
        elif is_wi_list_plan(text):
            rendered = _awi_plan_html(text, "")
        elif is_awi_plan(text):
            parsed = parse_frontmatter(normalize_newlines(text.lstrip("\ufeff")))
            assert parsed is not None
            rendered = _awi_plan_html(text, markdown_to_html(parsed[1], context.renderer))
        else:
            rendered = markdown_to_html(text, context.renderer)
        context.markdown_cache.put(cache_key, rendered)

    return await plan_links_html(context, host, source_id, rel) + rendered


def start_local_watchers(context: PlansContext) -> None:
    """ローカルrootのファイルシステム監視を開始する。

    計画ファイル画面の更新通知は、ローカルrootを本関数が、リモートホストを`start_remote_watchers`が担う。
    実在するrootだけをwatchdogへ登録する。private-notesを解決できなかった場合のrootのように、
    実体を持たないrootを`schedule`へ渡すと監視の起動自体が失敗するためである。
    観測したイベントは`PlansEventHandler`が`BroadcastState`のSSE購読者へ通知する。
    """
    context.state.loop = asyncio.get_running_loop()
    context.state.local_observer = _start_local_observer(context)


def _start_local_observer(context: PlansContext) -> watchdog.observers.api.BaseObserver | None:
    specs = [spec for spec in context.roots if spec.path.is_dir()]
    if not specs:
        return None

    def schedule(observer: watchdog.observers.api.BaseObserver) -> None:
        for spec in specs:
            observer.schedule(PlansEventHandler(spec.path, context.state, spec.source_id), str(spec.path), recursive=True)

    return _watch_observer.start_observer(
        schedule,
        on_fallback=lambda error: logger.warning("%s", _watch_observer.fallback_message(error, restart="`atk serve`")),
    )


async def start_local_watchers_async(context: PlansContext) -> None:
    context.state.loop = asyncio.get_running_loop()
    await run_sync_operation(
        _start_local_observer, context, on_success=lambda observer: setattr(context.state, "local_observer", observer)
    )


async def stop_local_watchers_async(context: PlansContext) -> None:
    observer = context.state.local_observer
    if observer is None:
        return
    await run_sync_operation(
        _stop_local_observer, observer, on_success=lambda _result: setattr(context.state, "local_observer", None)
    )


def _stop_local_observer(observer: watchdog.observers.api.BaseObserver) -> None:
    errors: list[BaseException] = []
    try:
        observer.stop()
    except BaseException as error:  # noqa: BLE001  # 停止の失敗を集めてまとめて再送出する
        errors.append(error)
    if observer.ident is not None:
        try:
            observer.join()
        except BaseException as error:  # noqa: BLE001  # 停止の失敗を集めてまとめて再送出する
            errors.append(error)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup("ローカル計画監視の停止に失敗した", errors)


def stop_local_watchers(context: PlansContext) -> None:
    observer = context.state.local_observer
    if observer is None:
        return
    _stop_local_observer(observer)
    context.state.local_observer = None


def start_remote_watchers(context: PlansContext) -> None:
    context.state.loop = asyncio.get_running_loop()
    for host in context.remote_hosts:
        watcher = RemoteWatcher(host, context.state)

        context.state.remote_watchers[host] = watcher
        context.state.remote_tasks.append(asyncio.create_task(watcher.run()))


async def stop_remote_watchers(context: PlansContext) -> None:
    for task in context.state.remote_tasks:
        task.cancel()
    results = await asyncio.gather(*context.state.remote_tasks, return_exceptions=True)
    context.state.remote_tasks.clear()
    errors = [
        result for result in results if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError)
    ]
    if errors:
        raise BaseExceptionGroup("リモート計画監視の停止に失敗した", errors)
