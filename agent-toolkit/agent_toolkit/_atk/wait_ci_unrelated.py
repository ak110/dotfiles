from __future__ import annotations

from typing import Any

GITHUB_EVENTS = frozenset(
    {
        "branch_protection_rule",
        "check_run",
        "check_suite",
        "delete",
        "discussion",
        "discussion_comment",
        "fork",
        "gollum",
        "image_version",
        "issue_comment",
        "issues",
        "label",
        "milestone",
        "public",
        "schedule",
        "status",
        "watch",
        "workflow_run",
    }
)


def without_scheduled(pipelines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [pipeline for pipeline in pipelines if pipeline.get("source") != "schedule"]
