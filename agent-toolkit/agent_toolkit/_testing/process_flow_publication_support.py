"""公開前照合の通し試験（`agent_toolkit/_atk/process_flow_*e2e_test.py`）が共有する操作。  pyfltr: allow-comment"""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

from agent_toolkit._testing.process_flow_support import _Flow


def _check_publication(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[int, str, str]:
    return flow.atk(*_publication_args(flow, base, candidate, *args))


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


def _observation_resume(flow: _Flow, wi: str, commit: str, *, mode: str = "反映後の観測だけが残る") -> None:
    draft = flow.tmp / "resume.md"
    draft.write_text(
        f"## 反映後の観測の再開記録\n\n- 再開区分: {mode}\n- 実装commit: {commit}\n- 確認期限: 2099-01-01T00:00:00+09:00\n",
        encoding="utf-8",
    )
    flow.ok("wi", "edit", wi, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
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


def _pin(path: pathlib.Path) -> str:
    return f"{hashlib.sha256(path.read_bytes()).hexdigest()}:{path}"


def _proof(
    flow: _Flow,
    lane: dict[str, Any],
    wi: str,
    base: str,
    head: str,
    fixes: list[str],
    report: pathlib.Path,
    *,
    start: str | None = None,
    changed: str = "src/fix.py",
) -> str:
    """CI修正のレーンを照合する`--ci-fix`の入力を、根拠の各ファイルとともに作る。  pyfltr: allow-comment"""

    def source(filename: str, text: str) -> str:
        path = flow.tmp / filename
        path.write_text(text, encoding="utf-8")
        return _pin(path)

    proof = {
        "lane": lane["lane"],
        "repository": "github.com/test/repo",
        "ref": "refs/heads/main",
        "base": base,
        "head": head,
        "run": "111",
        "remote": source("remote", f"{base}\trefs/heads/main"),
        "prior": _pin(report),
        "analysis": source("analysis", f"原因分析結果: {base} run 111 job 112 failure 原因{base}\n修正認可根拠: {wi}"),
        "contract": source("contract", f"## 条項1\n\n- 出典: CI記録 111 job 112、{wi}\n"),
        "review": source(
            "review",
            f"状態: completed\nレビュー開始時点: {start or base}\nレビューHEAD: {head}\n未解決の指摘数: 0\n"
            f"条項1: 達成 — 根拠: {changed}:1",
        ),
        "fixes": [{"commit": commit, "cause": base, "jobs": ["112"], "clause": "条項1", "wis": [wi]} for commit in fixes],
    }
    return source("proof.json", json.dumps(proof))
