"""常駐が公開を担当する巡回先を決める。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._atk import config_repositories, config_settings, publisher


def repositories() -> dict[str, config_repositories.RepositoryEntry]:
    """ローカルに作業ツリーのある巡回先を返す。  pyfltr: allow-comment"""
    settings = config_settings.repository_settings(check_paths=False)
    return {repo: item for repo, item in settings.items() if item["process_loop"] and item.get("path")}


def responsible(repo: str) -> bool:
    """初回登録が済む前も監視を途切れさせない。  pyfltr: allow-comment"""
    owner = publisher.get_publisher(repo)
    return owner is None or owner == publisher.here()


def release_due_here() -> bool:
    try:
        return any(responsible(repo) for repo in repositories())
    except OSError, ValueError, RuntimeError:
        # 登録失敗は巡回時に報告する。照会不能で常駐まで止めない。  # pyfltr: allow-comment
        return False
