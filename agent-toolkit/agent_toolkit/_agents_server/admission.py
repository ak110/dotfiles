"""マシン全体で作業中の委譲先の数を数え、上限に達した時の新しい起動を「満員」とすぐ断る。  pyfltr: allow-comment

同時数を役割や担当ごとに分けて定めると合計を止める主体がなく、CPUが飽和して全操作の応答が遅れた
（2026年11月15日の巡回で作業中のCodexセッションが39まで増え、hookの所要が6倍を超えた）。
このため起動経路そのものでエンジン・役割・起動ディレクトリを問わず合算する。

断るのは新しい担当の起動だけで、追送・再開・後任への交代・候補の切り替えは、動いている仕事を続けるため上限を見ずに始める。
起動を列に並べて待たせていた時は、列の先頭が全員を止める不具合が続き、仕上げの仕事が新しい調査の後ろに並んだ。
次に何を始めるかは、断られた側が選ぶ。空きは`atk agents wait`とスーパーバイザーが知らせる（`vacancy`）。

数えるのは、担当のDBと既存の状態ファイル（30秒周期のheartbeat付き）にある作業中の会話である。
数えることと担当の行を書くことを1つのロックの中で続けるため、同時に頼んでも上限を超えて始まらない。
子を持つ委譲元も自身が作業を続けていれば作業中に数えるが、次の会話は数えない。

- `atk agents wait`で子か空きを待っている委譲元。待つだけの親が枠を持つと、子や孫を起動できずに全体が止まる。
- 起動を頼んでいる会話自身。続けて待機へ入るためで、入らずに作業を続けると、1件につき最大1件だけ一時的に上限を超える。
- process-loopのオーケストレーター（`model_type`が`orchestrate`の会話）。担当の終了を取り込んで枠を空ける制御役が
  枠の空きを待つと全体が止まる（2026年12月7日に約80分）。1つのprocess-loopに1つなので、超過はその数に限る。

人数の上限とは別に、ホストの負荷が高い間は、process-loopの新しい作業だけを断る（`_load_block`）。
担当の使うCPUは仕事で大きく変わり、人数だけでは合計が決まらない。2026年12月23日には、上限を一時的に4xへ上げた後、
8コアのホストの負荷平均が40を超えたままになった。レビューや公開などの仕上げを負荷で止めると、
高い負荷が続くホストで仕上げが始まらない（2026年12月24日のeuryale）ため、負荷を積み上げる新しい作業だけを断る。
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
from collections.abc import Generator

from agent_toolkit._agents_server import session_errors, shared_layout
from agent_toolkit._atk import config_settings, status_resources
from agent_toolkit._common import agents_capacity, agents_db, delivery_class, file_lock, status_reader, storage_locations
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import ActionableError

CONFIG_KEY = "agents_concurrency"
LOAD_FACTOR = 1.5
"""process-loopの新しい作業を断り始める、1分の負荷平均と論理CPU数の比。  pyfltr: allow-comment"""
LOAD_RAMP_SECONDS = 60.0
"""始めたばかりの担当を負荷に足して数える時間。1分の負荷平均には、始めた担当の分がこの程度遅れて表れる。

足さないと、負荷が下がった時に多くの起動が一度に通り、また負荷が跳ね上がる。  pyfltr: allow-comment
"""
LOAD_INTERVAL_SECONDS = 180.0
"""負荷が高いままでも、新しい作業をこの間隔で1つずつ始める。担当のほかの仕事で負荷が高い時に、起動が永久に止まらない。

pyfltr: allow-comment
"""
CLAIM_SECONDS = 60.0
"""空きを知らせた会話が頼み直すまで、その1件分の空きをほかの会話へ知らせない時間。

