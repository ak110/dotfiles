import asyncio
import json
import os
import pathlib
import threading
import typing

import pytest
import watchdog.events

from agent_toolkit._atk.serve import plans
from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve.plans import local_scan as plans_local_scan
from agent_toolkit._atk.serve.plans import remote as plans_remote
from agent_toolkit._atk.serve.plans import roots as plans_roots
from agent_toolkit._atk.serve.plans import views as plans_views
from agent_toolkit._plan import viewer_files as plan_viewer_files
from agent_toolkit._testing.serve_plans_support import (
    _context,
    _failed_ssh,
    _legacy_cache_path,
    _plan,
    _write_legacy_cache,
)


def test_first_observed_time_is_kept_across_updates(tmp_path: pathlib.Path, index_path: pathlib.Path) -> None:
    root = tmp_path / "plans"
    root.mkdir()
    path = _plan(root, "plan.md", mtime=1_000.0)

    first = plans_local_scan.list_files(root, "local-host")[0]
    os.utime(path, (9_000.0, 9_000.0))
    second = plans_local_scan.list_files(root, "local-host")[0]

    assert first.ctime_epoch == 1_000.0
    assert second.ctime_epoch == 1_000.0
    assert second.mtime_epoch == 9_000.0
    assert index_path.is_file()


def test_migrates_matching_legacy_entry(tmp_path: pathlib.Path, index_path: pathlib.Path) -> None:
    root = tmp_path / "plans"
    root.mkdir()
    _plan(root, "plan.md")
    legacy = _legacy_cache_path(index_path, "local-host", "plan.md")
    _write_legacy_cache(legacy, "local-host", "plan.md", 500.0)

    entry = plans_local_scan.list_files(root, "local-host")[0]

    assert entry.ctime_epoch == 500.0
    assert not legacy.exists()


def test_review_table_is_rendered_as_table() -> None:
    row = "\t".join(json.dumps(value, ensure_ascii=False) for value in ["1", "実装", "a.py:1", "指摘", "要", "対応", ""])

    html = plans_views.review_table_html(row + "\n")

    assert "<table" in html
    assert '<th scope="col">箇所</th>' in html
    assert '<col class="review-issue">' in html
    assert '<col class="review-response">' in html
    assert "<td>指摘</td>" in html
    assert '<div class="review-location-text">a.py:1</div>' in html
    assert '<div class="review-meta">ラウンド1 · 実装 · 要</div>' in html


@pytest.mark.asyncio
async def test_review_records_are_reachable_from_the_main_plan(tmp_path: pathlib.Path, index_path: pathlib.Path) -> None:
    del index_path
    root = tmp_path / "plans"
    root.mkdir()
    _plan(root, "p.md")
    _plan(root, "p.exec-review.tsv")
    context = _context(root)

    html = await plans_views.plan_links_html(context, "local-host", "", "p.md")

    assert 'data-plan-path="p.exec-review.tsv"' in html
    assert "実行レビュー指摘管理表" in html


def test_review_table_match_is_connected_to_the_main_plan() -> None:
    assert plans_views.listed_plan_path("p.exec-review.tsv") == "p.md"
    assert plans_views.listed_plan_path("p.detail.md") == "p.md"
    assert plans_views.listed_plan_path("p.md") == "p.md"


@pytest.mark.parametrize("name", ("p.detail.md", "p.plan-review.tsv"))
def test_working_root_excludes_removed_attachments(tmp_path: pathlib.Path, name: str) -> None:
    """`~/.claude/plans`では廃止した詳細計画と旧レビュー表を表示対象にしない。"""
    root = tmp_path / "plans"
    root.mkdir()
    path = _plan(root, name)

    assert not plan_viewer_files.is_target_path(path, root, plans.LEGACY_SOURCE_ID)
    assert plan_viewer_files.is_target_path(path, root, plans.NEW_SOURCE_ID)


