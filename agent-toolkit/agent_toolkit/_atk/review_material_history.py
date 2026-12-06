from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess

from agent_toolkit._atk.managed_temp.creation import create_output_temp
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import fixture_commit_scope, next_action
from agent_toolkit._git import command as git_command

_REPOSITORY_ENV = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)
_GIT_IDENTITY = ("-c", "user.name=review-eval", "-c", "user.email=review-eval@example.invalid", "-c", "commit.gpgsign=false")


@dataclasses.dataclass(frozen=True)
class MaterialHistory:
    repo: pathlib.Path
    base: str
    head: str


def _patch_path(path: pathlib.Path) -> pathlib.Path:
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"レビュー素材の差分を読めるファイルの絶対パスで指定する: {path}")
    return path.resolve(strict=True)


def materialize(base_diff: pathlib.Path, change_diff: pathlib.Path) -> MaterialHistory:
    base_patch = _patch_path(base_diff)
    change_patch = _patch_path(change_diff)
    environment = dict(os.environ)
    environment.pop(fixture_commit_scope.SCOPE_ENV, None)
    if overrides := [name for name in _REPOSITORY_ENV if name in environment]:
        raise ValueError(f"Gitの実体を指定する環境変数が設定されている: {', '.join(overrides)}")

    try:
        root = create_output_temp(fixture_commit_scope.REVIEW_HISTORY).resolve(strict=True)
    except ManagedTempError as error:
        raise RuntimeError(str(error)) from error
    repo = root / fixture_commit_scope.REVIEW_HISTORY
    repo.mkdir()

    def git(*args: str) -> str:
        try:
            result = git_command.run(
                [*_GIT_IDENTITY, *args], cwd=repo, env=environment, text=True, capture_output=True, recover_stale_lock=False
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"レビュー素材のGit {args[0]}が{error.timeout}秒の実行上限に達した: {repo}") from error
        if result.returncode:
            raise RuntimeError(f"レビュー素材のGit {args[0]}が終了{result.returncode}: {result.stderr.strip()}")
        return result.stdout.strip()

    def commit_patch(patch: pathlib.Path, message: str) -> str:
        git("apply", "--index", "--", str(patch))
        git("commit", "-q", "-m", message)
        return git("rev-parse", "HEAD")

    session_id = fixture_commit_scope.session(environment)
    if session_id:
        fixture_commit_scope.start(root, session_id, workspace=fixture_commit_scope.REVIEW_HISTORY)
        environment[fixture_commit_scope.SCOPE_ENV] = str(root)
    try:
        git("init", "-q")
        git_dir = repo / ".git"
        locations = git(
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
            "--git-path",
            "objects",
        ).splitlines()
        expected = [repo, git_dir, git_dir, git_dir / "objects"]
        if list(map(pathlib.Path, locations)) != expected or any(path.resolve(strict=True) != path for path in expected):
            raise ValueError(f"Gitの実体がレビュー素材の専用リポジトリではない: {repo}")

        base = commit_patch(base_patch, "変更前")
        head = commit_patch(change_patch, "変更後")
    finally:
        if session_id:
            fixture_commit_scope.end(root)
    return MaterialHistory(repo=repo, base=base, head=head)


def main() -> int:
    parser = argparse.ArgumentParser(description="基準と変更の差分を独立したレビュー用Gitの2つのcommitへ変換する。")
    parser.add_argument("base_diff", type=pathlib.Path, metavar="PATH", help="基準の差分ファイルの絶対パス")
    parser.add_argument("change_diff", type=pathlib.Path, metavar="PATH", help="変更の差分ファイルの絶対パス")
    args = parser.parse_args()
    try:
        result = materialize(args.base_diff, args.change_diff)
    except (OSError, RuntimeError, ValueError) as error:
        next_action.report_failure(
            str(error),
            next_action=(
                "差分ファイルの絶対パスと診断を確認してください。原因を直したら "
                "`atk run-script materialize-review-history -- <基準の差分ファイルの絶対パス> "
                "<変更の差分ファイルの絶対パス>` を実行してください。"
            ),
        )
        return 1
    print(json.dumps({"repo": str(result.repo), "base": result.base, "head": result.head}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
