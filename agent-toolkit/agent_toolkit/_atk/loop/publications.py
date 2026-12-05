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
from collections.abc import Callable, Iterable
from typing import Any, Literal

import yaml

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children, publication_rules, sessions
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.wi import process_loop_observe
from agent_toolkit._common import display_time
from agent_toolkit._git import command as git_command

Outcome = tuple[bool, str]
CiState = Literal["success", "pending", "failure", "unknown"]
_GIT_TIMEOUT = 120
_GITHUB = re.compile(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+)/([^/]+?)(?:\.git)?/?$")
_PASSED = frozenset({"success", "skipped", "neutral"})
_STOP_CONFIRM_SECONDS = 30
_NO_ROOT = "ルートsession対応を確認できません"
_WORKFLOWS = ".github/workflows"


def repository(target: str) -> config_settings.ConfiguredRepository:
    for item in config_settings.resolve_configured_repositories():
        if item.key == target:
            return item
    raise ValueError(f"巡回の対象に登録された公開先ではない: {target}")


def label(pub: m.Publication) -> str:
    """担当の会話のラベル。起動ごとの不変IDを含め、同じ鍵の前任や後任の会話と取り違えない。  pyfltr: allow-comment"""
    return f"publication-{pub.uid}"


def execute(op: m.PublicationOp, state: m.LoopState) -> m.PublicationOpFinished:
    """操作を1回実行する。同じラベルの担当がいれば起こさず、再実行も1件に収束する。  pyfltr: allow-comment"""
    if isinstance(op, m.StopSession):
        ok, detail = _guarded(lambda: stop(op.session_id, state.scheduler_id))
        return m.PublicationOpFinished(op=op.kind, session_id=op.session_id, ok=ok, detail=detail)
    pub = state.publications.get(op.key)
    if pub is None or pub.uid != op.pub_uid:
        ok, detail = False, "操作を決めた後に公開が閉じたか起こし直された"
    else:
        ok, detail = _guarded(lambda: _start(pub, state.scheduler_id))
    return m.PublicationOpFinished(op=op.kind, key=op.key, pub_uid=op.pub_uid, ok=ok, detail=detail)


def _guarded(action: Callable[[], Outcome]) -> Outcome:
    try:
        return action()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"


def observe(state: m.LoopState, now: float) -> list[tuple[str, m.PublicationObserved]]:
    """作業中と検収中の公開の実物を観測する。望む状態との差分になりうる観測だけを返す。  pyfltr: allow-comment"""
    found: list[tuple[str, m.PublicationObserved]] = []
    for pub in list(state.publications.values()):
        try:
            if pub.phase == "working":
                found.extend(_observe_session(pub, state))
            elif pub.phase == "verifying" and now - pub.checked_at >= _interval(pub):
                checked = m.PublicationCheck.model_validate(check(pub, repository(pub.target)))
                body = m.PublicationObserved(key=pub.key, pub_uid=pub.uid, session="ended", check=checked)
                found.append((f"publication:{pub.uid}:check:{int(now)}", body))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"公開{pub.key}を観測できない: {type(error).__name__}: {error}", flush=True)
    return found


def _interval(pub: m.Publication) -> float:
    # 反映の証拠はローカルの事実なので、担当の終了の直後に確かめる。  # pyfltr: allow-comment
    return 0 if pub.kind == "reflect" else publication_rules.VERIFY_INTERVAL_SECONDS


def _observe_session(pub: m.Publication, state: m.LoopState) -> list[tuple[str, m.PublicationObserved]]:
    session_id = pub.session_id
    status: str | None
    if session_id is None:
        if not pub.start_failed:
            # 起動の操作がまだ実行されていない。  # pyfltr: allow-comment
            return []
        labelled = _labelled(pub, state.scheduler_id)
        session_id, status = labelled if labelled else (None, None)
    else:
        status = sessions.status(session_id, state.scheduler_id)
    if session_id is None:
        session = "absent"
    elif status in sessions.ENDED:
        session = "ended" if status is not None else "absent"
    else:
        session = "running"
    if session == "running" and pub.session_id is not None:
        return []
    body = m.PublicationObserved(key=pub.key, pub_uid=pub.uid, session=session, session_id=session_id)
    failures = state.publication_failures.get(pub.fact("start"), 0)
    return [(f"publication:{pub.uid}:{session}:{session_id}:{failures}", body)]


