"""Codex App Serverのモデル一覧と系列指定の契約テスト。"""

import asyncio
import json
import pathlib
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_toolkit._atk.serve import remote_reads
from agent_toolkit._common import codex_models, next_action
from agent_toolkit._testing import late_descendant

_UNPATCHED_LIST_MODELS = codex_models.list_models
"""conftestが固定一覧へ差し替える前の`list_models`。取得失敗の出力を検証するテストが使う。"""


def _model(model: str, *efforts: str, hidden: bool = False) -> dict[str, Any]:
    return {
        "model": model,
        "hidden": hidden,
        "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in efforts],
    }


@pytest.mark.asyncio
async def test_family_resolution_uses_all_visible_pages_and_keeps_explicit_id() -> None:
    calls: list[dict[str, Any]] = []

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "model/list"
        calls.append(params)
        if "cursor" not in params:
            return {"data": [_model("gpt-5.6-sol", "medium"), _model("gpt-7-sol", "medium", hidden=True)], "nextCursor": "next"}
        return {"data": [_model("gpt-6-sol", "medium"), _model("gpt-5.6-terra", "high")], "nextCursor": None}

    catalog = await codex_models.fetch_catalog(request)
    result = codex_models.resolve_candidates(
        [("codex", "sol", "medium"), ("codex", "gpt-5.6-sol", "medium"), ("claude", "opus", "high")],
        catalog,
    )
    assert result == [
        ("codex", "gpt-6-sol", "medium"),
        ("codex", "gpt-5.6-sol", "medium"),
        ("claude", "opus", "high"),
    ]
    assert calls == [
        {"limit": 100, "includeHidden": False},
        {"limit": 100, "includeHidden": False, "cursor": "next"},
    ]


def test_family_resolution_reports_unavailable_family_and_effort() -> None:
    catalog = [_model("gpt-5.6-sol", "high"), _model("gpt-6-sol", "medium")]
    with pytest.raises(ValueError, match="sol.*high"):
        codex_models.resolve_candidates([("codex", "sol", "high")], catalog)
    with pytest.raises(ValueError, match="terra系列"):
        codex_models.resolve_candidates([("codex", "terra", "medium")], catalog)


