"""公開前照合の2つの通し試験が共有する操作。

使う側は`process_flow_publication_e2e_test.py`と`process_flow_deferred_publication_e2e_test.py`。
pyfltr: allow-comment
"""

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
    deferred: str,
    commit: str,
    *others: tuple[str, str],
    integrated: str | None = None,
) -> pathlib.Path:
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
            "deferred": [{"awi": name, "commit": oid} for name, oid in ((deferred, commit), *others)],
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
