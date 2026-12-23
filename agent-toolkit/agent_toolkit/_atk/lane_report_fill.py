"""`atk lane report`の報告のうち、所有登録とGitから決まる欄を補う。  pyfltr: allow-comment

担当が書いた欄は変えない。
レビュー済みHEAD・検証・要約は、未レビューの変更や未実施の検証を見つける照合に使うため補わない。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._atk import lane_deferred, lane_records, lane_treatments
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._git import command as git_command
from agent_toolkit._plan.structure import is_agent_doc_target_file


def filled(record: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    # 割当の照会は登録の写しを書き換えるため、照合に使う登録と分ける。  pyfltr: allow-comment
    record = json.loads(json.dumps(record))
    result: dict[str, Any] = {"lane_id": record["lane"], **raw}
    if "head" not in result and (head := _lane_head(record)) is not None:
        result["head"] = head
    if result.get("phase") == "plan_ready" and "wis" not in result:
        allocated = lane_records.allocation(record)
        result["wis"] = allocated["remaining_wis"]
    integration = record.get("integration")
    if result.get("phase") == "integrated" and isinstance(integration, dict) and integration.get("phase") == "finalized":
        if "integrated_head" in integration:
            result.setdefault("integrated_head", integration["integrated_head"])
        given = result.get("outcome", {})
        if isinstance(given, dict) and integration.get("input"):
            result["outcome"] = {**_outcome(record, integration), **given}
    return result


def _lane_head(record: dict[str, Any]) -> str | None:
    """branchの先端で補うと、branchを外れた作業ツリーを見つける照合が効かないため、作業ツリーのHEADを使う。

    pyfltr: allow-comment
    """
    worktree = record.get("worktree")
    in_tree = isinstance(worktree, str) and pathlib.Path(worktree).is_dir()
    revision = "HEAD" if in_tree else f"refs/heads/{record['branch']}"
    completed = git_command.run(
        ["rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"],
        worktree if in_tree else record["repo"],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def _outcome(record: dict[str, Any], integration: dict[str, Any]) -> dict[str, Any]:
    rows = integration["input"]["wis"]
    repo = pathlib.Path(record["repo"])
    integrated_head = integration["integrated_head"]
    no_merge = integration["input"]["no_merge"]
    base = integration.get("new_base") or integration.get("verified_base")
    before = integration.get("target_head") or base
    observed = lane_deferred.observed_deferred_wis(lane_treatments.observable(rows), repo, integrated_head)
    deferred = [
        {"awi": name, "commit": commit}
        for name, (state, commit) in sorted(observed.items())
        if state == WI_STATE_PROCESSING and (no_merge or before is None or not lane_records.is_ancestor(repo, commit, before))
    ]
    changed = (
        []
        if no_merge or base is None
        else lane_records.git(repo, "diff", "--name-only", "--no-renames", "-z", base, integrated_head).split("\0")
    )
    return {
        "plans": [],
        "adopted": lane_treatments.of(rows, {"adopt"}),
        "rejected": lane_treatments.of(rows, {"reject"}),
        "deferred": deferred,
        "agent_docs": sorted({path for path in changed if path and is_agent_doc_target_file(path)}),
    }
