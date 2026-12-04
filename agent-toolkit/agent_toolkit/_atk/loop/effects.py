"""常駐スケジューラーの作用の実行と、再起動時の照会。  pyfltr: allow-comment

段S3までに実行するのは、報告・通知・処置の書き込み、COMMENTの判断の起動と、その判断が返したWIキューへの操作である。
レーン・公開の作用と、COMMENT以外の判断の起動はS4〜S5で加え、それまでは失敗として記録し、状態機械の失敗時の遷移に任せる。
"""

from __future__ import annotations

import json
import subprocess
import sys

from agent_toolkit._atk import orchestrator
from agent_toolkit._atk.config_resolution import resolve_mutable_setting
from agent_toolkit._atk.config_settings import parse_progress_report_argv
from agent_toolkit._atk.loop import judgment_runs, judgments, lanes, observe, reports
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop.store import Store
from agent_toolkit._atk.serve.web_push import WebPush
from agent_toolkit._common import plugin_environment, process_tree
from agent_toolkit._common.state_paths import state_dir

Outcome = tuple[bool, str]
DEFAULT_REPORT_MINUTES = 60
_NOTIFY_TIMEOUT = 60
_ATK_TIMEOUT = 300
_PUSHED_KINDS = frozenset({"escalation", "stopped"})


def report_interval() -> float:
    try:
        minutes = int(resolve_mutable_setting("progress_report_minutes"))
    except OSError, ValueError:
        minutes = 0
    return (minutes if minutes > 0 else DEFAULT_REPORT_MINUTES) * 60.0


def execute(effect: m.Effect, store: Store) -> Outcome:
    if isinstance(effect, m.PublishReport):
        report = reports.build_report(
            store.state, report_id=effect.report_id, kind=effect.report_kind, since=effect.since, now=effect.at
        )
        return True, str(store.write_report(report))
    if isinstance(effect, m.WriteResponse):
        return True, str(store.write_response(effect.response))
    if isinstance(effect, m.Notify):
        return _notify(effect, store)
    if isinstance(effect, m.StartJudgment):
        try:
            return True, judgment_runs.launch(effect.input, store)
        except (OSError, ValueError, judgments.DecisionError) as error:
            return False, f"判断を起動できない: {error}"
    if isinstance(effect, m.StopJudgment):
        return True, judgment_runs.stop(effect.judgment_id)
    if isinstance(effect, m.ApplyActions):
        return True, _apply_actions(effect, store)
    return lanes.execute(effect, store.state)


def reconcile(effect: m.Effect, store: Store) -> Outcome | None:
    """再起動時に終了の記録が無い作用の結果を実物から決める。Noneは「実行し直す」を表す。  pyfltr: allow-comment"""
    if isinstance(effect, m.StartJudgment):
        return (True, "起動済み") if judgment_runs.launched(effect.input.judgment_id) else None
    if isinstance(effect, m.Notify):
        return False, "送信の途中で止まったため、重複を避けて再送しない"
    if isinstance(effect, m.AcquireLease):
        held = {row.file for row in observe.read_queue().processing() if row.owner == store.state.scheduler_id}
        return (True, "リースを取得済み") if set(effect.wis) <= held else None
    if isinstance(effect, (m.StartWorker, m.SendToLane)):
        return lanes.reconcile(effect, store.state)
    return None


