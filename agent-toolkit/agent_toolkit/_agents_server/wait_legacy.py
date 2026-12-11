"""旧版の`atk agents wait`が残した待機runと退避物を読むだけの互換層。  pyfltr: allow-comment

旧版は`wait-results/<書込主体>/<run_id>.json`に待機runを、同名のディレクトリに待ち行列から取り出した原本
（`results/`、`notices/`、移譲時の`handoff-results/`）を置いた。
更新途中は旧版の待機CLIが同じrunを読み書きし続けるため、新版はrun・退避物・旧版の受領記録を読むだけにする。
ロックを取らず、何も消さず、移さない。
案内前（`running`・`published`）のrunの退避物と、案内済み（`foreground-delivered`・`consumed`）のrunでも出力の行にないsessionの退避物、
`handoff-results/`の未受領（`received: false`）の結果を候補とする。
旧版は移譲済みの子の行を出力から除いて退避物を後任用に残したため、それらは案内されていない。
移譲に備えて残したrun（`retain_for_handoff`）は出力しただけでは受領済みとせず、
出力した会話の記録に受領の証拠がない結果と通知を候補とする（`wait_legacy_receipt`）。
通知は`notices/`の直下と、旧版が別のrootから回収した`notices/<元root>/`の両方を読む。
読むrunは、待機の経路のrunと、所有表で受け取る子の待ち行列の経路のrun、旧版の列が示す退避先のrunに限る。
候補のうち案内の記録に鍵のないものを待機が案内し、鍵を新版の記録にだけ書く。
旧版の待機が同じ結果を同時に案内する重複は、at-least-onceの契約の内側として許す。
読めないファイルと書きかけのファイルは候補に加えず、次の確認で読み直す。
案内済みのrunの行は、本文の受領と進捗の受領の証拠を引き継ぐため、runの所在を添えて案内の記録へ写す。
写したrunには鍵（`legacy-run:<書込主体>/<run>`）を置き、以後はrunを読まずに除く。
旧版の証拠はrunのパスを参照し、`journal_reference`がそれを記録の行へ読み替え、写していなければその場で写す。
旧版が同じ表を読み書きする間は所有表の`wait_stashes`列を残し、新版の移譲も旧版の後任が辿れる退避先を書く（`pending_stashes`）。
移譲だけは、旧版の待機の退避と直列にするため、退避先の列挙から所有の確定まで前任の待機ロックを持つ（`predecessor_wait_lock`）。
旧形式のファイル・列・本モジュールは、すべての利用環境が新版になった後の版で消す。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import pathlib
import sqlite3
import time
from collections.abc import AsyncGenerator, Iterable
from typing import Any

from agent_toolkit._agents_server import delegation_ownership, retained_results, shared_layout, wait_journal
from agent_toolkit._common import file_lock, json_lines, state_paths
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._agents_server import notice_inbox, shared_sweep, wait_legacy_receipt, wait_status
lazy from agent_toolkit._agents_server.file_operations import run_file_operation

_DELIVERED = frozenset({"foreground-delivered", "consumed"})
_LEGACY_RUN_KEY = "legacy_run"


@dataclasses.dataclass(frozen=True)
class Route:
    """待機の経路（rootと書込主体）と、所有表で子を受け取る会話。  pyfltr: allow-comment"""

    root: str
    writer: str
    recipient: str | None


@dataclasses.dataclass(frozen=True)
class Item:
    """旧版の退避物にある未案内の終了か通知の1件。  pyfltr: allow-comment

    移譲された子（`transfer`あり）は移譲先の会話が、それ以外はrunの`(root, 書込主体)`が受け取る。
    案内の鍵は、待ち行列の経路と同じroot（移譲された子は移譲前のroot）の記録に置く。
    """

    session_id: str
    run_root: str
    run_writer: str
    transfer: delegation_ownership.Transfer | None
    key: str
    result: dict[str, Any] | None = None
    notice: notice_inbox.PendingNotice | None = None

    @property
    def journal_root(self) -> str:
        return self.transfer.source_root if self.transfer is not None else self.run_root

    def addressed_to(self, root: str, writer: str, recipient: str | None) -> bool:
        if self.transfer is not None:
            return self.transfer.owner == recipient
        return (self.run_root, self.run_writer) == (root, writer)


def unannounced(route: Route, state_root: pathlib.Path | None = None) -> list[Item]:
    """待機の経路から辿れる旧版の退避物のうち、案内の記録に鍵のない終了と通知を返す。  pyfltr: allow-comment"""
    return _scan(_reachable(route, state_root), state_root)[0]


def retains(root: str, state_root: pathlib.Path | None = None) -> bool:
    """rootの旧版の退避物に未案内が残るか、読めずに判定できないか。期限掃引はどちらでもrootを残す。  pyfltr: allow-comment"""
    paths, listed = _runs(state_root, root, "*")
    items, complete = _scan(paths, state_root)
    return bool(items) or not (listed and complete)


def _scan(run_paths: Iterable[pathlib.Path], state_root: pathlib.Path | None) -> tuple[list[Item], bool]:
    """runの候補から鍵のないものを返す。第2要素はすべてのファイルを読めたか。  pyfltr: allow-comment"""
    snapshots: dict[str, wait_journal.Snapshot] = {}
    transfers: dict[str, delegation_ownership.Transfer | None] = {}
    items: dict[tuple[str, str], Item] = {}
    complete = True
    for run_path in run_paths:
        root, writer = run_path.parent.parent.parent.name, run_path.parent.name
        found, read = _candidates(run_path, state_root)
        complete &= read
        for session_id, result, notice in found:
            if session_id not in transfers:
                transfers[session_id] = delegation_ownership.lookup(session_id, state_root)
            if result is not None:
                key = wait_journal.end_key(session_id, retained_results.result_end(result))
            else:
                assert notice is not None
                key = wait_status.notice_key(session_id, notice_inbox.wait_notice(notice))
            item = Item(session_id, root, writer, transfers[session_id], key, result, notice)
            if item.journal_root not in snapshots:
                snapshots[item.journal_root] = wait_journal.read(wait_journal.journal_path(item.journal_root, state_root))
            if key not in snapshots[item.journal_root]:
                items.setdefault((item.journal_root, key), item)
    return list(items.values()), complete


def record_delivered(route: Route, state_root: pathlib.Path | None = None, *, deadline: float | None = None) -> None:
    """待機の経路から辿れる案内済みのrunの行を、runの所在を添えて案内の記録へ写す。  pyfltr: allow-comment

    写し済みのrunはrunごとの鍵で読まずに除き、rootごとに記録を1回読んで1回だけ書く。
    記録のロックを期限までに取れないrootは次の待機で写す。
    """
    _copy(_reachable(route, state_root), state_root, deadline)


def _copy(run_paths: Iterable[pathlib.Path], state_root: pathlib.Path | None, deadline: float | None) -> None:
    snapshots: dict[str, wait_journal.Snapshot] = {}
    pending: dict[tuple[str, str], list[tuple[list[str], dict[str, Any]]]] = {}
    for run_path in run_paths:
        root, writer = run_path.parent.parent.parent.name, run_path.parent.name
        marker = _marker(run_path)
        if root not in snapshots:
            snapshots[root] = wait_journal.read(wait_journal.journal_path(root, state_root))
        if "legacy-run:" + marker in snapshots[root]:
            continue
        try:
            run = _load(run_path)
        except _Unreadable:
            continue
        if not isinstance(run, dict) or run.get("status") not in _DELIVERED:
            continue
        items = [
            (["legacy-run:" + marker + ":" + row["session_id"]], _receipt_row(row, run, marker)) for row in _output_rows(run)
        ] or [([], {_LEGACY_RUN_KEY: marker})]
        items[0][0].append("legacy-run:" + marker)
        # 旧版の宛先は書込主体の名前が示す会話（`root.json`はroot自身）である。  # pyfltr: allow-comment
        recipient = root if writer == "root.json" else writer.removesuffix(".json")
        pending.setdefault((root, recipient), []).extend(items)
    for (root, recipient), items in pending.items():
        try:
            wait_journal.record(root, items, recipient=recipient, state_root=state_root, deadline=deadline)
        except OSError as error:
            _LOG.info("legacy_wait_receipts_deferred root=%s error=%s", root, error)


PREDECESSOR_WAIT_LOCK_SECONDS = 2.0
"""移譲が前任の待機ロックを待つ上限。待機は長く続きうるため、待ち続けずに再実行を求める。  pyfltr: allow-comment"""


@contextlib.asynccontextmanager
async def predecessor_wait_lock(route: tuple[str, str], state_root: pathlib.Path) -> AsyncGenerator[None]:
    """前任の待機の経路の待機ロックを取り、退避先の列挙から所有の確定までを旧版の待機と直列にする。  pyfltr: allow-comment

    旧版の待機はこのロックを持つ間に所有を確かめてから結果を退避するため、ロックの外で列挙すると、
    列挙の後に退避した待機runが旧版の後任の一覧から漏れる。期限までに取れなければ確定せず再実行を求める。
    """
    root, writer = route
    path = shared_layout.status_directory(root, state_root) / "wait-locks" / f"{writer}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        acquired = False

        def remember(_result: None) -> None:
            nonlocal acquired
            acquired = True

        try:
            try:
                await run_file_operation(
                    file_lock.acquire_until,
                    handle,
                    time.monotonic() + PREDECESSOR_WAIT_LOCK_SECONDS,
                    target=str(path),
                    on_success=remember,
                )
            except OSError as error:
                raise ActionableError(
                    f"前任の待機（{root}/{writer}）が続いているため、移譲を確定していません",
                    next_action="前任の`atk agents wait`が終わってから、同じ移譲を再実行する",
                ) from error
            yield
        finally:
            if acquired:
                file_lock.release_lock(handle)


def pending_stashes(
    route: tuple[str, str], session_id: str, state_root: pathlib.Path | None
) -> tuple[tuple[str, str, str], ...]:
    """移譲する子について、前任の待機の経路にある旧版の退避先を、旧版の列の形で返す。  pyfltr: allow-comment

    旧版の後任はこの列にあるrunからしか退避物を探さないため、子の退避物があるrunと、
    これから退避しうる案内前（`running`・`published`）か読めないrunをすべて含める。受領の判定は旧版の後任が行う。
    runの一覧を列挙できなければ不完全な一覧で移譲を確定しないよう`OSError`を送出し、退避物を列挙できないrunは含める。
    """
    root, writer = route
    run_paths, listed = _runs(state_root, root, writer)
    if not listed:
        raise OSError(f"前任の待機runを列挙できません: {_directory(state_root, root) / 'wait-results' / writer}")
    found = []
    for run_path in run_paths:
        stash = run_path.with_suffix("")
        if not shared_layout.valid_session_id(run_path.stem):
            continue
        try:
            stashed = any(_stashed_session(path, stash) == session_id for path in shared_sweep.files_under(stash))
        except OSError:
            stashed = True
        try:
            run = _load(run_path)
            waiting = not isinstance(run, dict) or run.get("status") not in _DELIVERED
        except _Unreadable:
            waiting = True
        if stashed or waiting:
            found.append((root, writer, run_path.stem))
    return tuple(found)


def _stashed_session(path: pathlib.Path, stash: pathlib.Path) -> str | None:
    """旧版が退避物を置く配置のファイルなら、そのsession。  pyfltr: allow-comment"""
    kind = path.relative_to(stash).parts[0]
    return path.name.partition(".")[0] if path.suffix == ".json" and _placed(path, stash, kind) else None


def _receipt_row(row: dict[str, Any], run: dict[str, Any], marker: str) -> dict[str, Any]:
    session_id = row["session_id"]
    recorded: dict[str, Any] = {"session_id": session_id, _LEGACY_RUN_KEY: marker}
    for key in ("status", "agent_message_path", wait_journal.SAVED_BODY_RECEIPT_KEY):
        if key in row:
            recorded[key] = row[key]
    turns = run.get("result_turns")
    turn = (turns if isinstance(turns, dict) else {}).get(session_id, row.get("turn_seq"))
    if isinstance(turn, int):
        recorded["turn_seq"] = turn
    names = sorted(
        {
            name
            for notice in row.get("notices") or ()
            if isinstance(notice, dict) and isinstance(notice.get("body"), str)
            for name in wait_journal.assignment_wis(wait_journal.assignment_notice_body(session_id, notice["body"]))
        }
    )
    if names:
        recorded[wait_journal.NOTICE_WIS_KEY] = names
    return recorded


STASH_COLUMN = "wait_stashes TEXT NOT NULL DEFAULT '[]'"
"""旧版が移譲先へ退避物の所在を渡した列。新版は読まず、挿入時に空の一覧を書く。  pyfltr: allow-comment

