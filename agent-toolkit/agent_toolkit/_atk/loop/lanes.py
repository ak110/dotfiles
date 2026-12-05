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
import time
from typing import Any

import yaml

from agent_toolkit._atk import config_settings, lane_records
from agent_toolkit._atk.loop import children, observe, sessions
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._git import command as git_command

Outcome = tuple[bool, str]
_DIRECT_VERBS = ("実装開始", "統合許可")
# 送信先が受理した（またはその配送IDを受理済みと答えた）配送の種類。これ以外は未配送として再試行する。  # pyfltr: allow-comment
_DELIVERED = frozenset({"reply_started", "steered", "reply_duplicate"})
_STOP_CONFIRM_SECONDS = 30.0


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


def execute(effect: m.Effect, state: m.LoopState) -> Outcome:
    lane = state.lanes.get(getattr(effect, "lane_id", ""))
    if lane is None:
        return False, "レーンが状態に無い"
    if not isinstance(effect, m.LANE_EFFECTS) or (effect.lane_uid, effect.generation) != (lane.uid, lane.generation):
        return False, "積んだ後にレーンが回収されたか相が変わったため実行しない"
    session = state.scheduler_id
    try:
        if isinstance(effect, m.AcquireLease):
            return _result(children.atk(["wi", "start-processing", *effect.wis], session_id=session))
        if isinstance(effect, m.CreateLane):
            return _create(lane, session)
        if isinstance(effect, m.StartWorker):
            return _start(lane, effect, session)
        if isinstance(effect, m.SendToLane):
            return _send(lane, effect, session)
        if isinstance(effect, m.StopWorker):
            return _stop(lane, session)
        if isinstance(effect, m.FinishLane):
            return _finish(lane, effect, session)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"
    return False, f"レーンの作用ではない: {effect.kind}"


def reconcile(effect: m.StartWorker, state: m.LoopState) -> Outcome | None:
    """途中で止まった担当の起動の結果を実物から決める。決まらなければNoneで実行し直させる。  pyfltr: allow-comment

    送信・停止・片付けは実行し直しても同じ結果に収束する（送信は配送IDで送信先が重複を受理しない）ので照会しない。
    """
    lane = state.lanes.get(effect.lane_id)
    if lane is None:
        return False, "レーンが状態に無い"
    try:
        return _started_worker(lane, effect, state.scheduler_id)
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _result(result: subprocess.CompletedProcess[str]) -> Outcome:
    return result.returncode == 0, children.tail(result, 300)


def _create(lane: m.Lane, session: str) -> Outcome:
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
    result = children.atk([*args, "--selection-file", str(selection), "--session-id", session], session_id=session)
    if result.returncode != 0:
        return False, children.tail(result)
    record = children.json_output(result)
    resources = m.LaneResources(
        record_path=str(record["record_path"]),
        repo_path=str(target.worktree),
        worktree=str(record["worktree"]),
        branch=str(record["branch"]),
    )
    return True, resources.model_dump_json()


def _current_branch(worktree: pathlib.Path) -> str:
    return git_command.run(
        ["symbolic-ref", "--short", "HEAD"], worktree, capture_output=True, text=True, check=True
    ).stdout.strip()


def _start(lane: m.Lane, effect: m.StartWorker, session: str) -> Outcome:
    children.ensure_service(session)
    if effect.handoff_from:
        ok, detail = _launch(lane, effect, session, {"handoff_from": effect.handoff_from})
        if ok or "unknown session" not in detail:
            return ok, detail
        # 会話ごと消えた担当（killなど）は引き継げない。作業ツリーを残したまま新しい担当を起動する。  # pyfltr: allow-comment
    return _launch(lane, effect, session, _fresh(lane))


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


def _launch(lane: m.Lane, effect: m.StartWorker, session: str, arguments: dict[str, Any]) -> Outcome:
    path = lane_directory(lane.lane_id) / f"start-{effect.effect_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(arguments, ensure_ascii=False), encoding="utf-8")
    result = children.atk(["agents", "start", "--arguments-file", str(path)], session_id=session)
    if result.returncode != 0:
        return False, children.tail(result)
    return True, str(children.json_output(result)["session_id"])