@pytest.mark.asyncio
async def test_start_local_watchers_schedules_existing_roots(
    tmp_path: pathlib.Path,
    index_path: pathlib.Path,
) -> None:
    del index_path
    present = tmp_path / "present"
    present.mkdir()
    absent = tmp_path / "absent"
    context = plans.create_context(
        roots=[
            plans.RootSpec(source_id="present", path=present, portable_path=str(present)),
            plans.RootSpec(source_id="absent", path=absent, portable_path=str(absent)),
        ],
        hostname="local-host",
    )

    plans.start_local_watchers(context)
    try:
        observer = context.state.local_observer
        assert observer is not None
        assert {emitter.watch.path for emitter in observer.emitters} == {str(present.resolve())}
    finally:
        plans.stop_local_watchers(context)


@pytest.mark.asyncio
async def test_unchanged_plans_are_scanned_once_and_changes_are_listed(
    tmp_path: pathlib.Path, index_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del index_path
    watched, late = tmp_path / "watched", tmp_path / "late"
    watched.mkdir()
    (watched / "01-1200_計画.md").write_text("# 計画\n", encoding="utf-8")
    context = plans.create_context(
        roots=[plans.RootSpec(source_id=root.name, path=root, portable_path=str(root)) for root in (watched, late)],
        hostname="local-host",
    )
    scanned: list[pathlib.Path] = []
    scan_files = plans_views.scan_files

    def counting(root: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        scanned.append(root)
        return scan_files(root, *args, **kwargs)

    monkeypatch.setattr(plans_views, "scan_files", counting)

    async def listed() -> set[str]:
        return {entry.name for entry in await plans_views.all_entries(context)}

    async def until(expected: set[str]) -> None:
        async with asyncio.timeout(10):
            while await listed() != expected:
                await asyncio.sleep(0.02)

    plans.start_local_watchers(context)
    try:
        first = {"01-1200_計画.md"}
        assert await listed() == await listed() == first
        assert scanned.count(watched.resolve()) == 1

        (watched / "02-1200_追加.md").write_text("# 追加\n", encoding="utf-8")
        await until(first | {"02-1200_追加.md"})
        (watched / "02-1200_追加.md").unlink()
        await until(first)

        # 監視を始めた時になかった保存先は、できた後も毎回見る。  pyfltr: allow-comment
        late.mkdir()
        (late / "03-1200_後から.md").write_text("# 後から\n", encoding="utf-8")
        assert await listed() == first | {"03-1200_後から.md"}

        # 作り直した保存先は監視の対象から外れるため、使い回さない。  pyfltr: allow-comment
        watched.rename(tmp_path / "moved")
        watched.mkdir()
        assert await listed() == {"03-1200_後から.md"}
        (watched / "04-1200_作り直し.md").write_text("# 作り直し\n", encoding="utf-8")
        assert await listed() == {"03-1200_後から.md", "04-1200_作り直し.md"}
    finally:
        plans.stop_local_watchers(context)


@pytest.mark.asyncio
async def test_directory_that_failed_to_open_once_is_listed_next_time(
    tmp_path: pathlib.Path, index_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一時的に開けなかった月の計画が、次の変更まで一覧から消えたままにならない。  pyfltr: allow-comment"""
    del index_path
    month = tmp_path / "plans" / "2026" / "12"
    month.mkdir(parents=True)
    _plan(month, "01-1200_計画.md")
    root = tmp_path / "plans"
    context = plans.create_context(
        roots=[plans.RootSpec(source_id="plans", path=root, portable_path=str(root))], hostname="local-host"
    )
    opened: list[pathlib.Path] = []
    scandir = os.scandir

    def failing_once(path: pathlib.Path) -> typing.Any:
        opened.append(path)
        if path == month and opened.count(month) == 1:
            raise OSError(24, "Too many open files")
        return scandir(path)

    plans.start_local_watchers(context)
    try:
        monkeypatch.setattr(plan_viewer_files.os, "scandir", failing_once)
        listed = [[entry.name for entry in plans_views._scan_local_root(context, context.roots[0])[0]] for _ in range(3)]
    finally:
        plans.stop_local_watchers(context)
    assert listed == [[], ["01-1200_計画.md"], ["01-1200_計画.md"]]
    assert opened.count(month) == 2


@pytest.mark.asyncio
async def test_plan_found_missing_leaves_the_list_before_the_change_is_notified(
    tmp_path: pathlib.Path, index_path: pathlib.Path
) -> None:
    """本文を開いて削除済みと分かった計画が、監視の通知が届く前の一覧の取り直しで残らない。  pyfltr: allow-comment"""
    del index_path
    root = tmp_path / "plans"
    root.mkdir()
    path = _plan(root, "plan.md")
    context = plans.create_context(
        roots=[plans.RootSpec(source_id="plans", path=root, portable_path=str(root))], hostname="local-host"
    )
    # 監視のスレッドを動かさず、通知がまだ届いていない状態に固定する。  pyfltr: allow-comment
    context.local_scans.watch([context.roots[0].path])
    assert [entry.path for entry in await plans_views.all_entries(context)] == ["plan.md"]

    path.unlink()
    with pytest.raises(plans.PlanFileError) as missing:
        await plans_views.render_file_html(context, "local-host", "plans", "plan.md")

    assert missing.value.status == 404
    assert not await plans_views.all_entries(context)


def test_lost_events_discard_the_kept_scan(tmp_path: pathlib.Path) -> None:
    scans = plans_local_scan.LocalScans()
    scans.watch([tmp_path])
    results = iter([([], None), ([], None)])
    kept = scans.get(tmp_path, lambda _unreadable: next(results))
    assert scans.get(tmp_path, lambda _unreadable: next(results)) == kept
    handler = plans_local_scan.PlansEventHandler(tmp_path, plans_roots.BroadcastState(), scans=scans)
    handler.dispatch(watchdog.events.EventsLostEvent(str(tmp_path), is_directory=True))
    scans.get(tmp_path, lambda _unreadable: next(results))
    with pytest.raises(StopIteration):
        next(results)


@pytest.mark.asyncio
async def test_long_stderr_keeps_the_tail_in_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """標準エラー出力が上限を超える場合、失敗の直接原因が現れる末尾側を残して切り詰める。"""
    head = "先頭の行" * plans_roots.STDERR_EXCERPT_MAX_CHARS
    monkeypatch.setattr(_atk_serve_remote, "run_ssh", _failed_ssh(3, f"{head}\n末尾の理由\n".encode()))

    with pytest.raises(plans_remote.RemoteHelperError) as error:
        await plans_remote.fetch_remote_file("remote-host", "p.md", plans_remote.default_ssh_runner, None)

    message = str(error.value)
    assert "末尾の理由" in message
    assert head not in message
    assert len(message) < len(head)


def test_local_scans_stop_on_shutdown_request(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "plans"
    root.mkdir()
    (root / "30-1200_計画.md").write_text("# 計画\n\n検索語\n", encoding="utf-8")
    stop = threading.Event()
    assert plans_local_scan.search_files(root, "検索語", stop=stop) == {"30-1200_計画.md"}

    stop.set()

    with pytest.raises(_atk_serve_remote.ServeStopping):
        plans_local_scan.search_files(root, "検索語", stop=stop)
    with pytest.raises(_atk_serve_remote.ServeStopping):
        plans_local_scan.scan_files(root, "local-host", stop=stop)


@pytest.mark.asyncio
async def test_lost_plan_events_refresh_subscribers_until_shutdown(tmp_path: pathlib.Path) -> None:
    state = plans_roots.BroadcastState(loop=asyncio.get_running_loop(), debounce_sec=0)
    handler = plans_local_scan.PlansEventHandler(tmp_path, state)
    queue = await plans_roots.subscribe(state)
    lost = watchdog.events.EventsLostEvent(str(tmp_path), is_directory=True)
    handler.dispatch(lost)
    handler.dispatch(lost)
    assert json.loads(await asyncio.wait_for(queue.get(), 2)) == {"type": "refresh"}
    task = state.debounce_task
    assert task is not None
    await task
    state.stop_requested.set()
    handler.dispatch(lost)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert state.debounce_task is task and queue.empty()
