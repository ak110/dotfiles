"""公開前照合の通し試験（`agent_toolkit/_atk/process_flow_*e2e_test.py`）が共有する操作。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import _Flow, _integrate, _manifest


def _check_publication(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[int, str, str]:
    return flow.atk(*_publication_args(flow, base, candidate, *args))


def _published(flow: _Flow, base: str, candidate: str, *args: str) -> dict[str, str]:
    """照合を通し、範囲のWIの処置をWI名から引ける形で返す。同じWIが2件出れば失敗させる。  pyfltr: allow-comment"""
    code, out, err = _check_publication(flow, base, candidate, *args)
    assert code == 0, err
    result = json.loads(out)
    assert (result["base"], result["candidate"]) == (base, candidate)
    wis = {row["name"]: row["settlement"] for row in result["wis"]}
    assert len(wis) == len(result["wis"])
    return wis


def _track(flow: _Flow, commit: str | None = None) -> str:
    """統合先の取得済み追跡refを`commit`（省くと現在の先端）へ置き、そのOIDを返す。  pyfltr: allow-comment"""
    oid = commit or git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", oid)
    return oid


def _start(flow: _Flow, *wis: str) -> None:
    flow.ok("wi", "start-processing", *wis, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")


def _finalize(flow: _Flow, lane: dict[str, Any], head: str, rows: list[dict[str, Any]], *args: str) -> str:
    """`commands`を持つ行だけを処置済みとして統合・最終化し、統合結果のOIDを返す。  pyfltr: allow-comment"""
    manifest = _manifest(flow, rows, processed_wis=[row["name"] for row in rows if row["commands"]])
    code, result, err = _integrate(flow, lane, head, manifest, *args)
    assert code == 0 and result["phase"] == "finalized", err
    return result["integrated_head"]


def _fix(lane: dict[str, Any], *wis: str, value: int = 2) -> str:
    """レーンへ修正commitを1件足し、`wis`のtrailerを付けてOIDを返す。  pyfltr: allow-comment"""
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "src" / "fix.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
    trailers = "".join(f"\nWI: {wi}" for wi in wis)
    return git_repository.commit_all(worktree, f"fix: 修正{value}" + (f"\n{trailers}" if wis else ""))


def _publication_args(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[str, ...]:
    return (
        "run-script",
        "check-lane-publication",
        "--",
        "--work-dir",
        str(flow.repo),
        "--branch",
        "main",
        "--repository",
        "github.com/test/repo",
        "--base",
        base,
        "--candidate",
        candidate,
        *args,
    )


def _publication_lane(flow: _Flow, first: str, *other: str) -> dict[str, Any]:
    return json.loads(
        flow.ok(
            "lane",
            "create",
            "--repo",
            str(flow.repo),
            "--base-branch",
            "main",
            "--lane",
            f"lane-{pathlib.Path(first).stem}",
            *[arg for wi in (first, *other) for arg in ("--wi", wi)],
        )
    )


def _observation_resume(flow: _Flow, wi: str, commit: str, *, resume: str = "observe", earliest: str = "unknown") -> None:
    draft = flow.tmp / "resume.md"
    draft.write_text("反映の後に確かめる条件", encoding="utf-8")
    times = ["--earliest", earliest, "--deadline", "2099-01-01T00:00:00+09:00"] if resume == "observe" else []
    values = ["--resume", resume, "--commit", commit, "--remaining-file", str(draft), "--plan", "計画なし", *times]
    flow.ok("wi", "record-observation", wi, *values, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")


def _integrated_report(
    flow: _Flow,
    owner: pathlib.Path,
    lane: str,
    head: str,
    deferred: str | None = None,
    commit: str = "",
    *others: tuple[str, str],
    integrated: str | None = None,
) -> pathlib.Path:
    """延期だけを持つ統合報告を保存する。

    `deferred`を省くと、処置も延期もない（CI修正だけの）統合の報告にする。  pyfltr: allow-comment
    """
    payload = {
        "lane_id": lane,
        "phase": "integrated",
        "head": head,
        "integrated_head": integrated or head,
        "summary": "観測の再開を残す",
        "outcome": {
            "plans": [],
            "adopted": [],
            "rejected": [],
            "deferred": [{"awi": name, "commit": oid} for name, oid in ((deferred, commit), *others) if name is not None],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    path = flow.tmp / "integrated.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    output = flow.ok("lane", "report", "--record", str(owner), "--file", str(path))
    return pathlib.Path(json.loads(output)["report"])