def _labelled(pub: m.Publication, scheduler_id: str) -> tuple[str, str] | None:
    result = children.atk(["agents", "list", "--include-terminated"], session_id=scheduler_id, machine_output=True)
    if result.returncode != 0 and _NO_ROOT in result.stdout + result.stderr:
        # 最初の担当を起動するまで、スケジューラーのrootはagents_serverに無い。  # pyfltr: allow-comment
        return None
    listed = children.json_output(result)
    for item in reversed(listed.get("sessions", [])):
        if item.get("label") == label(pub) and item.get("session_id"):
            return str(item["session_id"]), str(item.get("status") or "")
    return None


def stop(session_id: str, scheduler_id: str) -> Outcome:
    """担当を止め、終了か消失を確かめてから成功を返す。  pyfltr: allow-comment"""
    target = json.dumps({"session_id": session_id})
    killed = children.atk(["agents", "kill", "--arguments", target], session_id=scheduler_id)
    deadline = time.monotonic() + _STOP_CONFIRM_SECONDS
    while (status := sessions.status(session_id, scheduler_id)) not in sessions.ENDED:
        if time.monotonic() >= deadline:
            return False, f"担当が止まっていない（{status}）: kill {children.tail(killed, 200)}"
        time.sleep(1.0)
    children.atk(["agents", "stop", "--arguments", target], session_id=scheduler_id)
    return True, f"担当の終了を確かめた（{status or '消失'}）"


def directory(pub: m.Publication) -> pathlib.Path:
    return loop_store.root() / "publications" / pub.key.replace(":", "-").replace("@", "-").replace("/", "-")


def evidence_path(pub: m.Publication) -> pathlib.Path:
    """反映の担当が書く証拠の所在。起動ごとのuidを含め、前の反映の証拠と取り違えない。  pyfltr: allow-comment"""
    return directory(pub) / f"reflect-{pub.uid}.json"


def _start(pub: m.Publication, session: str) -> Outcome:
    repo = repository(pub.target)
    cwd = repo.worktree
    if pub.kind == "publish":
        if pub.goal is None:
            return False, "公開の目標が無い"
        if problem := goal_problem(pub.goal):
            return False, f"統合先checkoutが公開の目標と一致しない: {problem}"
        cwd = pathlib.Path(pub.goal.checkout)
    children.ensure_service(session)
    if (found := _labelled(pub, session)) is not None:
        # 先の起動が届いていた。同じ公開の担当を二重に起こさない。  # pyfltr: allow-comment
        return True, found[0]
    folder = directory(pub)
    folder.mkdir(parents=True, exist_ok=True)
    contract = folder / "work-contract.md"
    contract.write_text(_contract(pub), encoding="utf-8")
    arguments: dict[str, object] = {"cwd": str(cwd), "label": label(pub), "whole_contract_path": str(contract)}
    if pub.kind == "reflect":
        evidence_path(pub).unlink(missing_ok=True)
        arguments |= {"mode": "delegate", "model_type": "chores", "prompt": reflect_prompt(pub)}
    else:
        arguments |= {
            "subagent_md_path": "publication",
            "extra_params": {"bump種別": "公開担当が判定", "プロジェクト固有の公開後の操作": publication_operations(pub)},
        }
    path = folder / f"start-{pub.uid}.json"
    path.write_text(json.dumps(arguments, ensure_ascii=False), encoding="utf-8")
    result = children.atk(["agents", "start", "--arguments-file", str(path)], session_id=session)
    if result.returncode != 0:
        return False, children.tail(result)
    return True, str(children.json_output(result)["session_id"])


def goal_problem(goal: m.PublishGoal) -> str | None:
    """統合先checkoutが目標のブランチと追跡先を持ち、目標のOIDを含むかを照合する。  pyfltr: allow-comment"""
    checkout = pathlib.Path(goal.checkout)
    branch_ref = f"refs/heads/{goal.branch}"
    if process_loop_observe.run_git(checkout, "symbolic-ref", "--quiet", "HEAD") != branch_ref:
        return f"{checkout}が{goal.branch}をcheckoutしていない"
    upstream = process_loop_observe.run_git(checkout, "rev-parse", "--symbolic-full-name", "@{upstream}")
    expected = f"refs/remotes/{goal.remote}/{_short(goal.ref)}"
    if upstream != expected:
        return f"{goal.branch}の追跡先が{upstream or '無し'}で、push先{expected}と一致しない"
    if process_loop_observe.run_git(checkout, "merge-base", "--is-ancestor", goal.oid, branch_ref) is None:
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
    return (
        f"{pub.note} {cutoff}対象プロジェクトのリリース手順（dotfilesは`.claude/skills/release-dotfiles`）を最後まで進める。"
        f"{_NO_REFLECT}他のホストへの反映が要る時は、ホストと残る操作を報告に残す。"
    )