更新途中の旧版（更新前から動く待機CLIを含む）は同じ表を`SELECT *`の6列で読み、6つの値で挿入するため、列を残す。
"""


def keep_stash_column(connection: sqlite3.Connection) -> None:
    """旧版の列を消した版が作った表へ列を戻す。  pyfltr: allow-comment"""
    if "wait_stashes" not in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}:
        connection.execute(f"ALTER TABLE ownership ADD COLUMN {STASH_COLUMN}")


def journal_reference(value: object, session_id: str) -> tuple[pathlib.Path, int] | None:
    """旧版の証拠が指す待機runのパスを、写した案内の記録の行（記録のパスと`seq`）へ読み替える。  pyfltr: allow-comment

    待機が辿らない経路のrunでまだ写していなければ、その場で写してから読み替える。
    """
    if not isinstance(value, str):
        return None
    run_path = pathlib.Path(value)
    if (
        not run_path.is_absolute()
        or run_path.suffix != ".json"
        or len(run_path.parents) < 5
        or run_path.parent.parent.name != "wait-results"
        or run_path.parents[3].name != "agents-server"
    ):
        return None
    journal = run_path.parent.parent.parent / wait_journal.DIRECTORY_NAME / wait_journal.FILE_NAME
    marker = _marker(run_path)
    for attempt in range(2):
        for entry in wait_journal.entries(journal):
            if entry["row"].get(_LEGACY_RUN_KEY) == marker and entry["row"].get("session_id") == session_id:
                return journal, entry["seq"]
        if attempt == 0:
            _copy([run_path], run_path.parents[4], time.monotonic() + _REFERENCE_LOCK_SECONDS)
    return None


_REFERENCE_LOCK_SECONDS = 2.0


def _marker(run_path: pathlib.Path) -> str:
    return f"{run_path.parent.name}/{run_path.name}"


def _reachable(route: Route, state_root: pathlib.Path | None) -> list[pathlib.Path]:
    """待機の経路のrunと、所有表で受け取る子の待ち行列の経路のrunと、旧版の列が示す退避先のrun。  pyfltr: allow-comment"""
    routes = {(route.root, route.writer)}
    pinned: set[tuple[str, str, str]] = set()
    if route.recipient is not None:
        for source, stashes in delegation_ownership.legacy_stashes(route.recipient, state_root).values():
            routes.add(source)
            pinned.update(stashes)
    paths = {path for root, writer in routes for path in _runs(state_root, root, writer)[0]}
    paths.update(
        _directory(state_root, root) / "wait-results" / writer / f"{run_id}.json"
        for root, writer, run_id in pinned
        if shared_layout.valid_session_id(root) and writer.endswith(".json") and "/" not in writer + run_id
    )
    return sorted(paths)


def _directory(state_root: pathlib.Path | None, root: str) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "agents-server" / root


def _runs(state_root: pathlib.Path | None, root: str, writer: str) -> tuple[list[pathlib.Path], bool]:
    """経路（`writer`が`*`ならrootのすべての書込主体）のrun。第2要素は一覧を読めたか。  pyfltr: allow-comment"""
    if not shared_layout.valid_session_id(root):
        return [], True
    base = _directory(state_root, root) / "wait-results"
    try:
        writers = [base / writer] if writer != "*" else [path for path in _entries(base) if path.is_dir()]
        paths = [path for directory in writers for path in _entries(directory) if path.suffix == ".json"]
    except OSError:
        return [], False
    return sorted(path for path in paths if path.name != "current.json"), True


def _entries(directory: pathlib.Path) -> list[pathlib.Path]:
    """直下の項目。不在は空とし、列挙の失敗は`OSError`で返す（`glob`は空の結果にする）。  pyfltr: allow-comment"""
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return []
    with entries:
        return [pathlib.Path(entry.path) for entry in entries]


type _Candidate = tuple[str, dict[str, Any] | None, notice_inbox.PendingNotice | None]
_CACHE: dict[pathlib.Path, tuple[tuple[Any, ...], tuple[_Candidate, ...]]] = {}
"""runごとの候補。runと退避物の更新時刻と大きさが変わらない間は読み直さない。  pyfltr: allow-comment"""


def _candidates(run_path: pathlib.Path, state_root: pathlib.Path | None) -> tuple[tuple[_Candidate, ...], bool]:
    """runの候補と、すべてのファイルを読めたか。消えたrunは候補なしで読めたものとする。  pyfltr: allow-comment"""
    stash = run_path.with_suffix("")
    try:
        stamp = _stamp(run_path, stash)
    except FileNotFoundError:
        return (), not run_path.exists()
    except OSError:
        return (), False
    cached = _CACHE.get(run_path)
    if cached is not None and cached[0] == stamp:
        return cached[1], True
    found, complete = _read_candidates(run_path, stash, state_root)
    if complete:
        _CACHE[run_path] = (stamp, found)
    return found, complete


def _stamp(run_path: pathlib.Path, stash: pathlib.Path) -> tuple[Any, ...]:
    paths = [run_path, *shared_sweep.files_under(stash)]
    return tuple(sorted((str(path), (stat := path.stat()).st_mtime_ns, stat.st_size) for path in paths))


def _read_candidates(
    run_path: pathlib.Path, stash: pathlib.Path, state_root: pathlib.Path | None
) -> tuple[tuple[_Candidate, ...], bool]:
    """runと退避物から候補を読む。  pyfltr: allow-comment

    読めないファイルを候補に加えなかった場合は第2要素を偽にし、次の確認で読み直す。
    出力した行のsessionは、移譲に備えたrunなら受領の証拠のない結果と通知だけを、それ以外は何も候補にしない。
    """
    try:
        run = _load(run_path)
    except _Unreadable as error:
        _LOG.info("legacy_wait_run_skipped %s", error)
        return (), False
    if not isinstance(run, dict):
        return (), False
    rows = _output_rows(run)
    announced = {row["session_id"] for row in rows}
    retained = run.get("retain_for_handoff") is True
    receipts = wait_legacy_receipt.receipts(run_path, rows, state_root) if retained and rows else {}
    try:
        paths = sorted(path for path in shared_sweep.files_under(stash) if path.suffix == ".json")
    except OSError as error:
        _LOG.info("legacy_wait_stash_skipped %s", error)
        return (), False
    found: list[_Candidate] = []
    complete = True
    for path in paths:
        kind = path.relative_to(stash).parts[0]
        session_id = path.name.partition(".")[0]
        if not shared_layout.valid_session_id(session_id) or not _placed(path, stash, kind):
            continue
        if session_id in announced and not retained:
            continue
        receipt = receipts.get(session_id, wait_legacy_receipt.Receipt()) if session_id in announced else None
        try:
            payload = _load(path)
            if kind == "results":
                if receipt is None or not receipt.result:
                    found.append((session_id, _result(path, payload), None))
            elif kind == "handoff-results":
                received = receipt is not None and receipt.result
                found.extend((session_id, result, None) for result in _unreceived(path, payload, latest_received=received))
            elif kind == "notices" and (receipt is None or not receipt.contains_notice(path)):
                found.append((session_id, None, _notice(path, session_id, payload)))
        except _Unreadable as error:
            _LOG.info("legacy_wait_file_skipped %s", error)
            complete = False
    return tuple(found), complete


def _placed(path: pathlib.Path, stash: pathlib.Path, kind: str) -> bool:
    """旧版が書く配置か。通知は直下と、別のrootから回収した`notices/<元root>/`の2通り。  pyfltr: allow-comment"""
    if path.parent == stash / kind:
        return kind in {"results", "handoff-results", "notices"}
    return kind == "notices" and path.parent.parent == stash / kind and shared_layout.valid_session_id(path.parent.name)


def _result(path: pathlib.Path, payload: object) -> dict[str, Any]:
    """待ち行列が読める結果（`status`が文字列の辞書）かを確かめる。  pyfltr: allow-comment"""
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        raise _Unreadable(f"{path}: 結果の形式ではない（statusが文字列の辞書でない）")
    return payload


def _unreceived(path: pathlib.Path, snapshot: object, *, latest_received: bool) -> list[dict[str, Any]]:
    """旧版の移譲の退避（`{鍵: {payload, received, received_by?}}`）の未受領の結果を返す。  pyfltr: allow-comment

    `latest_received`は出力した会話が受け取った証拠で、旧版と同じく終了の最も新しい項目を受領済みとする。
    """
    if not isinstance(snapshot, dict) or not snapshot:
        raise _Unreadable(f"{path}: 移譲の退避の形式ではない（空でない辞書でない）")
    for key, entry in snapshot.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("payload"), dict)
            or not isinstance(entry.get("received"), bool)
            or ("received_by" in entry and not isinstance(entry["received_by"], str))
        ):
            raise _Unreadable(f"{path}: 移譲の退避の項目{key}の形式を解釈できない")
    latest = (
        max(snapshot, key=lambda key: retained_results.result_end(snapshot[key]["payload"]) or (-1, ""))
        if latest_received
        else None
    )
    return [_result(path, entry["payload"]) for key, entry in snapshot.items() if not entry["received"] and key != latest]


def _notice(path: pathlib.Path, session_id: str, payload: object) -> notice_inbox.PendingNotice:
    if (
        isinstance(payload, dict)
        and payload.get("version") == 1
        and payload.get("session_id") == session_id
        and isinstance(payload.get("sent_at"), str)
        and isinstance(payload.get("body"), str)
    ):
        return notice_inbox.PendingNotice(path, payload["sent_at"], payload["body"])
    raise _Unreadable(f"{path}: 通知の形式ではない")


def _output_rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    """旧版が前景へ出力した行（本文を除いたJSON Lines）のうち、sessionの行を返す。  pyfltr: allow-comment"""
    output = run.get("output")
    if run.get("status") not in _DELIVERED or run.get("stream", "stdout") != "stdout" or not isinstance(output, str):
        return []
    rows = []
    for line in json_lines.split_lines(output):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and shared_layout.valid_session_id(row.get("session_id") or ""):
            rows.append(row)
    return rows


class _Unreadable(Exception):
    """在るのに読めない、書きかけ、または解釈できない。次の確認で読み直す。  pyfltr: allow-comment"""


def _load(path: pathlib.Path) -> object:
    """JSONを読む。読めないか解釈できなければ`_Unreadable`を送出する。  pyfltr: allow-comment"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise _Unreadable(f"{path}: {error}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise _Unreadable(f"{path}: {error}") from error


_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
