"""公開・リリース・反映の作用の実行と、公開の機械検収。  pyfltr: allow-comment

担当（公開とリリースは`publication`の役割、反映は自由本文の`delegate`）を`atk agents start`で起動する。
`observe`が周期ごとに担当の会話の有無と、検収中なら公開先の先端（`git fetch`の後の追跡参照）とCIの結果（`ci_state`）を観測し、
状態機械が望む状態と照合する。担当の申告は読まない。
`ci_state`はGitHubの公開APIを`gh api`で読む。試験は関数を差し替えて結果を与える。
反映のコマンドはここでは実行しない（担当が実行して所要時間・警告・失敗を観測する）。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Any, Literal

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


def repository(target: str) -> config_settings.ConfiguredRepository:
    for item in config_settings.resolve_configured_repositories():
        if item.key == target:
            return item
    raise ValueError(f"巡回の対象に登録された公開先ではない: {target}")


def label(pub: m.Publication) -> str:
    """担当の会話のラベル。起動ごとの不変IDを含め、同じ鍵の前任や後任の会話と取り違えない。  pyfltr: allow-comment"""
    return f"publication-{pub.uid}"


def execute(effect: m.Effect, state: m.LoopState) -> Outcome:
    try:
        if isinstance(effect, m.StopSession):
            return stop(effect.session_id, state.scheduler_id)
        pub = state.publications.get(getattr(effect, "key", ""))
        if pub is None or not isinstance(effect, m.StartPublication) or pub.uid != effect.pub_uid:
            return False, "積んだ後に公開が閉じたか起こし直されたため実行しない"
        return _start(pub, repository(pub.target), state.scheduler_id)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"


def reconcile(effect: m.StartPublication, state: m.LoopState) -> Outcome | None:
    """起動の途中で止まった公開の担当を不変IDのラベルで探す。見つからなければ次の観測で起こし直す。  pyfltr: allow-comment"""
    pub = state.publications.get(effect.key)
    if pub is None or pub.uid != effect.pub_uid:
        return False, "公開が状態に無い"
    try:
        found = _labelled(pub, state.scheduler_id)
    except OSError, ValueError, subprocess.SubprocessError:
        found = None
    if found is None:
        return False, "起動の途中で止まった。次の観測で担当がいなければ起こし直す"
    return True, json.dumps({"session_id": found[0], "expected": None})


def observe(state: m.LoopState, now: float) -> list[tuple[str, m.PublicationObserved]]:
    """作業中と検収中の公開の実物を観測する。望む状態との差分になりうる観測だけを返す。  pyfltr: allow-comment"""
    found: list[tuple[str, m.PublicationObserved]] = []
    for pub in list(state.publications.values()):
        try:
            if pub.phase == "working":
                found.extend(_observe_session(pub, state))
            elif pub.phase == "verifying" and now - pub.checked_at >= publication_rules.VERIFY_INTERVAL_SECONDS:
                checked = m.PublicationCheck.model_validate(check(pub, repository(pub.target)))
                body = m.PublicationObserved(key=pub.key, pub_uid=pub.uid, session="ended", check=checked)
                found.append((f"publication:{pub.uid}:check:{int(now)}", body))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"公開{pub.key}を観測できない: {type(error).__name__}: {error}", flush=True)
    return found


def _observe_session(pub: m.Publication, state: m.LoopState) -> list[tuple[str, m.PublicationObserved]]:
    session_id = pub.session_id
    status: str | None
    if session_id is None:
        if publication_rules.starting(state, pub.uid):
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
    return [(f"publication:{pub.uid}:{session}:{session_id}:{pub.attempts}", body)]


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


def _start(pub: m.Publication, repo: config_settings.ConfiguredRepository, session: str) -> Outcome:
    children.ensure_service(session)
    if (found := _labelled(pub, session)) is not None:
        # 先の起動が届いていた。同じ公開の担当を二重に起こさない。  # pyfltr: allow-comment
        return True, json.dumps({"session_id": found[0], "expected": _local_head(repo) if pub.kind == "publish" else None})
    directory = loop_store.root() / "publications" / pub.key.replace(":", "-").replace("@", "-").replace("/", "-")
    directory.mkdir(parents=True, exist_ok=True)
    contract = directory / "work-contract.md"
    contract.write_text(_contract(pub), encoding="utf-8")
    expected = _local_head(repo) if pub.kind == "publish" else None
    arguments: dict[str, object] = {"cwd": str(repo.worktree), "label": label(pub), "whole_contract_path": str(contract)}
    if pub.kind == "reflect":
        arguments |= {"mode": "delegate", "model_type": "chores", "prompt": reflect_prompt(pub)}
    else:
        arguments |= {
            "subagent_md_path": "publication",
            "extra_params": {"bump種別": "公開担当が判定", "プロジェクト固有の公開後の操作": publication_operations(pub)},
        }
    path = directory / f"start-{pub.uid}-{pub.attempts}.json"
    path.write_text(json.dumps(arguments, ensure_ascii=False), encoding="utf-8")
    result = children.atk(["agents", "start", "--arguments-file", str(path)], session_id=session)
    if result.returncode != 0:
        return False, children.tail(result)
    started = children.json_output(result)
    return True, json.dumps({"session_id": started["session_id"], "expected": expected})


_NO_REFLECT = (
    "このホストの利用環境への反映（dotfilesの`update-dotfiles`など）はしない。"
    "スケジューラーが公開先の先端とCIの結果を確かめた後に、反映の担当を別に起動する。"
)


def publication_operations(pub: m.Publication) -> str:
    if pub.kind == "publish":
        return f"なし。統合先の現在の先端を通常どおり公開する。{_NO_REFLECT}"
    cutoff = f"締切{display_time.format_display_time(pub.cutoff)}。" if pub.cutoff else ""
    return (
        f"{pub.note} {cutoff}対象プロジェクトのリリース手順（dotfilesは`.claude/skills/release-dotfiles`）を最後まで進める。"
        f"{_NO_REFLECT}他のホストへの反映が要る時は、ホストと残る操作を報告に残す。"
    )


def reflect_prompt(pub: m.Publication) -> str:
    return "\n".join(
        (
            f"常駐スケジューラーが{pub.target}の公開を、公開先の先端とCIの成功で検収した（{pub.trigger}）。",
            "このホストの利用環境へ反映する。スケジューラーは反映のコマンドを実行しない。"
            "反映の不具合や遅さを、実行した担当が実物で観測して見つけるためである。",
            "1. 対象プロジェクトの規範（AGENTS.mdなど）が定める公開後の反映手順を探す（dotfilesでは`update-dotfiles`）。"
            "手順が無ければ何もせず「反映手順なし」と返す。",
            "2. 手順のコマンドを実行し、開始と終了の時刻（所要時間）、終了コード、警告とエラーの行を記録する。",
            "3. 失敗、警告、通常より明らかに遅い所要（目安は5分超）があれば、"
            "原因の手がかり（該当する出力の行と所要時間）を添えて"
            "`agent-toolkit:draft-wi`の手順でAWIを1件だけ起票する。正常なら起票しない。"
            "保存の後は出力を全文読み、成功の行と保存先で保存を確かめ、同じ原稿を投入し直さない。",
            "4. 反映後に稼働中のバージョン（dotfilesでは`atk serve versions`）を確かめる。",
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


def _git(repo: config_settings.ConfiguredRepository, *args: str) -> str | None:
    return process_loop_observe.run_git(repo.worktree, *args)


def _local_head(repo: config_settings.ConfiguredRepository) -> str | None:
    branch = process_loop_observe.public_branch(repo)
    return _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}") if branch else None


def check(pub: m.Publication, repo: config_settings.ConfiguredRepository) -> dict[str, str]:
    """公開先の先端とCIの結果で検収する。verdictはok・pending・failedのどれか。  pyfltr: allow-comment"""
    fetched = git_command.run(
        ["fetch", "--quiet", "origin"], repo.worktree, capture_output=True, text=True, timeout=_GIT_TIMEOUT
    )
    if fetched.returncode != 0:
        return {"verdict": "pending", "detail": f"公開先を取得できない: {fetched.stderr.strip()[-300:]}"}
    if pub.kind == "publish":
        branch = process_loop_observe.public_branch(repo)
        tip = _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}") if branch else None
        expected = pub.expected or _local_head(repo)
        if tip is None or expected is None:
            return {"verdict": "failed", "detail": f"公開先origin/{branch}か統合先の先端を解決できない"}
        if _git(repo, "merge-base", "--is-ancestor", expected, tip) is None:
            return {
                "verdict": "failed",
                "detail": f"公開先origin/{branch}（{tip[:12]}）が統合先の先端{expected[:12]}を含まない",
            }
        where = f"origin/{branch}"
    else:
        default = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        tip = _git(repo, "rev-parse", "--verify", f"refs/remotes/{default}") if default else None
        if tip is None:
            return {"verdict": "failed", "detail": "公開先の既定ブランチ（origin/HEAD）を解決できない"}
        observed = process_loop_observe.observe_repository(repo)
        if pub.kind == "release" and pub.cutoff and observed.unreleased_at and observed.unreleased_at <= pub.cutoff:
            return {
                "verdict": "failed",
                "detail": f"{default}へ未反映のcommitが便の締切より前に残る"
                f"（最古{display_time.format_display_time(observed.unreleased_at)}）",
            }
        if pub.kind == "urgent_release" and observed.unreleased_urgent:
            return {"verdict": "failed", "detail": f"緊急便のWI {'、'.join(observed.unreleased_urgent)} が{default}へ未反映"}
        where = str(default)
    state, detail = ci_state(repo, tip)
    verdict = {"success": "ok", "unknown": "ok", "pending": "pending", "failure": "failed"}[state]
    return {"verdict": verdict, "detail": f"{where}の先端{tip[:12]}: {detail}", "tip": tip}


def github_ci_state(repo: config_settings.ConfiguredRepository, sha: str) -> tuple[CiState, str]:
    url = _git(repo, "config", "--get", "remote.origin.url") or ""
    found = _GITHUB.match(url)
    gh = shutil.which("gh")
    if found is None:
        return "unknown", f"CIを照会できない公開先（{url or 'URL無し'}）。公開先の到達だけで検収した"
    if gh is None:
        return "pending", "ghが無くCIを照会できない"
    owner, name = found.groups()
    result = subprocess.run(
        [gh, "api", f"repos/{owner}/{name}/actions/runs?head_sha={sha}&per_page=100"],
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
        runs = [run for run in json.loads(result.stdout).get("workflow_runs", []) if run.get("head_sha") == sha]
    except (ValueError, AttributeError) as error:
        return "pending", f"CIの照会の応答を読めない: {error}"
    return summarize_runs(runs)


def summarize_runs(runs: list[dict[str, Any]]) -> tuple[CiState, str]:
    """同じcommitのGitHub Actionsのrunの一覧から、CIの結果を決める。  pyfltr: allow-comment"""
    if not runs:
        return "pending", "CIの実行がまだ無い"
    running = [run["name"] for run in runs if run.get("status") != "completed"]
    if running:
        return "pending", f"CIが実行中（{'、'.join(running)}）"
    failed = [f"{run['name']}={run.get('conclusion')}" for run in runs if run.get("conclusion") not in _PASSED]
    if failed:
        return "failure", f"CIが失敗した（{'、'.join(failed)}）"
    return "success", f"CIが成功した（{'、'.join(sorted({str(run['name']) for run in runs}))}）"


ci_state: Callable[[config_settings.ConfiguredRepository, str], tuple[CiState, str]] = github_ci_state
