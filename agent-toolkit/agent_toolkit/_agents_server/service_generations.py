"""管理サービスの受付世代をOS排他下で切り替え、遅れた準備の逆行を防ぐ。  pyfltr: allow-comment

`generations.json`は受付先の記録であり、ジョブ管理表にしない。実行の復旧には既存のsession登録簿とbackendの物理記録を使う。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import time
from contextlib import AbstractContextManager
from typing import Literal, cast

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._common import agents_generation_index
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import service_load


def _allowed_reader(data: service_types.GenerationIndex, version: str) -> bool:
    minimum = data.get("repository_reader_minimum")
    return minimum is None or agents_generation_index.version_tuple(version) >= tuple(minimum)


def _require_generation_owner(generation: str, process: str, recorded: object) -> None:
    if recorded != process and agents_generation_index.generation_process_alive(recorded):
        raise ValueError(Check.OWNER.explain(f"同じ世代の管理サービスが既に稼働しています: generation={generation}"))


def _ready_process(path: pathlib.Path) -> str | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["process"]
    except FileNotFoundError:
        return None


class GenerationRegistry:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory

    def _locked(self, *, write: bool = True) -> AbstractContextManager[service_types.GenerationIndex]:
        return cast(
            "AbstractContextManager[service_types.GenerationIndex]",
            agents_generation_index.locked_index(self.directory, write=write),
        )

    def _record_acceptance_change(
        self,
        cause: Literal["publish", "restore_after_exit"],
        before: service_types.PublishedGeneration | None,
        after: service_types.PublishedGeneration,
    ) -> None:
        if before is not None and before["process"] == after["process"] and before["generation"] == after["generation"]:
            return
        old = "-" if before is None else f"{before['generation']}/{before['process']}/{before['epoch']}"
        new = f"{after['generation']}/{after['process']}/{after['epoch']}"
        with contextlib.suppress(OSError), (self.directory / f"{after['generation']}.stderr.log").open("ab") as stream:
            stream.write(
                f"service_acceptance at={time.time():.3f} cause={cause} actor_pid={os.getpid()} old={old} new={new}\n".encode()
            )

    def write_ready(self, target: service_types.GenerationTarget) -> None:
        generation = target["generation"]
        path = self.directory / f"{generation}.json"
        with self._locked(write=False) as data:
            entry = data["generations"].get(generation, {})
            _require_generation_owner(generation, target["process"], entry.get("process"))
            _require_generation_owner(generation, target["process"], _ready_process(path))
            atomic_write(path, json.dumps(target))

    def read_ready(self, generation: str) -> service_types.GenerationTarget | None:
        """readyを置換・削除と同じ排他の内側で読む。記録が無ければNoneを返す。  pyfltr: allow-comment

        読めない（PermissionError）時は記録の不在とせずに送出し、読み直すかを呼出側に任せる。
        """
        path = self.directory / f"{generation}.json"
        with self._locked(write=False):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None

    def remove_ready(self, generation: str, process: str) -> None:
        path = self.directory / f"{generation}.json"
        with self._locked(write=False):
            if _ready_process(path) == process:
                path.unlink(missing_ok=True)

    def displaced(self, generation: str, process: str) -> bool:
        with self._locked(write=False) as data:
            recorded = data["generations"].get(generation, {}).get("process")
            if recorded == process:
                return False
            if agents_generation_index.generation_process_alive(recorded):
                return True
            # pyfltr: allow-comment 未公開の正当な起動は、自分の受付記録を持つが、世代の記録にまだ反映されていない。
            return _ready_process(self.directory / f"{generation}.json") != process

    def reserve(
        self, generation: str, root: pathlib.Path, version: str, *, for_update: bool = False
    ) -> service_types.GenerationEntry:
        with self._locked() as data:
            entries = data["generations"]
            current = entries.get(data["current"])
            if not _allowed_reader(data, version):
                if not for_update and current is not None and _allowed_reader(data, current["version"]):
                    return current.copy()
                raise ValueError(
                    Check.DATA.explain(
                        "設定の移行後は旧バージョンの管理サービスを起動できません。新しいバージョンから再接続してください"
                    )
                )
            requested = agents_generation_index.version_tuple(version)
            accepted = agents_generation_index.version_tuple(current["version"]) if current else ()
            if for_update and accepted > requested:
                raise ValueError(Check.DATA.explain(f"現在の受付より古い版は公開できません: generation={generation}"))
            if generation not in entries:
                if current is not None and accepted > requested:
                    return current.copy()
                entries[generation] = {
                    "generation": generation,
                    "epoch": data["next_epoch"],
                    "root": str(root),
                    "version": version,
                    "ready": False,
                }
                data["next_epoch"] += 1
            entry = entries[generation]
            if for_update and entry.get("retired"):
                raise ValueError(Check.DATA.explain(f"退役した候補は更新で公開できません: generation={generation}"))
            if current is not None and current["epoch"] > entry["epoch"]:
                if for_update:
                    if entry.get("process") or entry.get("ready"):
                        raise ValueError(Check.DATA.explain(f"公開済みの受付を旧候補へ戻せません: generation={generation}"))
                    # pyfltr: allow-comment 公開延期後の再試行で、古い予約順だけを理由に指定版が選ばれないのを防ぐ。
                    entry["epoch"] = data["next_epoch"]
                    data["next_epoch"] += 1
                    return entry.copy()
                return current.copy()
            return entry.copy()

    def publish(
        self,
        generation: str,
        *,
        endpoint: str,
        process: str,
        server_instance: str | None = None,
        root: pathlib.Path | None = None,
    ) -> service_types.PublishedGeneration:
        with self._locked() as data:
            entries = data["generations"]
            entry = entries[generation]
            if not _allowed_reader(data, entry["version"]):
                raise ValueError(Check.DATA.explain("設定の移行後は旧バージョンを受付先として公開できません"))
            _require_generation_owner(generation, process, entry.get("process"))
            _require_generation_owner(generation, process, _ready_process(self.directory / f"{generation}.json"))
            previous = entries.get(data["current"])
            before = None if previous is None else cast("service_types.PublishedGeneration", previous.copy())
            if entry.get("process") != process:
                entry.pop("handover_source", None)
                entry.pop("handover_confirmed", None)
            entry.update(ready=True, endpoint=endpoint, process=process)
            if server_instance is not None:
                entry["server_instance"] = server_instance
            if root is not None:
                entry["root"] = str(root)
            current = entries.get(data["current"])
            if current is None or entry["epoch"] >= current["epoch"]:
                if current is not None and current is not entry:
                    entry["handover_source"] = [current["generation"], current["process"]]
                    entry.pop("handover_confirmed", None)
                data["current"] = generation
                current = entry
            after = cast("service_types.PublishedGeneration", current.copy())
        self._record_acceptance_change("publish", before, after)
        return after

    def clear_displaced_retirement(self, generation: str, process: str) -> bool:
        """世代の記録が終了した別のプロセスを指すとき、その退役の印を外し、外せたかを返す。  pyfltr: allow-comment

        続けて`publish`で、生きている`process`をこの世代の受付先として記録し直す。
        """
        with self._locked() as data:
            entry = data["generations"].get(generation)
            if entry is None:
                return False
            recorded = entry.get("process")
            if recorded == process or agents_generation_index.generation_process_alive(recorded):
                return False
            entry.pop("retired", None)
            return True

    def begin_stop(self, generation: str, process: str) -> bool:
        """接続口を閉じる前に終了の開始を記録する。自身が受付先なら記録せずFalseを返す。  pyfltr: allow-comment

        `restore`は、記録した起動単位へ受付を戻さない。
        退役の印は終了処理の最後に付ける。それまでの登録や結果の書き込みを受付先が受けられるよう、
        受付先は退役の印がない生存世代を待って自身のアイドル終了を見送る。

        2026-12-23、接続口を閉じた旧世代が退役を記録する前に新世代が終了し、受付が応答しない旧世代へ戻って再接続が失敗した。
        """
        with self._locked() as data:
            entry = data["generations"].get(generation)
            if entry is None or entry.get("process") != process:
                return True
            if data["current"] == generation:
                return False
            entry["stopping"] = process
            return True

    def confirm_handover(self, generation: str, process: str) -> None:
        """旧世代が会話と資源を持たないと確認した結果を、今回の受付先に残す。"""
        with self._locked() as data:
            current = data["generations"].get(data["current"])
            if current is not None and current.get("handover_source") == [generation, process]:
                current["handover_confirmed"] = True

    def handover_confirmed(self, target: service_types.GenerationTarget, previous: service_types.GenerationTarget) -> bool:
        """今回の受付先と移転元の起動単位が両方一致する確定記録だけを使う。"""
        with self._locked(write=False) as data:
            entry = data["generations"].get(target["generation"], {})
            return (
                entry.get("process") == target["process"]
                and entry.get("handover_source") == [previous["generation"], previous["process"]]
                and entry.get("handover_confirmed") is True
            )

    def current(self) -> service_types.PublishedGeneration | None:
        """現行受付先を読み、接続先の生存・認証は通信境界で確かめる。"""
        return cast("service_types.PublishedGeneration | None", agents_generation_index.current_generation(self.directory))

    def restore(self) -> service_types.PublishedGeneration | None:
        """受付先のプロセスが終了していれば、復帰できる世代へ受付を戻し、戻した後の受付先を返す。  pyfltr: allow-comment

        復帰できる世代は、生存し、ready・非退役で、終了を始めておらず（`begin_stop`）、設定を読める版の世代に限り、そのうちepoch最大の世代を選ぶ。
        epochは予約時から不変の順序ではなく、下の付け替えで変わる。

        各世代は受付先のepochが下がらない前提で遅れた通知を捨てる。戻す世代へ終了した受付先のepochを引き継がせ、
        どの世代からも新しい受付先として観測できるようにする。
        終了した世代は未公開へ戻して次のepochを与え、同じ配布物の次の起動を、戻した世代より新しい候補として公開できるようにする。
        それより後に準備された未公開の候補は順序を保って繰り下げ、終了した世代の再起動より新しい順序に保つ。
        復帰できる世代がなければ（生存していても未ready・退役済み・終了中・設定を読めない版なら）変更しない。
        転送側が受付先のrootから同じ世代を起動し直す。

        2026-11-18、公開直後に終了した新世代を受付先が指し続け、生存していた旧世代の状態保存とユーザーへの送達が失敗した。
        """
        current = self.current()
        if current is None or service_transport.process_alive(current["process"]):
            return current
        with self._locked() as data:
            entries = data["generations"]
            exited = entries.get(data["current"])
            if exited is None or service_transport.process_alive(exited["process"]):
                return cast("service_types.PublishedGeneration", exited.copy()) if exited is not None else None
            survivors = [
                entry
                for entry in entries.values()
                if entry is not exited
                and entry.get("ready")
                and not entry.get("retired")
                and entry.get("stopping") != entry["process"]
                and _allowed_reader(data, entry["version"])
                and service_transport.process_alive(entry["process"])
            ]
            if not survivors:
                return cast("service_types.PublishedGeneration", exited.copy())
            survivor = max(survivors, key=lambda entry: entry["epoch"])
            before = cast("service_types.PublishedGeneration", exited.copy())
            released = exited["epoch"]
            for entry in entries.values():
                if entry["epoch"] > released:
                    entry["epoch"] += 1
            survivor["epoch"], exited["epoch"] = released, released + 1
            data["next_epoch"] += 1
            exited["ready"] = False
            data["current"] = survivor["generation"]
            after = cast("service_types.PublishedGeneration", survivor.copy())
        self._record_acceptance_change("restore_after_exit", before, after)
        return after

    def generations(self) -> dict[str, service_types.GenerationEntry]:
        with self._locked(write=False) as data:
            return {name: entry.copy() for name, entry in data["generations"].items()}

    def withdraw_idle(self, target: service_types.GenerationTarget, source: pathlib.Path) -> None:
        with self._locked() as data:
            current = data["generations"].get(data["current"])
            if (
                current is not None
                and current["generation"] == target["generation"]
                and current["process"] == target["process"]
            ):
                current.update(ready=False, root=str(source))

    def retire(self, generation: str, process: str) -> None:
        with self._locked() as data:
            entries = data["generations"]
            entry = entries.get(generation)
            if entry is None or entry.get("process") != process or data["current"] == generation:
                return
            if self._has_live_successor(generation, process):
                return
            entry.update(ready=False, retired=True)
            for name, value in tuple(entries.items()):
                if name == data["current"] or not value.get("retired"):
                    continue
                obsolete = not pathlib.Path(value["root"]).exists() or any(
                    other["root"] == value["root"] and other["epoch"] > value["epoch"] for other in entries.values()
                )
                if obsolete and not self._has_live_successor(name, value.get("process")):
                    for suffix in (".json", ".stderr.log", service_load.FILE_SUFFIX):
                        try:
                            (self.directory / (name + suffix)).unlink(missing_ok=True)
                        except PermissionError:
                            # Windowsの終了診断writerが閉じるまでは、次の起動時の回収へ残す。
                            break
                    else:
                        entries.pop(name, None)

    def forget_exited(self) -> int:
        """退役を記録できずに終了した世代の発見・負荷情報を消し、件数を返す。  pyfltr: allow-comment

        強制終了した世代の受付記録と負荷記録は残り続け、発見の一覧に終了済みの世代として現れる。
        世代と順序（epoch）の記録は消さない。消すと、同じ版の旧内容の保持コピーからの接続が旧世代を新しい順序で予約し直し、
        受付先を旧コードへ戻せる。
        受付先と、受付先の復元が次の起動のために未公開へ戻した世代は対象にしない。
        公開されずに終わった予約（`process`のない世代）は、受付記録のプロセスが終了していれば、その受付記録と負荷記録を消す。
        世代索引は書き換えない（使い終わった隔離領域の削除は、索引が最近書かれた領域を起動の途中とみなして残す）。
        """
        removed = 0
        with self._locked(write=False) as data:
            entries = data["generations"]
            for name, entry in entries.items():
                process = entry.get("process")
                if not process and name != data["current"]:
                    removed += self._forget_unpublished(name)
                    continue
                if (
                    name == data["current"]
                    or not entry.get("ready")
                    or not process
                    or service_transport.process_alive(process)
                    or self._has_live_successor(name, process)
                ):
                    continue
                found = False
                with contextlib.suppress(OSError, ValueError):
                    receipt = self.directory / f"{name}.json"
                    if _ready_process(receipt) == process:
                        receipt.unlink()
                        found = True
                with contextlib.suppress(OSError):
                    (self.directory / (name + service_load.FILE_SUFFIX)).unlink()
                    found = True
                removed += found
        return removed

    def _forget_unpublished(self, name: str) -> bool:
        receipt = self.directory / f"{name}.json"
        try:
            ready_process = _ready_process(receipt)
        except OSError, ValueError, KeyError, TypeError:
            return False
        if ready_process is None or agents_generation_index.generation_process_alive(ready_process):
            return False
        with contextlib.suppress(OSError):
            receipt.unlink()
        with contextlib.suppress(OSError):
            (self.directory / (name + service_load.FILE_SUFFIX)).unlink()
        return True

    def _has_live_successor(self, generation: str, process: str | None) -> bool:
        ready_process = _ready_process(self.directory / f"{generation}.json")
        return ready_process != process and agents_generation_index.generation_process_alive(ready_process)

    def retired(self, generation: str, process: str) -> bool:
        with self._locked(write=False) as data:
            entry = data["generations"].get(generation)
            return entry is None or (bool(entry.get("retired")) and entry.get("process") == process)
