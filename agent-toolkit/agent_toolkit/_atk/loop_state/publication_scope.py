"""常駐が公開を担当する巡回先を決める。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk.wi import branches
lazy from agent_toolkit._atk import merge_queue_settings


def repositories() -> dict[str, config_repositories.RepositoryEntry]:
    """ローカルに作業ツリーのある巡回先を返す。  pyfltr: allow-comment"""
    settings = config_settings.repository_settings(check_paths=False)
    return {repo: item for repo, item in settings.items() if item["process_loop"] and item.get("path")}


def responsible(repo: str) -> bool:
    """初回登録が済む前も監視を途切れさせない。  pyfltr: allow-comment"""
    owner = publisher.get_publisher(repo)
    return owner is None or owner == publisher.here()


def merge_queue_of(repo: str) -> tuple[str, merge_queue_settings.Settings] | None:
    """列を使うリポジトリの、統合先ブランチと設定。取得済みの統合先から読み、通信しない。  pyfltr: allow-comment"""
    item, settings = repositories().get(repo), branches.registry().get(repo)
    if item is None or settings is None:
        return None
    branch = settings.default_branch
    config = merge_queue_settings.settings(pathlib.Path(item["path"]), f"refs/remotes/origin/{branch}")
    return None if config is None else (branch, config)


def publishing_place() -> bool:
    """この場所が、場所の間で1回でよい仕事（GLATasks、公開投稿と単価表の照合など）を担うか。

    共有の公開担当の記録が全部同じ場所を指せばその場所、分かれていれば記録のファイル名の順で最初の場所が担う。
    記録がない時（1か所だけで動かす環境や初回登録の前）と読めない時は、仕事が誰にも行われない状態を避けるため、この場所が担うとする。
    pyfltr: allow-comment
    """
    try:
        owner = publishing_owner()
        return owner is None or owner == publisher.here()
    except OSError, ValueError:
        return True


def publishing_owner() -> publisher.Publisher | None:
    """場所の間で1回でよい仕事を担う場所。共有の公開担当の記録がなければNone。  pyfltr: allow-comment"""
    return next(iter(publisher.registered()), None)


def release_due_here() -> bool:
    try:
        return any(responsible(repo) for repo in repositories())
    except OSError, ValueError, RuntimeError:
        # 登録失敗は巡回時に報告する。照会不能で常駐まで止めない。  # pyfltr: allow-comment
        return False
