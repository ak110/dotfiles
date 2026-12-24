"""監視は本モジュールの`start_observer`か`new_observer`で作る（`watchdog.observers.Observer`の直接の使用はRuffが拒む）。
開始失敗の扱いが箇所ごとに分かれると、同じ資源不足で一部の処理だけが止まり、読み取りの通知を除かない監視が1つでもある
と、ファイルを読むだけの処理がそのプロセスを起こし続けるためである。 pyfltr: allow-comment(判断の理由)
"""

import collections.abc
import functools

import watchdog.events
import watchdog.observers
import watchdog.observers.polling
from watchdog.observers.api import BaseObserver

CHANGE_EVENTS: list[type[watchdog.events.FileSystemEvent]] = [
    watchdog.events.FileCreatedEvent,
    watchdog.events.FileDeletedEvent,
    watchdog.events.FileModifiedEvent,
    watchdog.events.FileMovedEvent,
    watchdog.events.DirCreatedEvent,
    watchdog.events.DirDeletedEvent,
    watchdog.events.DirMovedEvent,
    watchdog.events.EventsLostEvent,
]
"""限定しないとファイルを開いた・閉じた通知も届き、監視先を読む処理が自分や他の監視を起こし続ける。
2026年12月19日の実測では、`atk serve`が自分のWIの読み取りだけで毎秒約9,400件を受け取り、毎秒約12,000回起こさ
れていた。 pyfltr: allow-comment(外部制約)
"""

POLLING_INTERVAL_SECONDS = 5.0
"""private-notes（約12,000ファイル）の再帰スナップショットは2026-11-07の実測で0.07〜0.10秒で、5秒間隔ならCPU負荷は約2%以
下に収まる。 pyfltr: allow-comment(判断の理由)
"""


def stop_observer(observer: BaseObserver) -> list[BaseException]:
    errors: list[BaseException] = []
    for operation in (observer.stop, observer.join):
        if operation == observer.join and observer.ident is None:
            continue
        try:
            operation()
        except BaseException as error:  # noqa: BLE001  # 停止の失敗を集めて呼び出し元がまとめて再送出する
            errors.append(error)
    return errors


def new_observer() -> BaseObserver:
    return _changes_only(watchdog.observers.Observer())


def start_observer(
    schedule: collections.abc.Callable[[BaseObserver], object],
    *,
    on_fallback: collections.abc.Callable[[OSError], None],
    observer: BaseObserver | None = None,
) -> BaseObserver:
    try:
        if observer is None:
            observer = new_observer()
        schedule(observer)
        observer.start()
    except OSError as error:
        if observer is not None:
            _discard(observer)
        polling = _changes_only(watchdog.observers.polling.PollingObserver(timeout=POLLING_INTERVAL_SECONDS))
        try:
            schedule(polling)
            polling.start()
        except BaseException:
            _discard(polling)
            raise
        on_fallback(error)
        return polling
    except BaseException:
        if observer is not None:
            _discard(observer)
        raise
    return observer


def fallback_message(error: OSError, *, restart: str) -> str:
    return (
        f"ファイル変更の監視を開始できないため、{POLLING_INTERVAL_SECONDS:g}秒間隔のポーリング監視へ切り替えた: {error}。"
        f"同じOSアカウントのinotifyの使用（`/proc/sys/fs/inotify/max_user_instances`の上限）を減らした後に"
        f"{restart}を再起動すると、通常の監視へ戻る"
    )


def _changes_only(observer: BaseObserver) -> BaseObserver:
    vars(observer)["schedule"] = functools.partial(observer.schedule, event_filter=CHANGE_EVENTS)
    return observer


def _discard(observer: BaseObserver) -> None:
    observer.stop()
    if observer.ident is not None:
        observer.join()