def _apply_actions(effect: m.ApplyActions, store: Store) -> str:
    """キューの操作を順に実行する。  pyfltr: allow-comment

    操作ごとの識別子（`<判断ID>-<順番>`）をキュー側へ渡すので、途中で止まった後の再実行は適用済みの操作を変えない。
    優先区分は判断の時点の区分を`--expect`で渡し、その後に他の更新があれば上書きせず失敗にする。
    """
    rows = {row.file: row for row in (store.state.queue.rows if store.state.queue else ())}
    applied = []
    for index, action in enumerate(effect.actions, 1):
        operation_id = f"{effect.judgment_id}-{index}"
        if isinstance(action, m.SetPriority):
            row = rows.get(action.file)
            expected = effect.expected_priorities.get(action.file)
            if row is None or expected is None:
                applied.append(m.AppliedAction(kind=action.kind, ok=False, detail=f"キューに{action.file}が無い"))
                continue
            ok, detail = _atk(
                [
                    "wi",
                    "set-priority",
                    action.file,
                    action.level,
                    "--reason",
                    action.reason,
                    "--target-repo",
                    row.repo,
                    "--expect",
                    expected,
                    "--operation-id",
                    operation_id,
                ]
            )
        elif isinstance(action, m.SubmitWi):
            path = judgments.directory(effect.judgment_id) / f"wi-{index}.md"
            path.write_text(_wi_body(effect, action, operation_id), encoding="utf-8")
            ok, detail = _atk(["wi", "add", "--body-file", str(path), "--source", "process-loop", "--target-repo", action.repo])
        else:
            ok, detail = False, f"{action.kind}はWIキューの操作ではない"
        applied.append(m.AppliedAction(kind=action.kind, ok=ok, detail=detail))
    return json.dumps([action.model_dump(mode="json") for action in applied], ensure_ascii=False)


def _wi_body(effect: m.ApplyActions, action: m.SubmitWi, proposal_id: str) -> str:
    fence = "`" * max([3, *(len(line) + 1 for line in effect.quote.split("\n") if set(line) == {"`"})])
    return "\n".join(
        (
            "---",
            f"proposal_id: {proposal_id}",
            "---",
            f"# {action.title}",
            "",
            "## 反映内容と反映先",
            "",
            action.text,
            "",
            "## 原因分析",
            "",
            "不具合ではなく、ユーザーがprocess-loopの画面のコメントで求めた作業である。",
            "",
            "## 調査結果と判断根拠",
            "",
            f"process-loopのCOMMENTの判断（{effect.judgment_id}）が、画面から適用できる操作に無い要求として起票した。",
            "",
            "## 完成条件",
            "",
            action.done,
            "",
            "## ユーザー指摘の逐語引用",
            "",
            f"{fence}text",
            effect.quote,
            fence,
            "",
        )
    )


def _atk(arguments: list[str]) -> Outcome:
    env = plugin_environment.direct_environment(judgment_runs.PLUGIN_ROOT, orchestrator.child_env())
    try:
        result = process_tree.run_with_timeout(
            [sys.executable, "-m", "agent_toolkit.atk", *arguments],
            cwd=judgment_runs.PLUGIN_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_ATK_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"atkを起動できない: {error}"
    lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.startswith(("成功:", "失敗:"))]
    detail = " / ".join(lines)[:300] or (result.stderr or result.stdout).strip()[-300:]
    return result.returncode == 0, detail


def _notify(effect: m.Notify, store: Store) -> Outcome:
    path = store.reports / f"{effect.report_id}.json"
    try:
        report = m.Report.model_validate_json(path.read_bytes())
    except OSError, ValueError:
        report = None
    pushed = ""
    if report is not None and report.kind in _PUSHED_KINDS:
        sent = WebPush(state_dir() / "serve" / "web-push").notify(effect.title, f"./process-loop?report={effect.report_id}")
        pushed = f"Web Pushを{sent}件へ送った。"
    try:
        argv = parse_progress_report_argv(resolve_mutable_setting("progress_report_argv"))
    except (OSError, ValueError) as error:
        return False, f"{pushed}送信操作の設定を読めない: {error}"
    if not argv:
        return True, f"{pushed}送信操作（progress_report_argv）が未設定のため送らない"
    body = reports.render_markdown(report) if report is not None else effect.title
    try:
        result = process_tree.run_with_timeout(
            [*argv, body],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NOTIFY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"{pushed}送信操作を起動できない: {error}"
    if result.returncode != 0:
        return False, f"{pushed}送信操作が終了{result.returncode}: {(result.stderr or result.stdout).strip()[:300]}"
    return True, f"{pushed}送信した"
