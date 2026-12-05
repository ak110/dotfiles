"""公開・リリース・反映の作用の実行と、公開の機械検収。  pyfltr: allow-comment

担当（公開とリリースは`publication`の役割、反映は自由本文の`delegate`）を`atk agents start`で起動する。
検収は担当の申告を読まず、公開先の先端（`git fetch`の後の追跡参照）とCIの結果（`ci_state`）で決める。
`ci_state`はGitHubの公開APIを`gh api`で読む。試験は関数を差し替えて結果を与える。
反映のコマンドはここでは実行しない（担当が実行して所要時間・警告・失敗を観測する）。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any, Literal

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import children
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
_STOPPED = frozenset({"interrupted", "failed"})
_UNKNOWN = "unknown session"


def repository(target: str) -> config_settings.ConfiguredRepository:
    for item in config_settings.resolve_configured_repositories():
        if item.key == target:
            return item
    raise ValueError(f"巡回の対象に登録された公開先ではない: {target}")


def label(kind: m.PublicationKind) -> str:
    return kind.replace("_", "-")


def execute(effect: m.Effect, state: m.LoopState) -> Outcome:
    try:
        if isinstance(effect, m.StopSession):
            return stop(effect.session_id, state.scheduler_id)
        pub = state.publications.get(getattr(effect, "key", ""))
        if pub is None:
            return False, "公開が状態に無い"
        repo = repository(pub.target)
        if isinstance(effect, m.StartPublication):
            return _start(pub, repo, state.scheduler_id)
        if isinstance(effect, m.CheckPublication):
            return True, json.dumps(check(pub, repo), ensure_ascii=False)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return False, f"{type(error).__name__}: {error}"
    return False, f"公開の作用ではない: {effect.kind}"


def reconcile(effect: m.StartPublication, state: m.LoopState) -> Outcome | None:
    """起動の途中で止まった公開の担当をラベルで探す。見つからなければ起動し直させる。  pyfltr: allow-comment"""
    pub = state.publications.get(effect.key)
    if pub is None:
        return False, "公開が状態に無い"
    try:
        listed = children.json_output(children.atk(["agents", "list"], session_id=state.scheduler_id))
    except OSError, ValueError, subprocess.SubprocessError:
        return None
    for item in reversed(listed.get("sessions", [])):
        if item.get("label") == label(pub.kind) and item.get("status") == "running":
            return True, json.dumps({"session_id": item.get("session_id"), "expected": None})
    return None


def stop(session_id: str, scheduler_id: str) -> Outcome:
    target = json.dumps({"session_id": session_id})
    killed = children.atk(["agents", "kill", "--arguments", target], session_id=scheduler_id)
    stopped = children.atk(["agents", "stop", "--arguments", target], session_id=scheduler_id)
    return True, f"kill {children.tail(killed, 150)} / stop {children.tail(stopped, 150)}"


def _start(pub: m.Publication, repo: config_settings.ConfiguredRepository, session: str) -> Outcome:
    children.ensure_service(session)
    directory = loop_store.root() / "publications" / pub.key.replace(":", "-").replace("@", "-").replace("/", "-")
    directory.mkdir(parents=True, exist_ok=True)
    contract = directory / "work-contract.md"
    contract.write_text(_contract(pub), encoding="utf-8")
    expected = _local_head(repo) if pub.kind == "publish" else None
    arguments: dict[str, object] = {"cwd": str(repo.worktree), "label": label(pub.kind), "whole_contract_path": str(contract)}
    if pub.kind == "reflect":
        arguments |= {"mode": "delegate", "model_type": "chores", "prompt": reflect_prompt(pub)}
    else:
        arguments |= {
            "subagent_md_path": "publication",
            "extra_params": {"bump種別": "公開担当が判定", "プロジェクト固有の公開後の操作": publication_operations(pub)},
        }
    path = directory / f"start-{int(pub.since)}-{pub.attempts}.json"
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
            "保存の後は出力を切らずに読み、成功の行と保存先で保存を確かめ、同じ原稿を投入し直さない。",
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


def ended(state: m.LoopState, cursor: int) -> tuple[list[tuple[str, m.PublicationSessionEnded]], int]:
    """待機記録の読み位置より後の終了の行を、担当が作業中の公開の`PublicationSessionEnded`にする。  pyfltr: allow-comment"""
    working = _working(state)
    events: list[tuple[str, m.PublicationSessionEnded]] = []
    latest = cursor
    if not working:
        return events, latest
    for entry in children.agents_server().journal(state.scheduler_id):
        seq = entry.get("seq")
        if not isinstance(seq, int) or seq <= cursor:
            continue
        latest = max(latest, seq)
        for key in entry.get("keys", []):
            parts = str(key).split(":", 3)
            if parts[0] == "end" and len(parts) == 4 and parts[1] in working:
                body = m.PublicationSessionEnded(key=working[parts[1]], session_id=parts[1])
                events.append((f"publication_end:{key}", body))
    return events, latest


def gone(state: m.LoopState) -> list[tuple[str, m.PublicationSessionEnded]]:
    """止められたか消えた公開の担当を、終了として返す（待機記録に終了の行が残らないため）。  pyfltr: allow-comment"""
    events = []
    for session_id, key in _working(state).items():
        try:
            result = children.atk(["agents", "show", session_id], session_id=state.scheduler_id, timeout=60)
        except OSError, subprocess.SubprocessError:
            continue
        if result.returncode == 0:
            try:
                status = children.json_output(result).get("status")
            except ValueError:
                continue
            if status not in _STOPPED:
                continue
        elif _UNKNOWN not in result.stdout + result.stderr:
            continue
        events.append((f"publication_gone:{session_id}", m.PublicationSessionEnded(key=key, session_id=session_id)))
    return events


def _working(state: m.LoopState) -> dict[str, str]:
    return {pub.session_id: pub.key for pub in state.publications.values() if pub.session_id and pub.phase == "working"}