@pytest.mark.asyncio
async def test_model_list_rejects_repeated_cursor() -> None:
    """ページ送りが循環したときは一部の一覧を完全な結果として扱わない。"""

    async def request(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        return {"data": [], "nextCursor": "same"}

    with pytest.raises(ValueError, match="ページ送りが不正"):
        await codex_models.fetch_catalog(request)


def test_family_resolution_failure_names_candidate_change() -> None:
    """系列を解決できない失敗は候補を変える操作を次の操作として持つ。"""
    with pytest.raises(next_action.ActionableError) as exc_info:
        codex_models.resolve_candidates([("codex", "terra", "medium")], [])
    assert "atk config usage" in exc_info.value.next_action
    assert "atk config set" not in exc_info.value.next_action
    assert "--model-type" in exc_info.value.next_action


def test_model_list_failure_names_login_check_and_candidate_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """App Serverを起動できない失敗はログインの確認と候補の変更を次の操作として持つ。"""
    monkeypatch.setattr(codex_models, "_APP_SERVER_COMMAND", ("agent-toolkit-missing-codex-executable",))
    with pytest.raises(next_action.ActionableError) as exc_info:
        _UNPATCHED_LIST_MODELS()
    assert "codex login status" in exc_info.value.next_action
    assert "atk config usage" in exc_info.value.next_action
    assert "atk config set" not in exc_info.value.next_action


@pytest.mark.asyncio
@pytest.mark.parametrize("observation_failure", [False, True])
async def test_model_catalog_reads_long_response_and_unterminated_eof(
    monkeypatch: pytest.MonkeyPatch, observation_failure: bool
) -> None:
    stream = asyncio.StreamReader(limit=64)
    spawned: list[int] = []
    model = {**_model("gpt-6-sol", "medium"), "description": "あ" * 50000}
    stream.feed_data(
        (
            json.dumps({"id": 1, "result": {}}) + "\n" + json.dumps({"id": 2, "result": {"data": [model]}}, ensure_ascii=False)
        ).encode()
    )
    stream.feed_eof()

    class Stdin:
        def write(self, data: bytes) -> None:
            message = json.loads(data)
            if message["method"] == "initialize":
                assert message["params"]["capabilities"].get("experimentalApi") is True

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

    async def wait() -> int:
        return 0

    async def start(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(stdin=Stdin(), stdout=stream, returncode=0, wait=wait, pid=1234)

    def observe(pid: int) -> None:
        spawned.append(pid)
        if observation_failure:
            raise RuntimeError("診断の書き出しに失敗")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    assert await codex_models.list_models_from_app_server(on_spawn=observe) == [model]
    assert spawned == [1234]


_MODEL_LIST_SERVER = """
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {"data": [json.loads(sys.argv[1])]} if request["method"] == "model/list" else {}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)

"""


@pytest.mark.windows
@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    3.25,
    reason=("実App Serverのstdin/stdoutで一覧を取得した後に、遅れて生成した子孫も解放する代表1系列。Windows CPU合計1.438秒。"),
)
async def test_model_list_reclaims_descendant_started_after_first_listing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = tmp_path / "model_list_server.py"
    server.write_text(_MODEL_LIST_SERVER + late_descendant.held_source(tmp_path / "model.release"), encoding="utf-8")
    model = _model("gpt-6-sol", "medium")
    monkeypatch.setattr(
        codex_models, "_APP_SERVER_COMMAND", (*late_descendant.cli_command(tmp_path, str(server)), json.dumps(model))
    )
    original = codex_models.fetch_catalog

    async def fetch_after_spawner(request: Any, **kwargs: Any) -> Any:
        await asyncio.to_thread(late_descendant.wait_spawner, tmp_path)
        late_descendant.arm(tmp_path, monkeypatch.setattr)
        return await original(request, **kwargs)

    monkeypatch.setattr(codex_models, "fetch_catalog", fetch_after_spawner)
    assert await codex_models.list_models_from_app_server() == [model]
    late_descendant.assert_released(tmp_path)


_GRANDCHILD_HOLDING_STDOUT_SERVER = """
import json, subprocess, sys
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
for line in sys.stdin:
    request = json.loads(line)
    if "id" in request:
        print(json.dumps({"id": request["id"], "result": {}}), flush=True)
"""


def test_app_server_closes_pipes_held_by_grandchild_before_loop_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    # pyfltr: allow-comment 利用枠の更新と同じく、asyncio.runの中で使い、子の終了後も孫が標準出力を持つ場合。
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def start(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    async def operation(request: Any) -> dict[str, Any]:
        return await request("probe", {})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(codex_models.process_tree, "stop_tree_by_pid", lambda _pid: None)
    command = (sys.executable, "-c", _GRANDCHILD_HOLDING_STDOUT_SERVER)
    assert asyncio.run(codex_models.with_app_server(operation, command=command)) == {}
    [process] = processes
    assert cast(Any, process)._transport.is_closing()  # noqa: SLF001


def test_app_server_wait_is_cut_short_by_the_cancel_signal() -> None:
    """atk serveの停止の合図で、応答しないApp Serverを待たずに打ち切る（2026-12-15のSIGKILL）。  pyfltr: allow-comment"""
    cancelled = threading.Event()
    cancelled.set()
    command = (sys.executable, "-c", "import time; time.sleep(60)")
    started = time.monotonic()
    with codex_models.process_tree.cancel_scope(cancelled), pytest.raises(codex_models.process_tree.ProcessCancelled):
        asyncio.run(codex_models.with_app_server(lambda request: request("probe", {}), command=command))
    assert time.monotonic() - started < remote_reads.STOP_SECONDS, "停止処理が子の回収を待つ上限より前に戻る"