def _started_worker(lane: m.Lane, effect: m.StartWorker, session: str) -> Outcome | None:
    listed = children.json_output(children.atk(["agents", "list"], session_id=session))
    previous = {effect.handoff_from, lane.session_id}
    for item in reversed(listed.get("sessions", [])):
        if str(item.get("label", "")).startswith(f"{lane.lane_id}-") and item.get("session_id") not in previous:
            return True, str(item["session_id"])
    return None


def _send(lane: m.Lane, effect: m.SendToLane, session: str) -> Outcome:
    if lane.session_id is None or lane.session_ended:
        return False, "担当がいない（起動前か後任の起動待ち）"
    arguments: dict[str, Any] = {"session_id": lane.session_id, "delivery_id": effect.delivery_id}
    if effect.verb in _DIRECT_VERBS:
        arguments["instruction"] = effect.verb
        if effect.approved_head:
            arguments["supplement"] = (
                f"承認HEAD: {effect.approved_head}。`atk lane integrate`の--reviewed-headにこのHEADを渡し、これ以外を統合しない"
            )
    else:
        arguments["prompt"] = f"{effect.verb}: {effect.text}"
    result = children.atk(
        ["agents", "send-message", "--arguments", json.dumps(arguments, ensure_ascii=False)], session_id=session
    )
    if result.returncode != 0:
        return False, children.tail(result)
    delivery = children.json_output(result).get("delivery")
    if delivery not in _DELIVERED:
        return False, f"未配送（delivery={delivery}）: {children.tail(result, 300)}"
    return True, f"配送した（{delivery}、配送ID {effect.delivery_id}）"


def _stop(lane: m.Lane, session: str) -> Outcome:
    """担当を止め、終了か消失を確かめてから成功を返す。  pyfltr: allow-comment"""
    if lane.session_id is None:
        return True, "担当がいない"
    target = json.dumps({"session_id": lane.session_id})
    killed = children.atk(["agents", "kill", "--arguments", target], session_id=session)
    deadline = time.monotonic() + _STOP_CONFIRM_SECONDS
    while (status := sessions.status(lane.session_id, session)) not in sessions.ENDED:
        if time.monotonic() >= deadline:
            return False, f"担当が止まっていない（{status}）: kill {children.tail(killed, 200)}"
        time.sleep(1.0)
    # 終了済みの会話の破棄は一覧の整理で、失敗しても担当は動かない。  # pyfltr: allow-comment
    children.atk(["agents", "stop", "--arguments", target], session_id=session)
    return True, f"担当の終了を確かめた（{status or '消失'}）"


def _finish(lane: m.Lane, effect: m.FinishLane, session: str) -> Outcome:
    if effect.outcome == "adopted":
        return _delete(lane, session)
    returned = children.atk(["wi", "return-to-inbox", *lane.wis], session_id=session)
    # 終了コードではなくキューの実物で決める。再実行で既にinboxへ戻っていても成功に収束する。  # pyfltr: allow-comment
    queue = observe.read_queue()
    rows = {row.file: row for row in queue.rows}
    held = sorted(name for name in lane.wis if (row := rows.get(name)) is not None and row.state == "processing")
    missing = sorted(set(lane.wis) - rows.keys())
    if held or missing:
        problems = "、".join(queue.problems)[:200]
        detail = f"処理中: {held}、キューに無い: {missing}、{problems}"
        return False, f"WIを受付へ戻したと確かめられない（{detail}）: {children.tail(returned, 200)}"
    return True, "WIをinboxへ戻した。成果を残すため作業ツリーとbranchは保持する"


def _delete(lane: m.Lane, session: str) -> Outcome:
    """所有登録・worktree・branchを回収する。登録を消した後に止まった再実行も成功に収束する。  pyfltr: allow-comment"""
    resources = lane.resources
    if resources is None:
        return False, "回収の対象（所有登録）が記録に無い"
    deleted = ""
    if pathlib.Path(resources.record_path).exists():
        result = children.atk(["lane", "delete", "--session-id", session, "--lane", lane.lane_id], session_id=session)
        if result.returncode != 0:
            return False, children.tail(result)
        deleted = "所有登録を消し、"
    repo = pathlib.Path(resources.repo_path)
    left = [
        *([f"worktree {resources.worktree}"] if resources.worktree in lane_records.worktrees(repo) else []),
        *([f"branch {resources.branch}"] if resources.branch in lane_records.branches(repo) else []),
    ]
    if left:
        return False, f"所有登録は無いが資源が残る: {'、'.join(left)}"
    return True, f"{deleted}worktreeとbranchの消失を確かめた"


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
