"""公開・リリース・反映の操作の実行と、公開の機械検収。  pyfltr: allow-comment

担当（公開とリリースは`publication`の役割、反映は自由本文の`delegate`）を`atk agents start`で起動する。
`observe`が周期ごとに担当の会話の有無と、検収中なら公開先の先端（`git ls-remote`）とCIの結果（`ci_state`）、
反映なら担当が残した証拠と反映先の実物を観測し、状態機械が望む状態と照合する。担当の申告（返却の本文）は読まない。
公開の目標（`PublishGoal`）は観測で決めた値をそのまま使い、起動前に統合先checkoutが目標と一致することを照合する。
CIは公開先ブランチへの`push`のrunだけを数え、そのcommitのworkflow定義からpushで必ず実行されるworkflowの集合を求め、
集合が揃って全て成功するまで合格にしない。`ci_state`はGitHubの公開APIを`gh api`で読み、試験は関数を差し替える。
反映のコマンドはここでは実行しない（担当が実行して所要時間・警告・失敗を観測する）。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import shutil
import subprocess
import time
import typing
import urllib.parse
from collections.abc import Callable, Iterable
from typing import Any, Literal

import yaml

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children, launches, publication_rules, sessions
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import observe as loop_observe
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._common import display_time, process_tree
from agent_toolkit._git import command as git_command

Outcome = tuple[bool, str]
CiState = Literal["success", "pending", "failure", "absent", "unresolved"]
"""`absent`はCIが無いと確かめた、`unresolved`はCIの照会先を特定できない（合格にしない）。  pyfltr: allow-comment"""
_GIT_TIMEOUT = 120
_GITHUB_HOSTS = frozenset({"github.com", "ssh.github.com"})
_SCP_LIKE = re.compile(r"(?:[^@/]+@)?([^:/]+):(.+)")
_PASSED = frozenset({"success", "skipped", "neutral"})
_STOP_CONFIRM_SECONDS = 30
_REFLECT_INTERVAL_SECONDS = 30
_WORKFLOWS = ".github/workflows"


def repository(target: str) -> config_settings.ConfiguredRepository:
    for item in config_settings.resolve_configured_repositories():
        if item.key == target:
            return item
    raise ValueError(f"巡回の対象に登録された公開先ではない: {target}")


def launch_key(pub: m.Publication) -> str:
    """担当の起動の鍵。起動の結果が確定するまで同じ値で、要求IDを通して同じ記録を指す。  pyfltr: allow-comment"""
    return f"publication:{pub.uid}:{pub.launches}"


def execute(op: m.PublicationOp, state: m.LoopState) -> m.PublicationOpFinished:
    """操作を1回実行する。起動は要求IDの記録で1回に収束し、応答を失っても同じ記録から担当を決める。  pyfltr: allow-comment"""
    if isinstance(op, m.StopSession):
        ok, detail = _guarded(lambda: stop(op.session_id, state.scheduler_id))
        return m.PublicationOpFinished(op=op.kind, session_id=op.session_id, outcome="ok" if ok else "failed", detail=detail)
    pub = state.publications.get(op.key)
    if pub is None or pub.uid != op.pub_uid:
        outcome, detail = "refused", "操作を決めた後に公開が閉じたか起こし直された"
    else:
        try:
            outcome, detail = _start(pub, state.scheduler_id)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            # 受付の前後のどこで落ちたか分からない。同じ要求IDの記録の照会で決める。  # pyfltr: allow-comment
            outcome, detail = "unconfirmed", f"{type(error).__name__}: {error}"
    return m.PublicationOpFinished(op=op.kind, key=op.key, pub_uid=op.pub_uid, outcome=outcome, detail=detail)


def _guarded(action: Callable[[], Outcome]) -> Outcome:
    try:
        return action()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"


def observe(state: m.LoopState, now: float, *, reflects: bool) -> list[tuple[str, m.PublicationObserved]]:
    """作業中と検収中の公開（reflectsなら反映だけ、偽なら反映以外）の実物を観測する。  pyfltr: allow-comment

    望む状態との差分になりうる観測だけを返す。
    """
    found: list[tuple[str, m.PublicationObserved]] = []
    for pub in list(state.publications.values()):
        if (pub.kind == "reflect") != reflects:
            continue
        try:
            if pub.phase == "working":
                found.extend(_observe_session(pub, state))
            elif pub.phase == "verifying" and now - pub.checked_at >= _interval(pub):
                body = m.PublicationObserved(key=pub.key, pub_uid=pub.uid, session="ended", check=_checked(pub, state))
                found.append((f"publication:{pub.uid}:check:{int(now)}", body))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"公開{pub.key}を観測できない: {type(error).__name__}: {error}", flush=True)
    return found


def _checked(pub: m.Publication, state: m.LoopState) -> m.PublicationCheck:
    """検収の観測。照会の時間切れなど観測が失敗しても、到達を確かめられない観測として返す。  pyfltr: allow-comment"""
    try:
        return m.PublicationCheck.model_validate(check(pub, repository(pub.target), state.reflect_goals.get(pub.target)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        stage = None if pub.kind == "reflect" else "push"
        return m.PublicationCheck(
            verdict="pending", stage=stage, detail=f"検収の観測が失敗した: {type(error).__name__}: {error}"
        )


def _interval(pub: m.Publication) -> float:
    # 反映は担当の終了の直後に確かめ、稼働版の切り替わりを待つ間は短い間隔で確かめ直す。  # pyfltr: allow-comment
    return _REFLECT_INTERVAL_SECONDS if pub.kind == "reflect" else publication_rules.VERIFY_INTERVAL_SECONDS


def _observe_session(pub: m.Publication, state: m.LoopState) -> list[tuple[str, m.PublicationObserved]]:
    session_id = pub.session_id
    session: typing.Literal["running", "ended", "absent", "refused", "unknown"]
    detail = ""
    if session_id is None:
        if not pub.launch_unconfirmed:
            # 起動の操作がまだ実行されていない。  # pyfltr: allow-comment
            return []
        found = launches.status(state.scheduler_id, launch_key(pub))
        if found.state in ("not_found", "pending"):
            return []
        session = {"started": "running", "failed": "refused", "unknown": "unknown"}[found.state]
        session_id, detail = found.session_id, found.detail
    else:
        status = sessions.status(session_id, state.scheduler_id)
        if status not in sessions.ENDED:
            return []
        session = "ended" if status is not None else "absent"
    body = m.PublicationObserved(key=pub.key, pub_uid=pub.uid, session=session, session_id=session_id, detail=detail[:800])
    return [(f"publication:{pub.uid}:{pub.launches}:{session}:{session_id}", body)]


def stop(session_id: str, scheduler_id: str) -> Outcome:
    """担当を止め、終了か消失を確かめてから成功を返す。  pyfltr: allow-comment"""
    target = json.dumps({"session_id": session_id})
    killed = children.atk(["agents", "kill", "--arguments", target], session_id=scheduler_id, timeout=children.KILL_SECONDS)
    deadline = time.monotonic() + _STOP_CONFIRM_SECONDS
    while (status := sessions.status(session_id, scheduler_id)) not in sessions.ENDED:
        if time.monotonic() >= deadline:
            return False, f"担当が止まっていない（{status}）: kill {children.tail(killed, 200)}"
        time.sleep(1.0)
    children.atk(["agents", "stop", "--arguments", target], session_id=scheduler_id, timeout=60)
    return True, f"担当の終了を確かめた（{status or '消失'}）"


def directory(pub: m.Publication) -> pathlib.Path:
    return loop_store.root() / "publications" / pub.key.replace(":", "-").replace("@", "-").replace("/", "-")


def evidence_path(pub: m.Publication) -> pathlib.Path:
    """反映の担当が書く証拠の所在。起動ごとのuidを含め、前の反映の証拠と取り違えない。  pyfltr: allow-comment"""
    return directory(pub) / f"reflect-{pub.uid}.json"


def _start(pub: m.Publication, session: str) -> tuple[typing.Literal["ok", "refused", "unconfirmed"], str]:
    repo = repository(pub.target)
    cwd = repo.worktree
    if pub.goal is None:
        return "refused", "公開の目標が無い"
    if pub.kind == "publish":
        if problem := goal_problem(pub.goal):
            return "refused", f"統合先checkoutが公開の目標と一致しない: {problem}"
        cwd = pathlib.Path(pub.goal.checkout)
    children.ensure_service(session)
    found = launches.ensure(session, launch_key(pub), lambda: _arguments(pub, cwd), directory(pub))
    if found.state == "started" and found.session_id:
        return "ok", found.session_id
    if found.state == "failed":
        return "refused", f"担当を起動できない（要求ID {found.request_id}）: {found.detail}"
    return "unconfirmed", f"担当の起動が確定しない（要求ID {found.request_id}、{found.state}）。同じ要求の記録を照会する"


def _arguments(pub: m.Publication, cwd: pathlib.Path) -> dict[str, object]:
    """新しい要求の起動の引数。記録が無い時だけ作る（反映の証拠はこの起動の前に消す）。  pyfltr: allow-comment"""
    folder = directory(pub)
    folder.mkdir(parents=True, exist_ok=True)
    contract = folder / "work-contract.md"
    contract.write_text(_contract(pub), encoding="utf-8")
    arguments: dict[str, object] = {"cwd": str(cwd), "whole_contract_path": str(contract)}
    if pub.kind == "reflect":
        evidence_path(pub).unlink(missing_ok=True)
        return arguments | {"mode": "delegate", "model_type": "chores", "prompt": reflect_prompt(pub)}
    return arguments | {
        "subagent_md_path": "publication",
        "extra_params": {"bump種別": "公開担当が判定", "プロジェクト固有の公開後の操作": publication_operations(pub)},
    }


def goal_problem(goal: m.PublishGoal) -> str | None:
    """統合先checkoutが目標のブランチと追跡先を持ち、目標のOIDを含むかを照合する。  pyfltr: allow-comment"""
    checkout = pathlib.Path(goal.checkout)
    branch_ref = f"refs/heads/{goal.branch}"
    if loop_observe.run_git(checkout, "symbolic-ref", "--quiet", "HEAD") != branch_ref:
        return f"{checkout}が{goal.branch}をcheckoutしていない"
    upstream = loop_observe.run_git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}")
    expected = f"refs/remotes/{goal.remote}/{_short(goal.ref)}"
    if upstream != expected:
        return f"{goal.branch}の追跡先が{upstream or '無し'}で、push先{expected}と一致しない"
    if loop_observe.run_git(checkout, "merge-base", "--is-ancestor", goal.oid, branch_ref) is None:
        return f"{goal.branch}が公開元OID {goal.oid[:12]}を含まない"
    return None


def _short(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


_NO_REFLECT = (
    "このホストの利用環境への反映（dotfilesの`update-dotfiles`など）はしない。"
    "スケジューラーが公開先の先端とCIの結果を確かめた後に、反映の担当を別に起動する。"
)


def publication_operations(pub: m.Publication) -> str:
    if pub.kind == "publish" and pub.goal is not None:
        goal = pub.goal
        return (
            f"なし。統合先checkout {goal.checkout} の{goal.branch}（{goal.oid}を含む先端）を"
            f"{goal.remote}の{goal.ref}へ公開する。これ以外のブランチやremoteへpushしない。{_NO_REFLECT}"
        )
    cutoff = f"締切{display_time.format_display_time(pub.cutoff)}。" if pub.cutoff else ""
    goal = pub.goal
    scope = (
        f"対象系統は{pub.target}（{goal.branch}）、候補は観測時の{goal.remote}/{goal.branch}の先端{goal.oid}とその祖先、"
        f"リリース先は{goal.remote}の{goal.ref}。"
        if goal
        else ""
    )
    return (
        f"{pub.note} {cutoff}{scope}"
        "対象プロジェクトのリリース手順（dotfilesは`.claude/skills/release-dotfiles`）を最後まで進める。"
        f"{_NO_REFLECT}他のホストへの反映が要る時は、ホストと残る操作を報告に残す。"
    )


def reflect_prompt(pub: m.Publication) -> str:
    goal = pub.goal
    target = f"{goal.remote}の{goal.ref}（{goal.oid}）" if goal else pub.target
    checkout = goal.checkout if goal else "登録のcheckout"
    evidence = evidence_path(pub)
    return "\n".join(
        (
            f"常駐スケジューラーが{pub.target}の{target}を、公開先の先端とCIの成功で検収した。",
            f"このホストの利用環境（反映先は登録のcheckout {checkout}）へ反映する。スケジューラーは反映のコマンドを実行しない。"
            "反映の不具合や遅さを、実行した担当が実物で観測して見つけるためである。",
            "1. 対象プロジェクトの規範（AGENTS.mdなど）が定める公開後の反映手順を探す（dotfilesでは`update-dotfiles`）。"
            f'手順が無ければ何もせず、証拠のファイル{evidence}へ{{"result": "no_procedure"}}を書いて終える。',
            "2. 手順のコマンドを実行し、開始と終了の時刻（所要時間）、終了コード、警告とエラーの行を記録する。",
            f"3. 反映後に、{checkout}のHEADと稼働中のバージョン（dotfilesでは`atk serve versions`）を確かめる。",
            f"4. 証拠のファイル{evidence}へ、次のJSONを1回だけ書く。"
            '{"result": "reflected", "version": "<稼働中のバージョン>", "command": "<実行したコマンド>", '
            '"exit_code": <終了コード>, "seconds": <所要秒>}。'
            f"スケジューラーは{checkout}のHEADが目標のcommitを含み、稼働版が目標と一致することを実物で確かめ、"
            "届かなければ反映を閉じない（手順が無いという申告も、反映先が目標を含まなければ閉じない）。",
            "5. 失敗、警告、通常より明らかに遅い所要（目安は5分超）があれば、"
            "原因の手がかり（該当する出力の行と所要時間）を添えて"
            "`agent-toolkit:draft-wi`の手順でAWIを1件だけ起票する。正常なら起票しない。"
            "保存の後は出力を全文読み、成功の行と保存先で保存を確かめ、同じ原稿を投入し直さない。",
            "最後に、実行したコマンド、所要時間、終了コード、警告の有無、起票したAWIの名前を返す。",
        )
    )


def _contract(pub: m.Publication) -> str:
    purpose = {
        "publish": "統合先の先端を公開先へ公開する",
        "release": "定時便のリリースを進める",
        "urgent_release": "緊急便のリリースを進める",
        "reflect": "検収済みの公開をこのホストの利用環境へ反映し、所要時間・警告・失敗を観測する",
    }[pub.kind]
    return "\n".join(
        (
            "# 作業契約",
            "",
            "## 目的",
            "",
            f"常駐スケジューラー（atk wi process-loop run）の依頼で、{pub.target}について{purpose}。",
            "",
            "## 制約",
            "",
            "- ユーザーへ直接質問しない。続行できない時は理由と再開の条件を返してturnを終える。",
            "- 結果はスケジューラーがGitとCIの事実で検収する。終えたら返却してturnを終える。",
            "",
        )
    )


def _git(worktree: pathlib.Path, *args: str) -> str | None:
    return loop_observe.run_git(worktree, *args)


def check(
    pub: m.Publication, repo: config_settings.ConfiguredRepository, latest: m.PublishGoal | None = None
) -> dict[str, Any]:
    """公開先の先端とCI（反映は登録のcheckoutと稼働版）で検収する。verdictはok・pending・failed。  pyfltr: allow-comment

    okの時、このホストの登録checkoutが検収したrefを追跡していれば、CIを通った先端を`reflect`（反映の目標）に返す。
    pendingの`stage`は待つ工程で、`push`は公開先への到達が未確認、`ci`は到達済みでCIを待つことを表す。
    反映では`latest`（同じ対象の最新の検収済みの反映の目標）を渡す。
    """
    if pub.kind == "reflect":
        return check_reflect(pub, latest)
    if pub.kind == "publish":
        if pub.goal is None:
            return {"verdict": "failed", "detail": "公開の目標が無い", "stage": "push"}
        return _check_publish(pub.goal, repo)
    return _check_release(pub, repo)


def push_url(worktree: pathlib.Path, remote: str) -> str | None:
    """remoteの実際のpush先（pushurl、無ければurl）。push先が1つに決まらなければNone。  pyfltr: allow-comment"""
    listed = git_command.optional_stdout(["remote", "get-url", "--push", "--all", remote], worktree, timeout=_GIT_TIMEOUT)
    urls = [line for line in (listed or "").splitlines() if line.strip()]
    return urls[0] if len(urls) == 1 else None


def _remote_tip(worktree: pathlib.Path, remote: str, ref: str) -> tuple[str | None, str | None]:
    """公開先（push先）のrefの先端。照会できなければ(None, 理由)、refが無ければ(None, None)。  pyfltr: allow-comment"""
    url = push_url(worktree, remote)
    if url is None:
        return None, f"{remote}のpush先を1つに特定できない（pushurlが無いか複数ある）"
    listed = git_command.run(["ls-remote", "--quiet", url, ref], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT)
    if listed.returncode != 0:
        return None, f"公開先{remote}を照会できない: {listed.stderr.strip()[-300:]}"
    tips = [line.split("\t", 1)[0] for line in listed.stdout.splitlines() if line.endswith(f"\t{ref}")]
    return (tips[0] if tips else None), None


def _unreached(detail: str) -> dict[str, Any]:
    return {"verdict": "pending", "stage": "push", "detail": f"公開先への到達を確かめられない: {detail}"}


def _check_publish(goal: m.PublishGoal, repo: config_settings.ConfiguredRepository) -> dict[str, Any]:
    worktree = pathlib.Path(goal.checkout)
    tip, problem = _remote_tip(worktree, goal.remote, goal.ref)
    if problem is not None:
        return _unreached(problem)
    if tip is None:
        return {"verdict": "failed", "stage": "push", "detail": f"公開先{goal.remote}に{goal.ref}が無い"}
    if tip != goal.oid and _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}") is None:
        # 公開先が統合先の知らないcommitまで進んでいる。祖先の判定のために取得する。  # pyfltr: allow-comment
        # 公開先はpush先なので、fetch側のミラーでなくpush先から取得する。  # pyfltr: allow-comment
        url = push_url(worktree, goal.remote) or goal.remote
        git_command.run(["fetch", "--quiet", url, tip], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT)
        if _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}") is None:
            return _unreached(f"公開先の先端{tip[:12]}を取得できない")
    if tip != goal.oid and _git(worktree, "merge-base", "--is-ancestor", goal.oid, tip) is None:
        return {
            "verdict": "failed",
            "stage": "push",
            "detail": f"公開先{goal.remote}の{goal.ref}（{tip[:12]}）が公開元OID {goal.oid[:12]}を含まない",
        }
    return _with_ci(worktree, goal.remote, goal.ref, tip, repo)


def _check_release(pub: m.Publication, repo: config_settings.ConfiguredRepository) -> dict[str, Any]:
    """公開先から1回取得した先端に、リリース内容・CI・反映の目標をそろえて検収する。  pyfltr: allow-comment

    内容は観測時の候補（`goal.oid`）が先端へ反映されたかで決める。照会の後に先端が変わったら判定を捨てて取り直す。
    """
    goal = pub.goal
    if goal is None:
        return {"verdict": "failed", "stage": "release", "detail": "リリースの目標が無い"}
    worktree = repo.worktree
    tip, problem = _remote_tip(worktree, goal.remote, goal.ref)
    if problem is not None:
        return _unreached(problem)
    if tip is None:
        return {"verdict": "failed", "stage": "release", "detail": f"公開先に{goal.ref}が無い"}
    # 追跡refも更新し、次の観測が反映済みのリリースを未反映と数えないようにする。  # pyfltr: allow-comment
    fetched = git_command.run(["fetch", "--quiet", goal.remote], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT)
    if fetched.returncode != 0:
        return _unreached(f"公開先を取得できない: {fetched.stderr.strip()[-300:]}")
    if _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}") is None:
        # 取得元のミラーが公開先に遅れている。公開先（push先）から取得する。  # pyfltr: allow-comment
        url = push_url(worktree, goal.remote) or goal.remote
        git_command.run(["fetch", "--quiet", url, goal.ref], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT)
        if _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}") is None:
            return _unreached(f"公開先の先端{tip[:12]}を取得できない")
    if (problem := _release_problem(pub, goal, worktree, tip)) is not None:
        result: dict[str, Any] = {"verdict": "failed", "stage": "release", "detail": problem}
    else:
        result = _with_ci(worktree, goal.remote, goal.ref, tip, repo)
    if result["verdict"] == "pending":
        return result
    again, problem = _remote_tip(worktree, goal.remote, goal.ref)
    if again != tip:
        moved = problem or f"{tip[:12]}から{(again or '無し')[:12]}へ変わった"
        return {"verdict": "pending", "detail": f"検収中に公開先の{goal.ref}が変わったため取り直す: {moved}"}
    return result


def _release_problem(pub: m.Publication, goal: m.PublishGoal, worktree: pathlib.Path, tip: str) -> str | None:
    """候補の内容のうち、便の締切より前の変更か緊急便のWIが公開先の先端`tip`へ未反映なら理由を返す。  pyfltr: allow-comment"""
    found = loop_observe.unreleased_content(worktree, tip, goal.oid)
    if found is None:
        return f"候補{goal.oid[:12]}と公開先の先端{tip[:12]}の内容を比べられない"
    unreleased_at, names = found
    if pub.kind == "release" and pub.cutoff and unreleased_at and unreleased_at <= pub.cutoff:
        return (
            f"{goal.ref}の先端{tip[:12]}へ未反映のcommitが便の締切より前に残る"
            f"（最古{display_time.format_display_time(unreleased_at)}）"
        )
    if pub.kind == "urgent_release" and (urgent := loop_observe.urgent_wis(names, pub.target.partition("@")[0])):
        return f"緊急便のWI {'、'.join(urgent)} が{goal.ref}の先端{tip[:12]}へ未反映"
    return None


def _with_ci(
    worktree: pathlib.Path,
    remote: str,
    ref: str,
    tip: str,
    repo: config_settings.ConfiguredRepository,
) -> dict[str, Any]:
    state, detail = ci_state(worktree, remote, tip, _short(ref))
    verdict = {"success": "ok", "absent": "ok", "pending": "pending", "failure": "failed", "unresolved": "failed"}[state]
    result: dict[str, Any] = {
        "verdict": verdict,
        "stage": "ci",
        "detail": f"{remote}の{ref}の先端{tip[:12]}: {detail}",
        "tip": tip,
    }
    if verdict == "ok":
        result["reflect"] = reflect_goal(repo, remote, ref, tip)
    return result


def reflect_goal(repo: config_settings.ConfiguredRepository, remote: str, ref: str, tip: str) -> dict[str, str] | None:
    """登録のcheckout（このホストの反映先）が`remote`の`ref`を追跡すれば、`tip`を反映の目標にする。  pyfltr: allow-comment"""
    branch = _git(repo.worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch is None:
        return None
    upstream = _git(
        repo.worktree, "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", f"refs/heads/{branch}"
    )
    if upstream != f"{remote} {ref}":
        return None
    return {"checkout": str(repo.worktree), "branch": branch, "oid": tip, "remote": remote, "ref": ref}


def check_reflect(pub: m.Publication, latest: m.PublishGoal | None = None) -> dict[str, Any]:
    """反映先（登録のcheckout）のHEADが目標を含み、稼働版が目標と一致するかを実物で確かめる。  pyfltr: allow-comment

    担当の証拠は、反映のコマンドを実行したことと所要の記録に使い、反映先と稼働版は証拠の記載でなく実物を読む。
    手順が無いという申告は、反映先が既に目標を含む（反映が不要と確定した）時だけ受け入れる。
    反映の間に検収した後続の公開`latest`が目標を含み、反映先もそこまで進んでいれば、稼働版は`latest`と照合し、
    結果の`reflect`に返して目標を繰り上げさせる（担当のupdate-dotfilesは後続まで進めうる）。
    """
    goal = pub.goal
    if goal is None:
        return {"verdict": "failed", "detail": "反映の目標が無い"}
    path = evidence_path(pub)
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"verdict": "failed", "detail": f"反映の担当が証拠（{path}）を残さずに終わった"}
    except (OSError, ValueError) as error:
        return {"verdict": "failed", "detail": f"反映の証拠を読めない: {error}"}
    if not isinstance(evidence, dict) or evidence.get("result") not in ("reflected", "no_procedure"):
        return {"verdict": "failed", "detail": f"反映の証拠の結果が不明（{str(evidence)[:80]}）"}
    if evidence["result"] == "reflected" and evidence.get("exit_code") != 0:
        return {"verdict": "failed", "detail": f"反映のコマンドが終了コード{evidence.get('exit_code')}で終わった"}
    checkout = pathlib.Path(goal.checkout)
    head = _git(checkout, "rev-parse", "--verify", "HEAD") if checkout.is_dir() else None
    if head is None:
        return {"verdict": "failed", "detail": f"反映先（登録のcheckout）{checkout}のHEADを読めない"}
    if head != goal.oid and _git(checkout, "merge-base", "--is-ancestor", goal.oid, head) is None:
        claimed = "（担当は反映の手順が無いと申告した）" if evidence["result"] == "no_procedure" else ""
        return {
            "verdict": "failed",
            "detail": f"反映先（登録のcheckout）{checkout}のHEAD {head[:12]}が目標{goal.oid[:12]}を含まない{claimed}",
        }
    promoted = latest is not None and latest != goal and _reached_successor(goal, latest, head)
    if promoted and latest is not None:
        goal = latest
    found: dict[str, Any] = {"reflect": goal.model_dump()} if promoted else {}
    if problem := running_versions_problem(goal):
        return found | {"verdict": "pending", "detail": f"反映先は目標{goal.oid[:12]}を含むが、稼働版が一致しない: {problem}"}
    seconds = evidence.get("seconds")
    return found | {
        "verdict": "ok",
        "tip": head,
        "detail": f"反映先{checkout}のHEAD {head[:12]}が目標{goal.oid[:12]}を含み、稼働版も一致した"
        f"（{evidence['result']}、所要{seconds}秒）",
    }


def _reached_successor(goal: m.PublishGoal, latest: m.PublishGoal, head: str) -> bool:
    """後続の目標が同じ反映先・系統で今の目標を含み、反映先のHEADが後続まで届いたか。  pyfltr: allow-comment"""
    if (latest.checkout, latest.branch) != (goal.checkout, goal.branch):
        return False
    checkout = pathlib.Path(goal.checkout)
    return all(
        old == new or _git(checkout, "merge-base", "--is-ancestor", old, new) is not None
        for old, new in ((goal.oid, latest.oid), (latest.oid, head))
    )


def running_versions_problem(goal: m.PublishGoal) -> str | None:
    """反映先がこのホストのサービスの配布元なら、稼働版と目標の不一致を返す（他の反映先はNone）。  pyfltr: allow-comment"""
    from agent_toolkit._atk.serve import versions  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    source = versions.dotfiles_checkout(pathlib.Path.home())
    if source is None or source.resolve() != pathlib.Path(goal.checkout).resolve():
        return None
    command = loop_observe.atk_command("serve", "versions", "--published", goal.oid, "--published-branch", goal.branch)
    try:
        result = process_tree.run_with_timeout(
            command,
            env=loop_observe.child_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"稼働版を照会できない: {type(error).__name__}: {error}"
    if result.returncode == 0:
        return None
    lines = [line for line in result.stdout.splitlines() if line.startswith(("atk serve:", "agents_server:"))]
    return "、".join(lines)[:600] or children.tail(result, 300)


@dataclasses.dataclass(frozen=True)
class PushWorkflows:
    """ブランチへのpushで待つworkflow。  pyfltr: allow-comment

    required: 必ず実行されるか、paths条件がpushの差分に該当する。excluded: paths条件が差分に該当しない（対象外）。
    undetermined: 差分を決められずpaths条件を判定できない。実行される前提で待ち、時間切れで判断へ渡す。
    """

    required: frozenset[str]
    excluded: frozenset[str]
    undetermined: frozenset[str]


_DIFF_FILE_LIMIT = 300
_PUSH_COMMIT_LIMIT = 1000


def push_workflows(worktree: pathlib.Path, sha: str, branch: str, *, base: str | None) -> PushWorkflows | None:
    """commitのworkflow定義と、pushの差分（`base`から`sha`）から待つworkflowを決める。  pyfltr: allow-comment

    `base`は`sha`を作ったpushの`before`。分からなければNoneを渡し、paths条件付きのworkflowは未判定になる。

    workflowの定義が無ければNone（CI定義なし）。commitや定義を読めない時はValueError（定義なしと区別する）。
    """
    if _git(worktree, "cat-file", "-e", f"{sha}^{{commit}}") is None:
        raise ValueError(f"{sha[:12]}のcommitを読めない")
    listed = _git(worktree, "ls-tree", "--name-only", sha, f"{_WORKFLOWS}/")
    if listed is None:
        raise ValueError(f"{sha[:12]}のworkflowの一覧を読めない")
    if not listed.strip():
        return None
    triggers = {}
    for path in listed.splitlines():
        if not path.endswith((".yml", ".yaml")):
            continue
        text = _git(worktree, "show", f"{sha}:{path}")
        if text is None:
            raise ValueError(f"{sha[:12]}の{path}を読めない")
        if (trigger := _push_trigger(text, branch)) is not None:
            triggers[path] = trigger
    conditional = any(trigger != "required" for trigger in triggers.values())
    changed = _pushed_files(worktree, base, sha) if conditional else []
    found: dict[bool | None, set[str]] = {True: set(), False: set(), None: set()}
    for path, trigger in triggers.items():
        if trigger == "required":
            found[True].add(path)
        else:
            found[None if changed is None else _paths_selected(trigger, changed)].add(path)
    return PushWorkflows(frozenset(found[True]), frozenset(found[False]), frozenset(found[None]))


def _pushed_files(worktree: pathlib.Path, base: str | None, sha: str) -> list[str] | None:
    """GitHubがpushのpaths条件に使う2点の差分の変更ファイル。決められなければNone。  pyfltr: allow-comment"""
    if base is None or _git(worktree, "merge-base", "--is-ancestor", base, sha) is None:
        return None
    count = _git(worktree, "rev-list", "--count", f"{base}..{sha}")
    if count is None or int(count) > _PUSH_COMMIT_LIMIT:
        return None
    # 非ASCIIのパスを引用せずに受け取るため、NUL区切りで読み、前後の空白も除かない。  pyfltr: allow-comment
    names = git_command.optional_stdout(
        ["diff", "-z", "--no-renames", "--name-only", base, sha], worktree, timeout=_GIT_TIMEOUT
    )
    if names is None:
        return None
    files = [name for name in names.split("\0") if name]
    # GitHubは差分の先頭300件だけで判定する。超える差分は同じ判定を再現できない。  # pyfltr: allow-comment
    return files if len(files) <= _DIFF_FILE_LIMIT else None


_PathFilter = tuple[Literal["paths", "paths-ignore"], list[str]]


def _push_trigger(text: str, branch: str) -> Literal["required"] | _PathFilter | None:
    """workflowがbranchへのpushで動くか。paths条件付きなら条件を返し、読めなければ待つ。  pyfltr: allow-comment"""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return "required"
    if not isinstance(document, dict):
        return "required"
    # YAML 1.1では`on`が真偽値のTrueとして読まれる。  # pyfltr: allow-comment
    events = document.get("on", document.get(True))
    if isinstance(events, str):
        events = [events]
    if isinstance(events, list):
        return "required" if "push" in events else None
    if not isinstance(events, dict) or "push" not in events:
        return None
    push = events["push"] or {}
    if not isinstance(push, dict):
        return "required"
    branches, ignored = push.get("branches"), push.get("branches-ignore")
    if branches is None and ignored is None and ("tags" in push or "tags-ignore" in push):
        return None
    if not _selected(branch, branches, ignored):
        return None
    for key in ("paths", "paths-ignore"):
        patterns = push.get(key)
        if isinstance(patterns, list):
            return key, [str(pattern) for pattern in patterns]
    return "required"


def _paths_selected(condition: _PathFilter, files: list[str]) -> bool | None:
    """変更ファイルがpaths条件に該当するか。再現できない記法（`+`・`[`）を含めばNone。  pyfltr: allow-comment"""
    key, patterns = condition
    if any(mark in pattern for pattern in patterns for mark in "+["):
        return None
    if key == "paths":
        return any(_selected(name, patterns, None) for name in files)
    return any(_selected(name, None, patterns) for name in files)


def _selected(name: str, included: Any, ignored: Any) -> bool:
    """GitHub Actionsのフィルター（後に書いた`!`の否定が優先）で、nameが選ばれるか。  pyfltr: allow-comment"""
    if isinstance(included, list):
        selected = False
        for pattern in map(str, included):
            if pattern.startswith("!"):
                selected = selected and not _glob(pattern[1:]).fullmatch(name)
            elif _glob(pattern).fullmatch(name):
                selected = True
        return selected
    if isinstance(ignored, list):
        return not any(_glob(str(pattern)).fullmatch(name) for pattern in ignored)
    return True


def _glob(pattern: str) -> re.Pattern[str]:
    """GitHub Actionsのフィルターの記法（`*`は`/`を除く、`**`は任意）を正規表現にする。  pyfltr: allow-comment"""
    parts = re.split(r"(\*\*|\*|\?)", pattern)
    table = {"**": ".*", "*": "[^/]*", "?": "."}
    return re.compile("".join(table.get(part, re.escape(part)) for part in parts))


def ci_verdict(runs: Iterable[dict[str, Any]], *, sha: str, branch: str, workflows: PushWorkflows) -> tuple[CiState, str]:
    """公開先ブランチへのpushのrunだけを数え、待つworkflowが揃って全て成功した時だけ成功とする。  pyfltr: allow-comment"""
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("head_branch") != branch or run.get("event") != "push":
            continue
        path = str(run.get("path") or run.get("name") or "").partition("@")[0]
        if path not in latest or int(run.get("id") or 0) > int(latest[path].get("id") or 0):
            latest[path] = run
    missing = sorted(workflows.required - latest.keys())
    unknown = sorted(workflows.undetermined - latest.keys())
    if missing or unknown:
        waiting = [f"未登録: {'、'.join(missing)}"] if missing else []
        if unknown:
            waiting.append(f"paths条件を判定できず実行を待つ（未判定）: {'、'.join(unknown)}")
        return "pending", f"{branch}へのpushのCIがまだ揃わない（{'。'.join(waiting)}）"
    running = [str(run.get("name")) for run in latest.values() if run.get("status") != "completed"]
    if running:
        return "pending", f"CIが実行中（{'、'.join(running)}）"
    failed = [f"{run.get('name')}={run.get('conclusion')}" for run in latest.values() if run.get("conclusion") not in _PASSED]
    if failed:
        return "failure", f"CIが失敗した（{'、'.join(failed)}）"
    excluded = sorted(workflows.excluded - latest.keys())
    skipped = f"。paths条件の対象外: {'、'.join(excluded)}" if excluded else ""
    if not latest:
        return "success", f"{branch}へのpushで待つworkflowが無い{skipped}"
    names = "、".join(sorted(str(run.get("name")) for run in latest.values()))
    return "success", f"{branch}へのpushのCIが成功した（{names}）{skipped}"


# GitHubが前後の2点の差分でpaths条件を判定する、先端を進めるだけのpushの種類。  # pyfltr: allow-comment
_FAST_FORWARD = frozenset({"push", "pr_merge", "merge_queue_merge"})


def github_repository(url: str) -> tuple[str, str] | Literal["local"] | None:
    """リモートのURLからGitHubのowner・名前を返す。ローカルのリモートは"local"、特定できなければNone。  pyfltr: allow-comment

    scp形式（`git@github.com:o/r.git`）と、ポートやユーザー名を含むURL（`ssh://git@github.com:22/o/r.git`）を構文で解析する。
    """
    if "://" in url:
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname
        except ValueError:
            return None
        if parts.scheme == "file":
            return "local"
        path = parts.path
    elif (found := _SCP_LIKE.fullmatch(url)) is not None and not re.match(r"[A-Za-z]:[\\/]", url):
        host, path = found[1], found[2]
    else:
        return "local" if url else None
    segments = path.strip("/").removesuffix(".git").split("/")
    if host not in _GITHUB_HOSTS or len(segments) != 2 or not all(segments):
        return None
    return segments[0], segments[1]


def github_ci_state(worktree: pathlib.Path, remote: str, sha: str, branch: str) -> tuple[CiState, str]:
    url = push_url(worktree, remote)
    if url is None:
        return "unresolved", f"{remote}のpush先を1つに特定できない。CIを確かめられないので合格にしない"
    found = github_repository(url)
    if found == "local":
        return "absent", f"ローカルのリモート（{url}）にCIは無い。公開先の到達だけで検収した"
    if found is None:
        return "unresolved", f"CIの照会先を特定できない公開先（{url or 'URL無し'}）。CIを確かめられないので合格にしない"
    owner, name = found
    try:
        workflows = push_workflows(worktree, sha, branch, base=None)
        if workflows is not None and workflows.undetermined:
            # pushの差分の起点（before）はpaths条件付きのworkflowだけが要る。  # pyfltr: allow-comment
            # 照会できなければ未判定のまま待つ。  # pyfltr: allow-comment
            activity, problem = gh_api(f"repos/{owner}/{name}/activity?ref=refs/heads/{branch}&per_page=100")
            if problem is None and (base := push_before(activity, sha)) is not None:
                workflows = push_workflows(worktree, sha, branch, base=base)
    except ValueError as error:
        return "pending", f"CIの定義を読めない: {error}"
    if workflows is None:
        return "absent", f"{sha[:12]}にCIの定義（{_WORKFLOWS}）が無い。公開先の到達だけで検収した"
    listed, problem = gh_api(f"repos/{owner}/{name}/actions/runs?head_sha={sha}&branch={branch}&event=push&per_page=100")
    if problem is not None:
        return "pending", f"CIを照会できない: {problem}"
    runs = listed.get("workflow_runs", []) if isinstance(listed, dict) else []
    return ci_verdict(runs, sha=sha, branch=branch, workflows=workflows)


def push_before(activity: Any, sha: str) -> str | None:
    """`sha`を作ったpush（GitHubのrepository activity）の`before`。対応を確定できなければNone。  pyfltr: allow-comment"""
    for entry in activity if isinstance(activity, list) else []:
        if isinstance(entry, dict) and entry.get("after") == sha:
            before = entry.get("before")
            return str(before) if entry.get("activity_type") in _FAST_FORWARD and before else None
    return None


def gh_api(path: str) -> tuple[Any, str | None]:
    """`gh api`の応答のJSON。照会できなければ(None, 理由)。  pyfltr: allow-comment"""
    gh = shutil.which("gh")
    if gh is None:
        return None, "ghが無い"
    try:
        result = process_tree.run_with_timeout(
            [gh, "api", path],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"{type(error).__name__}: {error}"
    if result.returncode != 0:
        return None, result.stderr.strip()[-300:]
    try:
        return json.loads(result.stdout), None
    except ValueError as error:
        return None, f"応答を読めない: {error}"


ci_state: Callable[[pathlib.Path, str, str, str], tuple[CiState, str]] = github_ci_state