一度に全員を起こすと、起きた親どうしが互いを作業中と数え、全員がまた断られ続けうる。  pyfltr: allow-comment
"""
_WORKING_STATUSES = frozenset({"starting", "running"})
EXEMPT_MODEL_TYPE = "orchestrate"
_WAIT_NEXT_ACTION = (
    "担当は作られていない。`atk agents wait`で空きを待ち（process-loopのオーケストレーターは待たずにturnを終えれば、"
    "空いた時に起こされる）、空いたら、その時に始めたい順に、断られるまで続けて頼む"
)
_LOAD_NEXT_ACTION = (
    "公開・統合・実行レビューなどの仕上げか`high`の仕事なら、`claude_quota_override`に理由を書いて、すぐ頼み直す。"
    f"それ以外の新しい作業なら、{_WAIT_NEXT_ACTION}"
)


def exempt(model_type: object) -> bool:
    return model_type == EXEMPT_MODEL_TYPE


class Full(ActionableError):
    """満員か負荷のため、担当を作らずに断った。頼み直せば始められる。  pyfltr: allow-comment"""

    def __init__(self, block: Block) -> None:
        super().__init__(
            f"満員のため、担当を起動していない: {block.reason}",
            next_action=_LOAD_NEXT_ACTION if block.load else _WAIT_NEXT_ACTION,
        )
        delivery_class.mark(self, delivery_class.RESENDABLE)
        session_errors.mark_start_not_created(self, session_errors.FULL_STAGE)


@dataclasses.dataclass(frozen=True)
class Block:
    """新しい担当を始められない理由。`load`はホストの負荷だけが理由の時に真。  pyfltr: allow-comment"""

    reason: str
    load: bool = False


def _wait_running(root_session_id: str, owner_status_file: str, state_root: pathlib.Path | None) -> bool:
    """書込主体の委譲元が`atk agents wait`で待っている最中かを、待機が保持する排他から返す。  pyfltr: allow-comment

    コマンド文字列や表示用の要約ではなく実際の待機の排他を使い、検索語・引用・要約の省略による誤判定を避ける。
    取得できた場合は待機が終わっているので直ちに解放する。取得は非ブロッキングで行い、待機中の側を待たせない。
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
    """論理CPU数に比例する上限を求める。CPU数を取得できない環境は1CPUとして扱う。"""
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
    起動のたびに設定ファイルの書換えを起こさないためである。  pyfltr: allow-comment
    """
    return resolve_limit(config_settings.raw_mutable_setting(CONFIG_KEY))


def gates_load() -> bool:
    """負荷で起動を断るホストか。測って決めたLinuxだけで働かせる。  pyfltr: allow-comment"""
    return sys.platform.startswith("linux")


def host_load() -> tuple[float, int] | None:
    """1分の負荷平均と論理CPU数を返す。負荷で断らないホストではNoneを返す。

    試験では、合否が実行するホストの負荷で変わらないよう読まない。  pyfltr: allow-comment
    """
    if not gates_load() or any(os.environ.get(name) for name in storage_locations.TEST_ENVS):
        return None
    return status_resources.load_pressure()


def _load_block(working: int, state_root: pathlib.Path | None, now: float) -> Block | None:
    # 負荷を下げられる担当がいなければ、断っても下がらない。  # pyfltr: allow-comment
    if working == 0 or (load := host_load()) is None:
        return None
    average, cores = load
    starts = agents_capacity.recent_starts(now - LOAD_INTERVAL_SECONDS, state_root)
    ramping = sum(now - started < LOAD_RAMP_SECONDS for started, _new_work in starts)
    if average + ramping < LOAD_FACTOR * cores or not any(new_work for _started, new_work in starts):
        return None
    return Block(
        f"ホストの負荷が高い（1分の負荷平均{average:.1f}、直近1分の起動{ramping}件、論理CPU {cores}の{LOAD_FACTOR}倍以上）",
        load=True,
    )


@dataclasses.dataclass(frozen=True)
class Asker:
    """新しい担当を頼む会話。知らせも数え方も、同じ`key`で見分ける。  pyfltr: allow-comment

    `key`は担当ならそのID、ほかは会話のID、オーケストレーターなら、交代の後の会話へも知らせられるようスーパーバイザーのIDとする。
    自分で頼み直すスーパーバイザー自身の起動は、知らせる相手がないためNoneとする。
    """

    key: str | None
    root: str = ""
    writer: str = ""
    """`atk agents wait`で待っているかを確かめる、待機の置き場所。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Observation:
    working_sessions: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()

    @property
    def working(self) -> int:
        return len(self.working_sessions)


def observe(state_root: pathlib.Path | None = None, *, excluding: str | None = None) -> Observation:
    """作業中の会話を返す。`excluding`は、数えない会話（起動を頼んでいる会話自身）。  pyfltr: allow-comment"""
    return _observe(state_root, _refusals(state_root), time.time(), excluding)


