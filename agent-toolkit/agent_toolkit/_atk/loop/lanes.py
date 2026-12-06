"""レーンの作用（WIの着手、所有登録の作成、担当の起動・送信・停止、片付け）の実行と、再起動時の照会。  pyfltr: allow-comment

どの作用も既存の公開CLI（`atk wi`、`atk lane`、`atk agents`）を子プロセスで呼ぶ。
呼出元の会話にはスケジューラーの会話ID（`scheduler_id`）を渡すので、レーンの所有登録・担当のagents_serverのルート・
WIのリースの所有者は同じ会話になる。担当へは`atk lane report`で相の区切りを報告するよう起動時に指示する。
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import typing
from typing import Any

import yaml

from agent_toolkit._atk import config_settings, lane_records
from agent_toolkit._atk.loop import children, lane_rules, launches, observe, sessions
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_HOLD, WI_STATE_REJECTED
from agent_toolkit._git import command as git_command

Outcome = tuple[typing.Literal["ok", "failed", "gone", "unconfirmed", "refused", "pending", "retained"], str]
_DIRECT_VERBS = ("実装開始", "統合許可")
# 送信先が受理した（またはその配送IDを受理済みと答えた）配送の種類。これ以外は未配送として再試行する。  # pyfltr: allow-comment
_DELIVERED = frozenset({"reply_started", "steered", "reply_duplicate"})
# 子の上限。どれも周期の外の仕事（`jobs.Jobs`）で動くので、1レーンの待ちは他のレーンと周期を止めない。  # pyfltr: allow-comment
_SEND_SECONDS = 120
_WI_SECONDS = 300
_LANE_SECONDS = 900


def lane_directory(lane_id: str) -> pathlib.Path:
    return loop_store.root() / "lanes" / lane_id


def repository(repo_id: str) -> config_settings.ConfiguredRepository:
    for item in config_settings.resolve_configured_repositories():
        if item.repo_id == repo_id:
            return item
    raise ValueError(f"巡回の対象に登録されたリポジトリではない: {repo_id}")


def default_worktree(state: m.LoopState) -> pathlib.Path | None:
    try:
        repositories = config_settings.resolve_configured_repositories()
    except OSError, ValueError:
        return None
    return repositories[0].worktree if repositories else None


def read_record(lane: m.Lane) -> dict[str, Any]:
    if lane.record_path is None:
        raise ValueError(f"{lane.lane_id}の所有登録がまだ無い")
    value = json.loads(pathlib.Path(lane.record_path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"所有登録の形が誤り: {lane.record_path}")
    return value


def execute(op: m.LaneOp, state: m.LoopState) -> m.LaneOpFinished:
    """レーンの操作を1つ実行する。実物と照合して動くので、途中で止まった後の再実行も同じ結果になる。  pyfltr: allow-comment

    準備を終えた資源（所有登録）を記録していないレーンでは、操作の後にあった所有登録を結果に添える。作成の結果を
    記録する前にレーンが打ち切られたり統括が止まったりしても、回収がその番号を予約し、次のレーンが同じ登録を引き取らない。
    """
    lane = state.lanes.get(op.lane_id)
    if lane is None or (op.lane_uid, op.generation) != (lane.uid, lane.generation):
        return lane_rules.finished(op, "failed", "操作を決めた後にレーンが回収されたか相が変わったため実行しない")
    session = state.scheduler_id
    try:
        outcome, detail = _execute(op, lane, session)
        resources = _registered(lane, session) if lane.resources is None or not lane.resources.ready else None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return lane_rules.finished(op, "failed", f"{type(error).__name__}: {error}")
    return lane_rules.finished(op, outcome, detail, resources=resources)


def _execute(op: m.LaneOp, lane: m.Lane, session: str) -> Outcome:
    if isinstance(op, m.AcquireLease):
        return _lease(op, session)
    if isinstance(op, m.CreateLane):
        return _create(lane, session)
    if isinstance(op, m.StartWorker):
        return _start(lane, op, session)
    if isinstance(op, m.SendToLane):
        return _send(lane, op, session)
    if isinstance(op, m.StopWorker):
        return _stop(lane, session)
    return _finish(lane, op, session)


def _held(session: str) -> set[str]:
    return {row.file for row in observe.read_queue().processing() if row.owner == session}


def _lease(op: m.AcquireLease, session: str) -> Outcome:
    missing = [name for name in op.wis if name not in _held(session)]
    if not missing:
        return "ok", "リースを取得済み"
    result = children.atk(["wi", "start-processing", *missing], session_id=session, timeout=_WI_SECONDS)
    return ("ok" if result.returncode == 0 else "failed"), children.tail(result, 300)


def _registered(lane: m.Lane, session: str) -> m.LaneResources | None:
    """このレーンの番号の所有登録。番号は登録が消えるまで予約するので、あればこのレーンの登録である。  pyfltr: allow-comment"""
    existing = lane_records.session_directory(session) / f"{lane.lane_id}.json"
    if not existing.exists():
        return None
    record = json.loads(existing.read_text(encoding="utf-8"))
    return m.LaneResources(
        record_path=str(existing),
        repo_path=str(repository(lane.repo).worktree),
        worktree=str(record["worktree"]),
        branch=str(record["branch"]),
        ready=record.get("ready") is True,
    )


def _create(lane: m.Lane, session: str) -> Outcome:
    """所有登録と作業ツリーを作る。作った登録は`execute`が結果に添える。  pyfltr: allow-comment

    準備を終えていない登録は、同じ番号の`atk lane create`で準備を再開する（登録は準備の前に保存される）。
    """
    registered = _registered(lane, session)
    if registered is not None and registered.ready:
        return "ok", "作成済みの所有登録を引き取った"
    target = repository(lane.repo)
    branch = target.branch or target.default_branch or _current_branch(target.worktree)
    directory = lane_directory(lane.lane_id)
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    selection = directory / "selection.yaml"
    document = {
        "選定": [{"WI": name, "レーン": lane.lane_id, "鮮度": {}} for name in lane.wis],
        "レーン上限の候補数": 99,
        "レーン順序": [{"レーン": lane.lane_id, "統合状態": "未統合"}],
    }
    selection.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    args = ["lane", "create", "--repo", str(target.worktree), "--base-branch", branch, "--lane", lane.lane_id]
    result = children.atk(
        [*args, "--selection-file", str(selection), "--session-id", session], session_id=session, timeout=_LANE_SECONDS
    )
    if result.returncode != 0:
        return "failed", children.tail(result)
    return "ok", f"所有登録を作った: {children.json_output(result)['record_path']}"


def _current_branch(worktree: pathlib.Path) -> str:
    return git_command.run(
        ["symbolic-ref", "--short", "HEAD"], worktree, capture_output=True, text=True, check=True
    ).stdout.strip()


def launch_key(lane: m.Lane) -> str:
    """新しい担当の起動の鍵。起動の結果を記録するまで同じ値で、要求IDを通して同じ記録を指す。  pyfltr: allow-comment"""
    return f"lane:{lane.uid}:start:{lane.launches}"


def _start(lane: m.Lane, op: m.StartWorker, session: str) -> Outcome:
    children.ensure_service(session)
    directory = lane_directory(lane.lane_id)
    if op.handoff_from:
        found = launches.handoff(session, op.handoff_from, directory)
        if found.state != "failed":
            return _launched(found)
        # 引き継げない（前任の消失か後任の起動の失敗）。作業ツリーを残して新しい担当を起動する。  # pyfltr: allow-comment
    return _launched(launches.ensure(session, launch_key(lane), lambda: _fresh(lane), directory))


def _launched(found: launches.Launch) -> Outcome:
    if found.state == "started" and found.session_id:
        return "ok", found.session_id
    if found.state == "failed":
        return "refused", f"担当を起動できない（要求ID {found.request_id}）: {found.detail}"
    if found.state == "pending":
        return "pending", f"担当の起動を受け付けた（要求ID {found.request_id}）。次の周期で同じ記録を照会する"
    return (
        "unconfirmed",
        f"担当の起動が確定しない（要求ID {found.request_id}、{found.state}）。別の担当は起動せず、同じ要求の記録を照会する",
    )


def _fresh(lane: m.Lane) -> dict[str, Any]:
    record = read_record(lane)
    directory = lane_directory(lane.lane_id)
    contract = directory / "work-contract.md"
    contract.write_text(_contract(lane), encoding="utf-8")
    return {
        "cwd": record["worktree"],
        "subagent_md_path": "exec",
        "whole_contract_path": str(contract),
        "extra_params": {
            "担当種別": "レーン担当",
            "書込担当一覧": "[]",
            "所有登録": record["record_path"],
            "統合先worktree": record["repo"],
            "統合先branch": record["base_branch"],
            "選定結果の出力先ファイル": record["selection_file"],
            "レーン識別子": lane.lane_id,
            "環境構築": "レーン担当が実行",
            "固有指示": instruction(lane.lane_id, record["record_path"]),
        },
    }


def _send(lane: m.Lane, op: m.SendToLane, session: str) -> Outcome:
    if lane.session_id is None or lane.session_ended:
        return "gone", "担当がいない"
    order = op.order
    arguments: dict[str, Any] = {"session_id": lane.session_id, "delivery_id": order.delivery_id}
    if order.verb in _DIRECT_VERBS:
        arguments["instruction"] = order.verb
        if order.approved_head:
            arguments["supplement"] = (
                f"承認HEAD: {order.approved_head}。`atk lane integrate`の--reviewed-headにこのHEADを渡し、これ以外を統合しない"
            )
    else:
        arguments["prompt"] = f"{order.verb}: {order.text}"
    result = children.atk(
        ["agents", "send-message", "--arguments", json.dumps(arguments, ensure_ascii=False)],
        session_id=session,
        timeout=_SEND_SECONDS,
    )
    if result.returncode != 0:
        detail = children.tail(result)
        return ("gone" if sessions.UNKNOWN in detail else "failed"), detail
    delivery = children.json_output(result).get("delivery")
    detail = f"delivery={delivery}、配送ID {order.delivery_id}"
    if delivery in _DELIVERED:
        return "ok", f"配送した（{detail}）"
    if delivery == "reply_ambiguous":
        return "unconfirmed", f"配送の結果が不明（{detail}）。同じIDの再送は保留する"
    if delivery == "reply_handoff_required":
        return "gone", f"担当は続行できない（{detail}）。後任を起動する"
    return "failed", f"未配送（{detail}）: {children.tail(result, 300)}"


def _stop(lane: m.Lane, session: str) -> Outcome:
    """記録した担当と、記録の前に起動された担当を止め、終了か消失を確かめてから成功を返す。  pyfltr: allow-comment

    起動中の記録があれば止めずにpendingを返し、次の周期で照会し直す。成否不明で後任の候補も無い記録は、
    担当の不在を確かめられないのでunconfirmedを返す（WIを返さず上申する）。
    停止を求めた後も動いている担当はfailedを返し、次の周期で止め直す。killが担当の終了を待つ間も、
    この操作はレーンの仕事の中にあるので、統括の周期と他のレーンは止まらない。
    """
    children.ensure_service(session)
    workers, pending, unknown = _workers(lane, session)
    if pending:
        return "pending", f"起動中の担当がいる（要求ID {'、'.join(pending)}）。起動の確定を待ってから止める"
    if unknown:
        return (
            "unconfirmed",
            f"起動の成否が不明で担当を特定できない（要求ID {'、'.join(unknown)}）。"
            "担当の不在を確かめられないためWIを返さない。`atk agents list`で担当を確かめて止めてから回収を再開する",
        )
    stopped = []
    for worker in workers:
        target = json.dumps({"session_id": worker})
        killed = children.atk(["agents", "kill", "--arguments", target], session_id=session, timeout=children.KILL_SECONDS)
        if (status := sessions.status(worker, session)) not in sessions.ENDED:
            return "failed", f"担当{worker}が止まっていない（{status}）: kill {children.tail(killed, 200)}"
        # 終了済みの会話の破棄は一覧の整理で、失敗しても担当は動かない。  # pyfltr: allow-comment
        children.atk(["agents", "stop", "--arguments", target], session_id=session, timeout=_SEND_SECONDS)
        stopped.append(f"{worker}（{status or '消失'}）")
    return "ok", f"担当の終了を確かめた: {'、'.join(stopped) or 'なし'}"


def _workers(lane: m.Lane, session: str) -> tuple[list[str], list[str], list[str]]:
    """止める担当と、起動中・成否不明の要求ID。  pyfltr: allow-comment

    担当は記録した担当、その後任の引き継ぎの記録、記録前の新規起動の記録から集める。
    成否不明（unknown）でも、引き継ぎの記録が後任の候補を持てばその担当を止める対象にする。
    """
    workers = [lane.session_id] if lane.session_id else []
    records = [launches.status(session, launch_key(lane))]
    if lane.session_id:
        records.append(launches.handoff_status(session, lane.session_id))
    pending, unknown = [], []
    for record in records:
        found = record.session_id if record.state == "started" else record.candidate
        if record.state == "pending":
            pending.append(record.request_id)
        elif found is not None:
            if found not in workers:
                workers.append(found)
        elif record.state == "unknown":
            unknown.append(record.request_id)
    return workers, pending, unknown


def _finish(lane: m.Lane, op: m.FinishLane, session: str) -> Outcome:
    if op.outcome == "adopted":
        return _delete(lane, session)
    # WIごとにキューの実物と照合し、このスケジューラーがまだ持つものだけを返す。  # pyfltr: allow-comment
    held = sorted(name for name in lane.wis if name in _held(session))
    returned = children.atk(["wi", "return-to-inbox", *held], session_id=session, timeout=_WI_SECONDS) if held else None
    queue = observe.read_queue()
    rows = {row.file: row for row in queue.rows}
    # キューに無いWIは、担当が統合とともに処置した（採用・却下・保留）かをWIの状態で確かめる。  # pyfltr: allow-comment
    settled = observe.settled_states({name for name in lane.wis if name not in rows})
    found: dict[str, list[str]] = {}
    for name in lane.wis:
        found.setdefault(_disposition(rows.get(name), settled.get(name), session), []).append(name)
    if found.keys() - _DISPOSED:
        problems = "、".join(queue.problems)[:200]
        tail = children.tail(returned, 200) if returned is not None else ""
        listed = "、".join(f"{kind}: {names}" for kind, names in found.items())
        return "failed", f"WIの処置先を確かめられない（{listed}。{problems}）: {tail}"
    where = "、".join(f"{_SAID.get(kind, kind)}: {names}" for kind, names in found.items())
    return "ok", f"WIの所在を確かめた（{where}）。成果を残すため作業ツリーとbranchは保持する"


# WIの処置（採用・却下・保留）は担当が統合とともに行い、スケジューラーはまだ持つWIを返すだけである。  # pyfltr: allow-comment
_SETTLED = {WI_STATE_HOLD: "担当が保留済み", WI_STATE_ADOPTED: "担当が採用済み", WI_STATE_REJECTED: "担当が却下済み"}
_DISPOSED = {"受付", "別の担当が取得済み", *_SETTLED.values()}
# 回収の完了文。受付へ戻したWIと、戻さなかったWIの所在と再開の方法を分けて伝える。  # pyfltr: allow-comment
_SAID = {"受付": "受付へ戻した", "担当が保留済み": "担当が保留したため受付へ戻していない（再開は`atk wi unhold`）"}


def _disposition(row: m.QueueRow | None, settled: str | None, session: str) -> str:
    """返却後のWIの所在。受付、別の担当の正当な取得、担当による処置だけを処置済みとする。  pyfltr: allow-comment"""
    if row is None:
        return _SETTLED.get(settled or "", "キューに無い")
    if row.state != "processing":
        return "受付"
    if row.owner is None:
        return "所有者不明の処理中"
    return "処理中のまま" if row.owner == session else "別の担当が取得済み"


def _delete(lane: m.Lane, session: str) -> Outcome:
    """所有登録・worktree・branchを回収する。実パス・Git登録・branchの3つの消失で成功とする。  pyfltr: allow-comment"""
    resources = lane.resources
    if resources is None:
        return "failed", "回収の対象（所有登録）が記録に無い"
    deleted = ""
    if (lane_records.session_directory(session) / f"{lane.lane_id}.json").exists():
        result = delete_lane(lane.lane_id, session)
        retained = _retained_reasons(result)
        if retained:
            return "retained", retained
        if result.returncode != 0:
            return "failed", children.tail(result)
        deleted = "所有登録を消し、"
    repo = pathlib.Path(resources.repo_path)
    record = {
        "repo": resources.repo_path,
        "worktree": resources.worktree,
        "branch": resources.branch,
        "common_dir": lane_records.common(repo),
    }
    left = lane_records.resource_state(record)
    if not left.absent:
        names = {"worktree_path": "実ディレクトリ", "worktree_registered": "Gitのworktree登録", "branch": "branch"}
        remains = "、".join(name for key, name in names.items() if getattr(left, key))
        return "failed", f"所有登録は無いが資源が残る（{remains}）: {resources.worktree}、{resources.branch}"
    return "ok", f"{deleted}作業ツリーの実パス・Git登録・branchの消失を確かめた"


def delete_lane(lane_id: str, session: str) -> subprocess.CompletedProcess[str]:
    return children.atk(
        ["lane", "delete", "--session-id", session, "--lane", lane_id], session_id=session, timeout=_LANE_SECONDS
    )


def _retained_reasons(result: subprocess.CompletedProcess[str]) -> str:
    """`atk lane delete`が回収を判定し、資源を保持した理由。操作自体の失敗（終了2など）は空を返す。  pyfltr: allow-comment"""
    if result.returncode != 1:
        return ""
    try:
        output = children.json_output(result)
    except ValueError:
        return ""
    retained = output.get("retained") if isinstance(output, dict) else None
    if not isinstance(retained, list) or not retained:
        return ""
    return "、".join(str(item.get("reason", item)) if isinstance(item, dict) else str(item) for item in retained)[:800]


def retry_cleanup(retained: typing.Iterable[m.RetainedLane], session: str) -> None:
    """統合済みで資源だけを保持したレーンの回収を再試行する。成否は所有登録の消失でrunnerが確かめる。  pyfltr: allow-comment"""
    for kept in retained:
        if kept.cleanup is not None and pathlib.Path(kept.record_path).exists():
            delete_lane(kept.lane_id, session)


def _contract(lane: m.Lane) -> str:
    return "\n".join(
        (
            "# 作業契約",
            "",
            "## 目的",
            "",
            f"常駐スケジューラーが選定したWI（{'、'.join(lane.wis)}）を、計画から統合まで1つのレーンで処理する。",
            "",
            "## 制約",
            "",
            "- 相の区切りは`atk lane report`で報告し、スケジューラーの指示（実装開始・統合許可）を待つ。",
            "- ユーザーへ直接質問しない。判断が要る時はblockedの報告で返す。",
            "",
        )
    )


def instruction(lane_id: str, record_path: str) -> str:
    return (
        "このレーンは常駐スケジューラー（atk wi process-loop run）が管理し、メインとの対話は無い。"
        f"工程の区切りでは、返却より先に`atk lane report --record {record_path} --file <報告のJSON>`で報告を保存する。"
        f"形は`atk lane report --record {record_path} --schema`で確かめ、誤りを返されたら直して出し直す。lane_idは{lane_id}。"
        "計画作成完了・計画なし準備完了・計画検査完了はphase=plan_ready（plan_filesに計画の絶対パス）、"
        "統合準備完了はphase=integration_ready（headはレーンのbranchの先端、reviewは実行レビューの合否・記録・対象HEAD、"
        "verificationは変更範囲の検証のコマンド・合否・記録）。"
        "統合は`atk lane integrate`で、統合許可に添えた承認HEADを--reviewed-headに渡して行い（手作業のmergeやpushをしない）、"
        "完了したらphase=integrated（integrated_headは統合後の統合先branchの先端）、"
        "続行できない時はphase=blocked（blockerに種類と内容）とする。"
        "plan_readyの後は`実装開始`を、integration_readyの後は`統合許可`を受けるまで次の工程へ進まない（レーンの数に依らない）。"
        "報告を保存したら、従来の返却形式で最終応答を返してturnを終える。"
    )
