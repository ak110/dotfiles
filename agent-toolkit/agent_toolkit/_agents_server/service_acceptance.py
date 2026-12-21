"""管理サービスの世代の受付を公開し、終了した起動に上書きされた受付を取り戻す。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import uuid
from typing import TYPE_CHECKING, Any, cast

from agent_toolkit._agents_server import service_rpc, service_transport, service_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_projection import seed_from_previous
from agent_toolkit._agents_server.service_registry import restore_generation
from agent_toolkit._common import agents_generation_index, file_lock

if TYPE_CHECKING:
    from agent_toolkit._agents_server.service_generations import GenerationRegistry
    from agent_toolkit._agents_server.service_projection import ProjectionHub

_LOG = logging.getLogger("agent-toolkit.agents-server.service")

# 公開側が旧世代の準備の完了を待つ上限。静止の上限に、静止後の射影・登録の準備の時間を加えた値。  pyfltr: allow-comment
_PREPARE_WAIT_SECONDS = 90.0

# 初回の確定からの期限と、確定が届かなかった旧世代への再送間隔。  pyfltr: allow-comment
# 確認ごとに世代索引のロックを取るため、退役を記録する旧世代とロックを取り合わない程度に間隔を空ける。  pyfltr: allow-comment
_COMMIT_WAIT_SECONDS = 10.0
_COMMIT_RETRY_SECONDS = 0.25


class ServiceAcceptance:
    if TYPE_CHECKING:
        target: dict[str, Any]
        generation: str
        directory: pathlib.Path
        projections: ProjectionHub
        registry: GenerationRegistry
        retire_requested: bool
        _publish_lock: asyncio.Lock
        _discovery_written: bool
        _accepted: bool

    def record_discovery(self) -> None:
        self.registry.write_ready(cast("service_types.ReadyTarget", self.target))
        self._discovery_written = True

    def registration_lost(self) -> bool:
        return self._discovery_written and self.registry.displaced(self.generation, self.target["process"])

    async def publish(self) -> service_types.PublishedGeneration:
        async with self._publish_lock:
            with (self.directory / "publish.lock").open("a+", encoding="utf-8") as handle:
                await run_file_operation(file_lock.acquire_lock, handle)
                previous = None
                token = uuid.uuid4().hex
                try:
                    current = await restore_generation(self.registry)

                    entry = self.registry.generations().get(self.generation)
                    if entry is not None:
                        self.target["epoch"] = entry["epoch"]
                    if (
                        current is not None
                        and current["epoch"] >= self.target["epoch"]
                        and (current["generation"] != self.generation or current["process"] == self.target["process"])
                    ):
                        self._accepted = self._accepted or current.get("process") == self.target["process"]
                        return current
                    if (
                        current is not None
                        and current.get("ready")
                        and service_transport.process_alive(current["process"])
                        and current["generation"] != self.generation
                    ):
                        try:
                            await seed_from_previous(
                                self.projections, self.directory, current, self.target, token, timeout=_PREPARE_WAIT_SECONDS
                            )
                        except Exception as error:
                            raise await self._deferred(current, token, error) from error
                        previous = current
                    accepted = self.registry.publish(
                        self.generation,
                        endpoint=self.target["endpoint"],
                        process=self.target["process"],
                        server_instance=self.target["server_instance"],
                        root=pathlib.Path(self.target["root"]) if self.target.get("root") else None,
                    )
                    await self.projections.activate()
                    self._accepted = self._accepted or accepted.get("process") == self.target["process"]
                    return accepted
                finally:
                    try:
                        if previous is not None:
                            await self._commit(previous, token)
                    finally:
                        file_lock.release_lock(handle)

    async def _deferred(self, previous: service_types.Peer, token: str, error: Exception) -> service_rpc.HandoverDeferred:
        """準備が成立しなかった旧世代へ取消を送り、受付を移していないことと次の操作を示す。  pyfltr: allow-comment

        公開前の準備では会話を移さないため、取消の成否によらず旧世代が受付と書き込みの所有を保つ。
        取消を確認できない場合だけ、旧世代の静止が残り得ることを示す。
        """
        try:
            outcome = await service_rpc.request(previous, "abort_update", {"token": token}, timeout=_COMMIT_WAIT_SECONDS)
        except (OSError, EOFError, RuntimeError) as abort_error:
            outcome = f"未確認（{type(abort_error).__name__}: {abort_error}）"
        alive = service_transport.process_alive(previous["process"])
        abort_acknowledged = isinstance(outcome, str) and outcome in {"aborted", "released"}
        next_action = (
            "現行の受付先をそのまま使う。受理済みの操作が終わった後に、接続し直すか更新の公開を再試行する"
            if abort_acknowledged
            else (
                "旧世代のstderr.logと応答を確かめる。応答しなければ旧世代へSIGTERMを送り、終了を確かめてから接続し直す"
                if alive
                else "旧世代は終了している。接続し直して公開を再試行する"
            )
        )
        return service_rpc.HandoverDeferred(
            "旧世代の引継ぎ準備が成立しないため、新しい世代を受付先として公開しませんでした。"
            f"旧世代: generation={previous['generation']} process={previous['process']} 生存={alive}。"
            f"準備の取消: {outcome}。公開前のため会話は移しておらず、旧世代が受付と書き込みの所有を保ちます。"
            f"原因: {type(error).__name__}: {error}。次の操作: {next_action}",
            next_action=next_action,
            abort_acknowledged_for=(previous["generation"], previous["process"]) if abort_acknowledged else None,
        )

    async def _commit(self, previous: service_types.PublishedGeneration, token: str) -> None:
        """確定を再送し、応答を失った場合は今回の移転の確定記録で判断する。  pyfltr: allow-comment"""
        arguments = {"token": token, "current": self._current()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _COMMIT_WAIT_SECONDS
        first_error: OSError | EOFError | None = None
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    try:
                        await service_rpc.request(previous, "commit_update", arguments, timeout=deadline - loop.time())
                        return
                    except (OSError, EOFError) as error:
                        first_error = first_error or error

                    alive = service_transport.process_alive(previous["process"])
                    if await run_file_operation(self.registry.handover_confirmed, self.target, previous):
                        return
                    if not alive:
                        raise RuntimeError(
                            "旧世代が終了し、会話移転の確定記録がありません。"
                            "旧世代の会話は新世代へ移っていないことがあります: "
                            f"generation={previous['generation']} process={previous['process']} "
                            f"error={type(first_error).__name__}: {first_error}"
                        ) from first_error
                    await asyncio.sleep(_COMMIT_RETRY_SECONDS)
        except TimeoutError as timeout:
            raise first_error or timeout from None

    def _current(self) -> dict:
        current = self.registry.current()
        if current is not None and current["process"] == self.target["process"]:
            self.target["epoch"] = current["epoch"]
        return cast("dict", current or self.target)

    def _superseded(self) -> bool:
        return self._current()["epoch"] > self.target["epoch"]

    async def _reclaim_acceptance(self, current: dict) -> bool:
        """同じ世代鍵の別の起動が上書きした受付を、その起動の終了後に取り戻し、取り戻せたかを返す。  pyfltr: allow-comment

        受付の記録は世代鍵ごとに1件で、この常駐を生存と判定できなかった同じ世代鍵の起動は記録を上書きできる。
        その起動が終了しても、受付の復元は別の世代の生存者だけを探すため、記録は終了したプロセスを指したまま残る。
        この常駐は記録から外れたと判定して新しい接続と自動再開を止めるため、自分で受付記録を書き直して公開する。
        上書きした起動が生きている間と、退役と記録された世代は取り戻さない。
        一度も受付先にならなかった起動は、公開の手順（状態ファイルの書き出しを含む）を経ずに受付へ出さないよう対象にしない。

        2026-12-09、同じ版の短命な起動に受付を奪われた常駐が、その起動の終了後も利用上限の解除待ちを再開しなかった。
        """
        process = current.get("process")
        if (
            not self._discovery_written
            or not self._accepted
            or self.retire_requested
            or current.get("retired")
            or agents_generation_index.generation_process_alive(process)
        ):
            return False
        return await self._republish(process)

    async def _reclaim_from_older(self, current: dict) -> bool:
        """受付が旧版の世代へ戻されたとき、自分の世代を受付先へ戻し、戻せたかを返す。  pyfltr: allow-comment

        上書きした起動の終了を受付の復元が検出すると、受付は生存する旧版の世代へ移り、自分の世代の記録は未公開に戻る。
        上書きした起動が退役を記録していれば`retired`も付くが、この常駐の退役ではないため取り戻しを妨げない。
        受付が自分より新しい版の世代にあるときは、正規の更新なので取り戻さない。

        2026-12-10、受付が旧版の世代へ戻った後、同じ版の常駐が受付を取り戻さず、同じ版の起動が失敗し続けた。
        """
        if not self._discovery_written or not self._accepted or self.retire_requested:
            return False
        entry = (await run_file_operation(self.registry.generations)).get(self.generation)
        if entry is None:
            return False
        process = entry.get("process")
        if process in (None, self.target["process"]) or agents_generation_index.generation_process_alive(process):
            return False
        version = agents_generation_index.version_tuple
        if version(current["version"]) >= version(entry["version"]):
            return False
        if not await run_file_operation(self.registry.clear_displaced_retirement, self.generation, self.target["process"]):
            return False
        return await self._republish(process)

    async def _republish(self, displaced: object) -> bool:
        try:
            await run_file_operation(self.registry.write_ready, self.target)
            accepted = await run_file_operation(
                self.registry.publish,
                self.generation,
                endpoint=self.target["endpoint"],
                process=self.target["process"],
                server_instance=self.target.get("server_instance"),
                root=pathlib.Path(self.target["root"]) if self.target.get("root") else None,
            )
        except ValueError as error:
            # pyfltr: allow-comment 確認と書き込みの間に同じ世代鍵の別の起動が公開した。その起動が受付を持つ。
            _LOG.warning("同じ世代の受付を取り戻せませんでした: generation=%s 理由=%s", self.generation, error)
            return False
        await self.projections.activate()
        _LOG.warning(
            "同じ世代の終了した起動が上書きした受付を取り戻しました: generation=%s 上書きした起動=%s",
            self.generation,
            displaced,
        )
        return accepted["generation"] == self.generation and accepted["process"] == self.target["process"]