def _observe(
    state_root: pathlib.Path | None, refusals: dict[str, agents_capacity.Refusal], now: float, excluding: str | None
) -> Observation:
    sessions: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    only_waiting: set[object] = set()
    cutoff = status_reader.heartbeat_cutoff()
    for root_session_id in shared_layout.list_root_session_ids(state_root):
        snapshot = status_reader.load_root(root_session_id, state_root, cutoff=cutoff)
        sessions.update(snapshot.sessions)
        failures.extend(snapshot.failures)
        owners = {
            (str(value["owner_status_file"]), str(value["host_session_id"]))
            for value in snapshot.sessions.values()
            if isinstance(value.get("owner_status_file"), str) and isinstance(value.get("host_session_id"), str)
        }
        only_waiting.update(host for owner, host in owners if _wait_running(root_session_id, owner, state_root))
    for key, refusal in refusals.items():
        if refusal["claimed_at"] is None:
            if _wait_running(refusal["root"], refusal["writer"], state_root):
                only_waiting.add(key)
        elif now - refusal["claimed_at"] < CLAIM_SECONDS:
            # 空きを知らせた会話は、待機の排他を放す前から作業中に戻ったと数える。  # pyfltr: allow-comment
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
    return Observation(tuple(working), tuple(failures))


def _refusals(state_root: pathlib.Path | None) -> dict[str, agents_capacity.Refusal]:
    if not agents_db.exists(state_root):
        return {}
    with agents_db.connect(state_root) as connection:
        return agents_capacity.refusals(connection)


def _block(asker: str | None, *, new_work: bool, reserved: int, state_root: pathlib.Path | None) -> Block | None:
    """起動の判定と、空いたかの判定に使う唯一の規則。`reserved`は、ほかの会話へ知らせた空きの数。  pyfltr: allow-comment"""
    limit = configured_limit()
    if limit.value is None:
        return None
    now = time.time()
    working = _observe(state_root, _refusals(state_root), now, asker).working
    if working + reserved >= limit.value:
        return Block(f"作業中の担当が上限に達している（{working}件、{limit.source}）")
    return _load_block(working, state_root, now) if new_work else None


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
def seat(asker: Asker, *, model_type: str | None, new_work: bool, state_root: pathlib.Path | None = None) -> Generator[None]:
    """空きを確かめ、中で担当の行を書き終えるまで、ほかの起動に数えさせない。空きがなければ`Full`を送出する。

    `new_work`はprocess-loopの新しい作業で、ホストの負荷が高い間も断る。
    断る時は、空いたら知らせる相手を1行だけ残し、依頼の中身は残さない。  pyfltr: allow-comment
    """
    if exempt(model_type):
        yield
        return
    with _locked(state_root):
        block = _block(asker.key, new_work=new_work, reserved=0, state_root=state_root)
        if asker.key is not None:
            with agents_db.connect(state_root) as connection:
                _remember(connection, asker, refused=block is not None, new_work=new_work)
        if block is not None:
            raise Full(block)
        yield


def _remember(connection: sqlite3.Connection, asker: Asker, *, refused: bool, new_work: bool) -> None:
    assert asker.key is not None
    previous = agents_capacity.refusals(connection).get(asker.key)
    if not refused:
        # まだ空きを知らせていなければ、断られたほかの仕事が残るので消さない。  # pyfltr: allow-comment
        if previous is not None and previous["claimed_at"] is not None:
            agents_capacity.forget_refusal(connection, asker.key)
        return
    if previous is not None and previous["claimed_at"] is None:
        # 仕上げと新しい作業の両方を断られていれば、先に始められる仕上げの空きで知らせる。  # pyfltr: allow-comment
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
    """会話が満員で断られ、空きをまだ知らされていないか。  pyfltr: allow-comment"""
    return key is not None and (found := _refusals(state_root).get(key)) is not None and found["claimed_at"] is None


@contextlib.contextmanager
def vacancy(key: str, state_root: pathlib.Path | None = None) -> Generator[bool]:
    """断られた会話の頼み直しが通るかを渡し、真なら、中の知らせが終わった後に知らせた印を付ける。  pyfltr: allow-comment

    知らせる途中で止まれば印は付かず、次の確認がもう一度知らせる。
    """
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
        reserved = sum(
            other["claimed_at"] is not None and now - other["claimed_at"] < CLAIM_SECONDS for other in refusals.values()
        )
        block = _block(key, new_work=found["new_work"], reserved=reserved, state_root=state_root)
        yield block is None
        if block is None:
            with agents_db.connect(state_root) as connection:
                agents_capacity.remember_refusal(connection, key, {**found, "claimed_at": now})
