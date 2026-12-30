"""同時数を役割や担当ごとに分けて定めると合計を止める主体がなく、CPUが飽和して全操作の応答が遅れた（2026年11月15日のprocess-loop
で作業中のCodexセッションが39まで増え、フックの所要が6倍を超えた）。
起動を列に並べて待たせていた時は、列の先頭が全員を止める不具合が続き、仕上げの仕事が新しい調査の後ろに並んだ。
`atk agents wait`で子か空きを待つ親が枠を持つと、子や孫を起動できずに全体が止まるため、その親は数えない。
オーケストレーターが枠の空きを待つと、担当の終了を取り込んで枠を空ける者がいなくなる（2026年12月7日に約80分）。
レビューや公開などの仕上げを負荷で断ると、高い負荷が続くホストで仕上げが始まらない（2026年12月24日のeuryale）。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import os
import pathlib
import sqlite3
import sys
import time
from collections.abc import Generator, Mapping
from typing import Any

from agent_toolkit._agents_server import session_errors, shared_layout, tool_arguments
from agent_toolkit._atk import config_settings, status_resources
from agent_toolkit._common import agents_capacity, agents_db, delivery_class, file_lock, status_reader, storage_locations
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import ActionableError

CONFIG_KEY = "agents_concurrency"
LOAD_FACTOR = 1.5
LOAD_RAMP_SECONDS = 60.0
"""1分の負荷平均には、始めた担当の分がこの程度遅れて表れる。
足さないと、負荷が下がった時に多くの起動が一度に通り、また負荷が跳ね上がる。 pyfltr: allow-comment(判断の理由)
"""
LOAD_INTERVAL_SECONDS = 180.0
"""担当のほかの仕事で負荷が高いままの時に、新しい作業が永久に止まらないようにする。 pyfltr: allow-comment(判断の理由)"""
LOAD_TIMED_STARTS_CORE_SHARE = 0.5
"""負荷が高いままでも時間で始める人数を、論理CPU数のこの割合までに限る。
限りがないと、負荷が高いまま人数だけが増え続けた（2026年12月25日、12コアで9人から16人）。
pyfltr: allow-comment(判断の理由)
"""
LOAD_CLAIM_MARGIN = 0.1
"""空きを知らせた会話の最初の1件に、断る線からの超過を許す割合。
負荷は線の前後で揺れ、2026年12月26日のeuryale（線は18）では、知らせの17〜48秒後に18.0〜18.8で断ったことが7回あった。
pyfltr: allow-comment(判断の理由)
"""
PARENT_SHARE = 2
"""1人の親が枠を埋めると、ほかのレーンとオーケストレーターの起動が断られ続ける（2026年12月27日〜29日のcirceでは、12件の
うち6〜9件を1人が占めていた）。オーケストレーターの起動はスーパーバイザーの名前で頼まれるため、当たらない。
半分より小さくすると、ほかに頼む担当がいない時の並列の作業が遅くなる。 pyfltr: allow-comment(判断の理由)
"""
CLAIM_SECONDS = 60.0
"""一度に全員を起こすと、起きた親どうしが互いを作業中とみなし、全員がまた断られ続けうる。 pyfltr: allow-comment(判断の理由)"""
_WORKING_STATUSES = frozenset({"starting", "running"})
EXEMPT_MODEL_TYPE = "orchestrate"
_WAIT_NEXT_ACTION = (
    "担当は作られていない。`atk agents wait`で空きを待ち（process-loopのオーケストレーターは待たずにターンを終えれば、"
    "空いた時に起こされる。頼んだ内容は残り、後任の起動の依頼に載るので、段取りへ書き写さない）、"
    "空いたら、その時に始めたい順に、断られるまで続けて頼む"
)
_LOAD_NEXT_ACTION = (
    "公開・統合・実行レビューなどの仕上げか`high`の仕事なら、"
    "`claude_quota_override`（`atk agents start`では`--claude-quota-override <理由>`）に理由を書いて、すぐ頼み直す。"
    f"それ以外の新しい作業なら、{_WAIT_NEXT_ACTION}"
)


def exempt(model_type: object) -> bool:
    return model_type == EXEMPT_MODEL_TYPE


class Full(ActionableError):
    def __init__(self, block: Block) -> None:
        super().__init__(
            f"満員のため、担当を起動していない: {block.reason}",
            next_action=_LOAD_NEXT_ACTION if block.load else _WAIT_NEXT_ACTION,
        )
        delivery_class.mark(self, delivery_class.RESENDABLE)
        session_errors.mark_start_not_created(self, session_errors.FULL_STAGE)


@dataclasses.dataclass(frozen=True)
class Block:
    reason: str
    load: bool = False


def _wait_running(root_session_id: str, owner_status_file: str, state_root: pathlib.Path | None) -> bool:
    """コマンド文字列や表示用の要約ではなく実際の待機の排他を使い、検索語・引用・要約の省略による誤判定を避ける。
    pyfltr: allow-comment(判断の理由)
    """
    lock_path = shared_layout.status_directory(root_session_id, state_root) / "wait-locks" / f"{owner_status_file}.lock"
    if not lock_path.exists():
        return False
    try:
        with lock_path.open("a+b") as handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return True
            file_lock.release_lock(handle)
    except OSError:
        return False
    return False


@dataclasses.dataclass(frozen=True)
class Limit:
    value: int | None
    source: str


def resolve_limit(setting: str, cpu_count: int | None = None) -> Limit:
    parsed = config_settings.parse_agents_concurrency(setting)
    if parsed is None:
        return Limit(None, f"{CONFIG_KEY}=off")
    kind, number = parsed
    if kind == "absolute":
        return Limit(int(number), f"{CONFIG_KEY}={setting}")
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return Limit(max(1, math.floor(cpus * number)), f"{CONFIG_KEY}={setting}（論理CPU {cpus}）")


def configured_limit() -> Limit:
    """`atk config`の設定（環境変数を含む）から上限を求める。

    旧設定の移行を伴う`config.resolve_mutable_setting`は使わず、保存値を読むだけにする。
    起動のたびに設定ファイルの書換えを起こさないためである。 pyfltr: allow-comment(判断の理由)
    """
    return resolve_limit(config_settings.raw_mutable_setting(CONFIG_KEY))


def gates_load() -> bool:
    """負荷で起動を断るホストか。測って決めたLinuxだけで働かせる。 pyfltr: allow-comment(判断の理由)"""
    return sys.platform.startswith("linux")


def host_load() -> tuple[float, int] | None:
    if not gates_load() or any(os.environ.get(name) for name in storage_locations.TEST_ENVS):
        return None
    return status_resources.load_pressure()


def _load_block(working: int, state_root: pathlib.Path | None, now: float, *, reserved: int, claimed: bool) -> Block | None:
    if working == 0 or (load := host_load()) is None:
        return None
    average, cores = load
    starts = agents_capacity.recent_starts(now - LOAD_INTERVAL_SECONDS, state_root)
    ramping = sum(now - started < LOAD_RAMP_SECONDS for started, _new_work in starts)
    if average + ramping + reserved < LOAD_FACTOR * cores * (1 + LOAD_CLAIM_MARGIN if claimed else 1):
        return None
    if working < cores * LOAD_TIMED_STARTS_CORE_SHARE and not reserved and not any(new_work for _started, new_work in starts):
        return None
    return Block(
        f"ホストの負荷が高い（1分の負荷平均{average:.1f}、直近1分の起動{ramping}件、論理CPU {cores}の{LOAD_FACTOR}倍以上、"
        f"作業中{working}人）",
        load=True,
    )


@dataclasses.dataclass(frozen=True)
class Asker:
    """オーケストレーターの`key`は、交代の後の会話へも知らせられるよう、スーパーバイザーのIDとする。
    pyfltr: allow-comment(判断の理由)
    """

    key: str | None
    root: str = ""
    writer: str = ""


@dataclasses.dataclass(frozen=True)
class Requested:
    """`name`が同じ起動は、同じ仕事の頼み直しとみなす。 pyfltr: allow-comment(判断の理由)"""

    name: str
    arguments: Mapping[str, Any]
    agent_id: str


@dataclasses.dataclass(frozen=True)
class Observation:
    working_sessions: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    parents: Mapping[str, str] = dataclasses.field(default_factory=dict)

    @property
    def working(self) -> int:
        return len(self.working_sessions)


def observe(state_root: pathlib.Path | None = None, *, excluding: str | None = None) -> Observation:
    return _observe(state_root, _refusals(state_root), time.time(), excluding)


def _observe(
    state_root: pathlib.Path | None, refusals: dict[str, agents_capacity.Refusal], now: float, excluding: str | None
) -> Observation:
    sessions: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    cutoff = status_reader.heartbeat_cutoff()
    owners: set[tuple[str, str, str]] = set()
    for root_session_id in shared_layout.list_root_session_ids(state_root):
        snapshot = status_reader.load_root(root_session_id, state_root, cutoff=cutoff, agent_rows=())
        sessions.update(snapshot.sessions)
        failures.extend(snapshot.failures)
        owners.update(
            (root_session_id, str(value["owner_status_file"]), str(value["host_session_id"]))
            for value in snapshot.sessions.values()
            if isinstance(value.get("owner_status_file"), str) and isinstance(value.get("host_session_id"), str)
        )
    owners |= agents_db.owners(state_root)
    only_waiting: set[object] = {host for root, owner, host in owners if _wait_running(root, owner, state_root)}
    for key, refusal in refusals.items():
        if refusal["claimed_at"] is None:
            if _wait_running(refusal["root"], refusal["writer"], state_root):
                only_waiting.add(key)
        elif _claimed(refusal, now):
            # 空きを知らせた会話は、待機の排他を放す前から作業中に戻ったとみなす。 pyfltr: allow-comment(判断の理由)
            only_waiting.discard(key)
    if excluding is not None:
        only_waiting.add(excluding)
    sessions = {key: value for key, value in sessions.items() if not agents_db.is_agent_id(key)}
    sessions.update((row["session_id"], row) for row in agents_capacity.occupying(state_root))
    working = sorted(
        key
        for key, value in sessions.items()
        if value.get("status") in _WORKING_STATUSES
        and not exempt(value.get("model_type"))
        and key not in only_waiting
        and value.get("conversation_id") not in only_waiting
    )
    parents = {key: parent for key in working if isinstance(parent := sessions[key].get("parent_id"), str)}
    return Observation(tuple(working), tuple(failures), parents)


def _claimed(refusal: agents_capacity.Refusal | None, now: float) -> bool:
    return refusal is not None and refusal["claimed_at"] is not None and now - refusal["claimed_at"] < CLAIM_SECONDS


def _refusals(state_root: pathlib.Path | None) -> dict[str, agents_capacity.Refusal]:
    if not agents_db.exists(state_root):
        return {}
    with agents_db.connect(state_root) as connection:
        return agents_capacity.refusals(connection)


def _block(asker: str | None, *, new_work: bool, reserved: int, state_root: pathlib.Path | None) -> Block | None:
    limit = configured_limit()
    if limit.value is None:
        return None
    now = time.time()
    refusals = _refusals(state_root)
    observed = _observe(state_root, refusals, now, asker)
    working = observed.working
    if working + reserved >= limit.value:
        return Block(f"作業中の担当が上限に達している（{working}件、{limit.source}）")
    if asker is not None and agents_db.is_agent_id(asker):
        own = sum(parent == asker for parent in observed.parents.values())
        if own >= (share := max(1, limit.value // PARENT_SHARE)):
            return Block(
                f"この担当の作業中の子が、1人の親の上限に達している（{own}件、上限{share}件はホスト全体の上限の半分）。"
                "子が終われば空く"
            )
    if not new_work:
        return None
    # 仕上げの空きの知らせは、負荷を確かめずに出している。 pyfltr: allow-comment(判断の理由)
    told = refusals.get(asker) if asker is not None else None
    claimed = _claimed(told, now) and told is not None and told["new_work"]
    return _load_block(working, state_root, now, reserved=reserved, claimed=claimed)


@contextlib.contextmanager
def _locked(state_root: pathlib.Path | None) -> Generator[None]:
    root = _state_paths.state_dir() if state_root is None else state_root
    directory = root / "agents-server" / "admission"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


@contextlib.contextmanager
def seat(
    asker: Asker,
    *,
    model_type: str | None,
    new_work: bool,
    requested: Requested | None = None,
    state_root: pathlib.Path | None = None,
) -> Generator[None]:
    if exempt(model_type):
        yield
        return
    with _locked(state_root):
        block = _block(asker.key, new_work=new_work, reserved=0, state_root=state_root)
        if asker.key is not None:
            with agents_db.connect(state_root) as connection:
                _remember(connection, asker, refused=block is not None, new_work=new_work)
                if requested is not None and block is not None:
                    agents_capacity.remember_refused_start(connection, asker.key, requested.name, requested.arguments)
                elif requested is not None:
                    agents_capacity.retry_refused_start(connection, asker.key, requested.name, requested.agent_id)
        if block is not None:
            raise Full(block)
        yield


def _remember(connection: sqlite3.Connection, asker: Asker, *, refused: bool, new_work: bool) -> None:
    assert asker.key is not None
    previous = agents_capacity.refusals(connection).get(asker.key)
    if not refused:
        # まだ空きを知らせていなければ、断られたほかの仕事が残るので消さない。 pyfltr: allow-comment(判断の理由)
        if previous is not None and previous["claimed_at"] is not None:
            agents_capacity.forget_refusal(connection, asker.key)
        return
    if previous is not None and previous["claimed_at"] is None:
        # 仕上げと新しい作業の両方を断られていれば、先に始められる仕上げの空きで知らせる。 pyfltr: allow-comment(判断の理由)
        new_work = new_work and previous["new_work"]
    agents_capacity.remember_refusal(
        connection,
        asker.key,
        {
            "root": asker.root,
            "writer": asker.writer,
            "new_work": new_work,
            "claimed_at": None,
            "at": agents_db.now(),
        },
    )


def refused(key: str | None, state_root: pathlib.Path | None = None) -> bool:
    return key is not None and (found := _refusals(state_root).get(key)) is not None and found["claimed_at"] is None


@contextlib.contextmanager
def vacancy(key: str, state_root: pathlib.Path | None = None) -> Generator[bool]:
    if not refused(key, state_root):
        yield False
        return
    with _locked(state_root):
        refusals = _refusals(state_root)
        found = refusals.get(key)
        if found is None or found["claimed_at"] is not None:
            yield False
            return
        now = time.time()
        reserved = sum(_claimed(other, now) for other in refusals.values())
        block = _block(key, new_work=found["new_work"], reserved=reserved, state_root=state_root)
        yield block is None
        if block is None:
            with agents_db.connect(state_root) as connection:
                agents_capacity.remember_refusal(connection, key, {**found, "claimed_at": now})


def refused_starts(key: str, state_root: pathlib.Path | None = None) -> list[tuple[str, str]]:
    if not agents_db.exists(state_root):
        return []
    with agents_db.connect(state_root) as connection:
        starts = agents_capacity.refused_starts(connection, key)
    return [(start["at"], tool_arguments.start_command(start["arguments"])) for start in starts]


def forget_declined_starts(key: str, state_root: pathlib.Path | None = None) -> None:
    """空きを知らせた後に頼み直さなかった仕事は、始めないと決めたものとして外す。
    まだ知らせていない断りがあれば、どれも始められるのを待っているため残す。 pyfltr: allow-comment(判断の理由)
    """
    if refused(key, state_root) or not refused_starts(key, state_root):
        return
    with _locked(state_root):
        if not refused(key, state_root):
            with agents_db.connect(state_root) as connection:
                agents_capacity.forget_refused_starts(connection, key)