def reflect_prompt(pub: m.Publication) -> str:
    goal = pub.goal
    target = f"{goal.remote}の{goal.ref}（{goal.oid}）" if goal else pub.target
    evidence = evidence_path(pub)
    return "\n".join(
        (
            f"常駐スケジューラーが{pub.target}の公開{target}を、公開先の先端とCIの成功で検収した。",
            "このホストの利用環境へ反映する。スケジューラーは反映のコマンドを実行しない。"
            "反映の不具合や遅さを、実行した担当が実物で観測して見つけるためである。",
            "1. 対象プロジェクトの規範（AGENTS.mdなど）が定める公開後の反映手順を探す（dotfilesでは`update-dotfiles`）。"
            f'手順が無ければ何もせず、証拠のファイル{evidence}へ{{"result": "no_procedure"}}を書いて終える。',
            "2. 手順のコマンドを実行し、開始と終了の時刻（所要時間）、終了コード、警告とエラーの行を記録する。",
            "3. 反映先の作業ツリー（手順が更新する作業ツリー。dotfilesでは主checkout）のHEADの完全OIDと、"
            "反映後に稼働中のバージョン（dotfilesでは`atk serve versions`）を確かめる。",
            f"4. 証拠のファイル{evidence}へ、次のJSONを1回だけ書く。"
            '{"result": "reflected", "checkout": "<反映先の作業ツリーの絶対パス>", "oid": "<そのHEADの完全OID>", '
            '"version": "<稼働中のバージョン>", "command": "<実行したコマンド>", '
            '"exit_code": <終了コード>, "seconds": <所要秒>}。'
            "スケジューラーは反映先のHEADが公開したcommitを含むことを実物で確かめ、届かなければ反映を閉じない。",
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
    return process_loop_observe.run_git(worktree, *args)


def check(pub: m.Publication, repo: config_settings.ConfiguredRepository) -> dict[str, str]:
    """公開先の先端とCI（反映は証拠と反映先の実物）で検収する。verdictはok・pending・failed。  pyfltr: allow-comment"""
    if pub.kind == "reflect":
        return check_reflect(pub)
    if pub.kind == "publish":
        if pub.goal is None:
            return {"verdict": "failed", "detail": "公開の目標が無い", "stage": "push"}
        return _check_publish(pub.goal)
    return _check_release(pub, repo)


def _remote_tip(worktree: pathlib.Path, remote: str, ref: str) -> tuple[str | None, str]:
    listed = git_command.run(
        ["ls-remote", "--quiet", remote, ref], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT
    )
    if listed.returncode != 0:
        return None, f"公開先{remote}を照会できない: {listed.stderr.strip()[-300:]}"
    tips = [line.split("\t", 1)[0] for line in listed.stdout.splitlines() if line.endswith(f"\t{ref}")]
    return (tips[0], "") if tips else (None, f"公開先{remote}に{ref}が無い")


def _check_publish(goal: m.PublishGoal) -> dict[str, str]:
    worktree = pathlib.Path(goal.checkout)
    tip, problem = _remote_tip(worktree, goal.remote, goal.ref)
    if tip is None:
        return {"verdict": "pending", "detail": problem}
    if tip != goal.oid and _git(worktree, "cat-file", "-e", f"{tip}^{{commit}}") is None:
        # 公開先が統合先の知らないcommitまで進んでいる。祖先の判定のために取得する。  # pyfltr: allow-comment
        git_command.run(["fetch", "--quiet", goal.remote], worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT)
    if tip != goal.oid and _git(worktree, "merge-base", "--is-ancestor", goal.oid, tip) is None:
        return {
            "verdict": "failed",
            "stage": "push",
            "detail": f"公開先{goal.remote}の{goal.ref}（{tip[:12]}）が公開元OID {goal.oid[:12]}を含まない",
        }
    return _with_ci(worktree, goal.remote, tip, _short(goal.ref), f"{goal.remote}の{goal.ref}")


def _check_release(pub: m.Publication, repo: config_settings.ConfiguredRepository) -> dict[str, str]:
    default = _git(repo.worktree, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if default is None:
        return {"verdict": "failed", "stage": "release", "detail": "公開先の既定ブランチ（origin/HEAD）を解決できない"}
    branch = default.removeprefix("origin/")
    tip, problem = _remote_tip(repo.worktree, "origin", f"refs/heads/{branch}")
    if tip is None:
        return {"verdict": "pending", "detail": problem}
    fetched = git_command.run(
        ["fetch", "--quiet", "origin"], repo.worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT
    )
    if fetched.returncode != 0:
        return {"verdict": "pending", "detail": f"公開先を取得できない: {fetched.stderr.strip()[-300:]}"}
    observed = process_loop_observe.observe_repository(repo)
    if pub.kind == "release" and pub.cutoff and observed.unreleased_at and observed.unreleased_at <= pub.cutoff:
        return {
            "verdict": "failed",
            "stage": "release",
            "detail": f"{default}へ未反映のcommitが便の締切より前に残る"
            f"（最古{display_time.format_display_time(observed.unreleased_at)}）",
        }
    if pub.kind == "urgent_release" and observed.unreleased_urgent:
        return {
            "verdict": "failed",
            "stage": "release",
            "detail": f"緊急便のWI {'、'.join(observed.unreleased_urgent)} が{default}へ未反映",
        }
    return _with_ci(repo.worktree, "origin", tip, branch, default)


def _with_ci(worktree: pathlib.Path, remote: str, tip: str, branch: str, where: str) -> dict[str, str]:
    state, detail = ci_state(worktree, remote, tip, branch)
    verdict = {"success": "ok", "unknown": "ok", "pending": "pending", "failure": "failed"}[state]
    return {"verdict": verdict, "stage": "ci", "detail": f"{where}の先端{tip[:12]}: {detail}", "tip": tip}


def check_reflect(pub: m.Publication) -> dict[str, str]:
    """反映の担当が書いた証拠を読み、反映先の作業ツリーのHEADが目標のOIDを含むことを実物で確かめる。  pyfltr: allow-comment"""
    path = evidence_path(pub)
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"verdict": "failed", "detail": f"反映の担当が証拠（{path}）を残さずに終わった"}
    except (OSError, ValueError) as error:
        return {"verdict": "failed", "detail": f"反映の証拠を読めない: {error}"}
    if not isinstance(evidence, dict):
        return {"verdict": "failed", "detail": "反映の証拠がJSONのオブジェクトでない"}
    if evidence.get("result") == "no_procedure":
        return {"verdict": "ok", "detail": "対象プロジェクトに反映手順が無い"}
    goal = pub.goal
    if goal is None or evidence.get("result") != "reflected":
        return {"verdict": "failed", "detail": f"反映の証拠の結果が不明（{str(evidence.get('result'))[:50]}）"}
    if evidence.get("exit_code") != 0:
        return {"verdict": "failed", "detail": f"反映のコマンドが終了コード{evidence.get('exit_code')}で終わった"}
    checkout = pathlib.Path(str(evidence.get("checkout") or ""))
    head = _git(checkout, "rev-parse", "--verify", "HEAD") if checkout.is_absolute() and checkout.is_dir() else None
    if head is None:
        return {"verdict": "failed", "detail": f"反映先の作業ツリー{checkout}のHEADを読めない"}
    if head != goal.oid and _git(checkout, "merge-base", "--is-ancestor", goal.oid, head) is None:
        return {"verdict": "failed", "detail": f"反映先{checkout}のHEAD {head[:12]}が目標{goal.oid[:12]}を含まない"}
    seconds = evidence.get("seconds")
    return {
        "verdict": "ok",
        "tip": head,
        "detail": f"反映先{checkout}のHEAD {head[:12]}が目標{goal.oid[:12]}を含む"
        f"（版{str(evidence.get('version') or '不明')[:80]}、所要{seconds}秒）",
    }


@dataclasses.dataclass(frozen=True)
class PushWorkflows:
    """ブランチへのpushで実行されるworkflow（required: 必ず実行される、optional: paths条件付き）。  pyfltr: allow-comment"""

    required: frozenset[str]
    optional: frozenset[str]


def push_workflows(worktree: pathlib.Path, sha: str, branch: str) -> PushWorkflows | None:
    """commitのworkflow定義を読む。workflowが無ければNone（CI定義なし）。  pyfltr: allow-comment"""
    listed = _git(worktree, "ls-tree", "--name-only", f"{sha}:{_WORKFLOWS}")
    if not listed:
        return None
    required, optional = set(), set()
    for name in listed.splitlines():
        if not name.endswith((".yml", ".yaml")):
            continue
        path = f"{_WORKFLOWS}/{name}"
        text = _git(worktree, "show", f"{sha}:{path}") or ""
        trigger = _push_trigger(text, branch)
        if trigger == "required":
            required.add(path)
        elif trigger == "optional":
            optional.add(path)
    return PushWorkflows(frozenset(required), frozenset(optional))


def _push_trigger(text: str, branch: str) -> Literal["required", "optional"] | None:
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return "optional"
    if not isinstance(document, dict):
        return "optional"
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
        return "optional"
    branches, ignored = push.get("branches"), push.get("branches-ignore")
    if branches is None and ignored is None and ("tags" in push or "tags-ignore" in push):
        return None
    if not _branch_selected(branch, branches, ignored):
        return None
    return "optional" if "paths" in push or "paths-ignore" in push else "required"


def _branch_selected(branch: str, branches: Any, ignored: Any) -> bool:
    if isinstance(branches, list):
        selected = False
        for pattern in map(str, branches):
            if pattern.startswith("!"):
                selected = selected and not _glob(pattern[1:]).fullmatch(branch)
            elif _glob(pattern).fullmatch(branch):
                selected = True
        return selected
    if isinstance(ignored, list):
        return not any(_glob(str(pattern)).fullmatch(branch) for pattern in ignored)
    return True


def _glob(pattern: str) -> re.Pattern[str]:
    """GitHub Actionsのブランチのフィルターの記法（`*`は`/`を除く、`**`は任意）を正規表現にする。  pyfltr: allow-comment"""
    parts = re.split(r"(\*\*|\*|\?)", pattern)
    table = {"**": ".*", "*": "[^/]*", "?": "."}
    return re.compile("".join(table.get(part, re.escape(part)) for part in parts))


def ci_verdict(runs: Iterable[dict[str, Any]], *, sha: str, branch: str, workflows: PushWorkflows) -> tuple[CiState, str]:
    """公開先ブランチへのpushのrunだけを数え、必須のworkflowが揃って全て成功した時だけ成功とする。  pyfltr: allow-comment"""
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("head_branch") != branch or run.get("event") != "push":
            continue
        path = str(run.get("path") or run.get("name") or "").partition("@")[0]
        if path not in latest or int(run.get("id") or 0) > int(latest[path].get("id") or 0):
            latest[path] = run
    missing = sorted(workflows.required - latest.keys())
    if missing:
        return "pending", f"{branch}へのpushのCIがまだ揃わない（未登録: {'、'.join(missing)}）"
    running = [str(run.get("name")) for run in latest.values() if run.get("status") != "completed"]
    if running:
        return "pending", f"CIが実行中（{'、'.join(running)}）"
    failed = [f"{run.get('name')}={run.get('conclusion')}" for run in latest.values() if run.get("conclusion") not in _PASSED]
    if failed:
        return "failure", f"CIが失敗した（{'、'.join(failed)}）"
    if not latest:
        return "success", f"{branch}へのpushで必ず実行されるworkflowが無い（paths条件付きのworkflowだけで、実行は無かった）"
    return "success", f"{branch}へのpushのCIが成功した（{'、'.join(sorted(str(run.get('name')) for run in latest.values()))}）"


def github_ci_state(worktree: pathlib.Path, remote: str, sha: str, branch: str) -> tuple[CiState, str]:
    url = _git(worktree, "config", "--get", f"remote.{remote}.url") or ""
    found = _GITHUB.match(url)
    if found is None:
        return "unknown", f"CIを照会できない公開先（{url or 'URL無し'}）。公開先の到達だけで検収した"
    workflows = push_workflows(worktree, sha, branch)
    if workflows is None:
        return "unknown", f"{sha[:12]}にCIの定義（{_WORKFLOWS}）が無い。公開先の到達だけで検収した"
    gh = shutil.which("gh")
    if gh is None:
        return "pending", "ghが無くCIを照会できない"
    owner, name = found.groups()
    result = subprocess.run(
        [gh, "api", f"repos/{owner}/{name}/actions/runs?head_sha={sha}&branch={branch}&event=push&per_page=100"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        return "pending", f"CIを照会できない: {result.stderr.strip()[-300:]}"
    try:
        runs = json.loads(result.stdout).get("workflow_runs", [])
    except (ValueError, AttributeError) as error:
        return "pending", f"CIの照会の応答を読めない: {error}"
    return ci_verdict(runs, sha=sha, branch=branch, workflows=workflows)


ci_state: Callable[[pathlib.Path, str, str, str], tuple[CiState, str]] = github_ci_state
