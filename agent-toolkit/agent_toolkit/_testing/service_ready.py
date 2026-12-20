"""管理サービスの世代の発見ファイル（`<世代>.json`）を、試験から読む入口。  pyfltr: allow-comment

書き手は別のスレッドかプロセスで、置換の途中に排他なしで開くとWindowsでは`PermissionError`になる。
本体と同じ排他の内側で読み、それでも開けない時は読み直す。
"""

import asyncio
import pathlib
import time
from collections.abc import Callable
from typing import Any

from agent_toolkit._agents_server import service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry


def read(directory: pathlib.Path, generation: str) -> service_types.GenerationTarget | None:
    """発見ファイルを読む。置換の途中で開けなければ読み直し、無ければNoneを返す。  pyfltr: allow-comment"""
    while True:
        try:
            return GenerationRegistry(directory).read_ready(generation)
        except PermissionError:
            time.sleep(0.01)


async def wait(directory: pathlib.Path, generation: str, ended: Callable[[], object]) -> Any:
    """発見ファイルを読めるまで待つ。書き手が先に終わったら（`ended`が真なら）失敗させる。  pyfltr: allow-comment"""
    while (target := read(directory, generation)) is None:
        assert not ended(), f"{generation}.json を出す前に書き手が終わった"
        await asyncio.sleep(0.01)
    return target


def task_ended(serving: asyncio.Task[Any]) -> Callable[[], bool]:
    """サービスのtaskの終了を見る。例外で終わっていれば、その例外を送出する。  pyfltr: allow-comment"""

    def ended() -> bool:
        if serving.done():
            serving.result()
        return serving.done()

    return ended
