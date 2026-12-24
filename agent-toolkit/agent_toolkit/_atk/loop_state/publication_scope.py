"""常駐が公開を担当する巡回先を決める。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk.wi import branches
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._atk import merge_queue_settings

_ORIGIN = "refs/remotes/origin/"


class UndecidedTargetError(ValueError):
    """列を使うリポジトリの統合先を決められない。  pyfltr: allow-comment"""


def repositories() -> dict[str, config_repositories.RepositoryEntry]:
    """ローカルに作業ツリーのある巡回先を返す。  pyfltr: allow-comment"""
    settings = config_settings.repository_settings(check_paths=False)
    return {repo: item for repo, item in settings.items() if item["process_loop"] and item.get("path")}


def responsible(repo: str) -> bool:
    """初回登録が済む前も監視を途切れさせない。  pyfltr: allow-comment"""
    owner = publisher.get_publisher(repo)
    return owner is None or owner == publisher.here()


def merge_target(repo: str) -> str | None:
    """列の統合先ブランチ。系統の登録がなければ、作業ツリーのブランチの追跡先にする。  pyfltr: allow-comment

    `origin/HEAD`は、変更を入れる先と違うブランチを指すことがあるため、代わりに使わない。
    """
    if (settings := branches.registry().get(repo)) is not None:
        return settings.default_branch
    if (item := repositories().get(repo)) is None:
        return None
    argv = ["-C", item["path"], "rev-parse", "--symbolic-full-name", "@{u}"]
    found = git_command.run(argv, capture_output=True, text=True, check=False)
    ref = found.stdout.strip()
    return ref.removeprefix(_ORIGIN) if found.returncode == 0 and ref.startswith(_ORIGIN) else None


def merge_queue_of(repo: str) -> tuple[str, merge_queue_settings.Settings] | None:
    """列を使うリポジトリの、統合先ブランチと設定。取得済みの統合先から読み、通信しない。  pyfltr: allow-comment

    作業ツリーの版が列を使うのに統合先を決められない時は、列を使わない場合と区別するため`UndecidedTargetError`にする。
    """
    if (item := repositories().get(repo)) is None:
        return None
    path, branch = pathlib.Path(item["path"]), merge_target(repo)
    config = merge_queue_settings.settings(path, "HEAD" if branch is None else f"{_ORIGIN}{branch}")
    if config is None:
        return None
    if branch is None:
        raise UndecidedTargetError(
            f"列の統合先を決められない。{path}のブランチの追跡先を`git branch --set-upstream-to=origin/<統合先>`で決めるか、"
            f"`atk config repos set {repo} --branches <名前,名前> --default-branch <統合先>`で系統を登録する"
        )
    return branch, config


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
