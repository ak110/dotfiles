"""`atk lane report`の報告のうち、所有登録とGitから決まる欄を補う。  pyfltr: allow-comment

担当が書いた欄は変えない。
レビュー済みHEAD・検証・要約は、未レビューの変更や未実施の検証を見つける照合に使うため補わない。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._atk import lane_deferred, lane_integration_input, lane_integration_steps, lane_records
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
        result["wis"] = [name for name in allocated["lane_wis"] if name not in allocated["processed_wis"]]
    integration = record.get("integration")
    if result.get("phase") == "integrated" and isinstance(integration, dict) and integration.get("phase") == "finalized":
        if "integrated_head" in integration:
            result.setdefault("integrated_head", integration["integrated_head"])
        given = result.get("outcome", {})
        if isinstance(given, dict) and isinstance((integration.get("input") or {}).get("manifest"), dict):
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
    manifest = integration["input"]["manifest"]
    repo = pathlib.Path(record["repo"])
    integrated_head = integration["integrated_head"]
    decided: dict[str, list[str]] = {"adopt": [], "reject": []}
    for row in manifest["wis"]:
        for operation, names in decided.items():
            if any(lane_integration_steps.wi_operation(argv) == operation for argv in row["commands"]):
                names.append(row["name"])
    no_merge = integration["input"]["no_merge"]
    base = integration.get("new_base") or integration.get("verified_base")
    before = integration.get("target_head") or base
    processed = set(lane_integration_input.processed_wis(manifest))
    continued = {row["name"] for row in manifest["wis"] if row.get("partial_continue") is True}
    observed = lane_deferred.observed_deferred_wis(
        manifest, set(lane_records.allocation(record)["lane_wis"]), repo, integrated_head
    )
    deferred = [
        {"awi": name, "commit": commit}
        for name, (state, commit) in sorted(observed.items())
        if state == WI_STATE_PROCESSING
        and name not in processed | continued
        and (no_merge or before is None or not lane_records.is_ancestor(repo, commit, before))
    ]
    changed = (
        []
        if no_merge or base is None
        else lane_records.git(repo, "diff", "--name-only", "--no-renames", "-z", base, integrated_head).split("\0")
    )
    return {
        "plans": [row["name"] for row in manifest["plans"]],
        "adopted": decided["adopt"],
        "rejected": decided["reject"],
        "deferred": deferred,
        "agent_docs": sorted({path for path in changed if path and is_agent_doc_target_file(path)}),
    }
