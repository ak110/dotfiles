"""待つcommitのCIの成否に数えない実行の種類。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import Any

# commitのpushと関係なく起動し、GitHubが既定の枝の先端に付けるevent。待つCIの成否を表さない。  pyfltr: allow-comment
# 次の資料で`GITHUB_SHA`が「Last commit on default branch」のもの。  pyfltr: allow-comment
# https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows  pyfltr: allow-comment
# 名指しで起動する`repository_dispatch`、`pull_request_target`と、知らないeventの失敗は見落とさない。  pyfltr: allow-comment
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
    """GitLabが枝の先端に付ける定時のパイプラインを外す。  pyfltr: allow-comment

    子は起動元で親を区別できないため、子を集める前に使う。
    """
    return [pipeline for pipeline in pipelines if pipeline.get("source") != "schedule"]
