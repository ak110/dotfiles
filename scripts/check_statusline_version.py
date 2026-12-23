#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
"""statusline（`rust/claude-statusline/`配下）のバージョンとタグの判定を1か所で持つ。  pyfltr: allow-comment

`release-statusline.yaml`は`rust/claude-statusline/`配下に公開済みの`master`との差分があるrelease branchに対して、
マージより前にタグ`statusline-v<version>`とGitHub Releaseを作成する。バージョンを据え置くと既存タグと衝突するため、
テストコードとテスト入力だけの変更、`Cargo.lock`だけの変更もバージョン更新の対象とする。

指定なしの起動（バージョン更新の検査）は、統合時の`pyfltr_precommit.py --integration`と、CIの`statusline-version` jobと
`rust-lint` job（developへのpush）が呼ぶ。ローカルでpyfltrの`statusline-version`を明示的に有効化して実行することもできる。

- 比較基点: 環境変数`BASE_SHA`があればその値、なければ`git fetch --no-tags origin master`の後の
  `git merge-base FETCH_HEAD <比較先>`とする
- 比較先: 環境変数`CURRENT_SHA`があればそのcommit、なければ作業ツリー（未commitの変更と未追跡ファイルを含む）とする。
  ローカル検証はcommit前にも実行されるため、作業ツリーを比較先にする
- 差分がなければ成功とし、差分があり基点と現在の`[package].version`が等しければ失敗とする
- `cargo metadata --locked`で`Cargo.lock`との整合を確かめ、`statusline-v<version>`タグがoriginに既にあれば失敗とする。
  ただしタグのcommitの`rust/claude-statusline/`が比較先と同一なら、release branchで公開済みの同じソースとして成功とする
  比較先がcommitなら、そのcommitの`rust/claude-statusline/`を一時ディレクトリへ取り出して確かめ、
  作業ツリーがどのcommitを指していても同じ判定にする

`release-statusline.yaml`は次の2つの指定で同じ判定を使い、結果を`--github-output`のファイルへ`key=value`行で追記する。
いずれも環境変数`CURRENT_SHA`（release branchの先端）を対象にし、
バージョンの据え置きは指定なしの起動が検査済みのため検査しない。

- `--release-prepare`: 比較基点を公開済みの`master`と`CURRENT_SHA`のmerge-baseとし、差分がなければ`changed=false`を書く。
  差分があれば`cargo metadata --locked`を確かめ、`changed=true`、`version`、`tag`を書く
- `--release-tag-state`: タグの有無を`tag_exists`へ書く。cargoを起動しない

release用の指定では、originから取得したタグのcommitの`rust/claude-statusline/`が`CURRENT_SHA`と異なる場合に失敗とする。
同じソースを指す既存タグは、Releaseの再実行かrelease branchへの追加のpushで作成済みのものとして受け入れる。

`git fetch`、`git ls-remote`および`cargo metadata`の失敗は成功扱いにせず、失敗した操作を標準エラーへ書いて
終了コード2で終える。ネットワークに到達できない環境で検査を黙って通過させないためである。
"""

from __future__ import annotations

import argparse
import collections.abc
import io
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import tomllib

from check_rejection import Check

_STATUSLINE_DIR = "rust/claude-statusline"
_MANIFEST = f"{_STATUSLINE_DIR}/Cargo.toml"
_DEFAULT_METADATA_COMMAND = (
    "mise",
    "exec",
    "--",
    "cargo",
    "metadata",
    "--locked",
    "--no-deps",
    "--format-version=1",
    "--manifest-path",
    _MANIFEST,
)


class CheckError(Exception):
    """検査の前提となる操作が失敗したことを表す。"""


def _git(repo_root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True, check=False)


def _require(result: subprocess.CompletedProcess[str], operation: str) -> str:
    if result.returncode != 0:
        raise CheckError(
            f"{operation}に失敗した（終了コード{result.returncode}）: {result.stderr.strip()}。"
            "Gitの接続・認証とCargoの依存導入を確認し、表示された原因を解消して同じ検証コマンドを再実行してください。"
        )
    return result.stdout.strip()


def _base_revision(repo_root: pathlib.Path, current: str | None) -> str:
    base_sha = os.environ.get("BASE_SHA", "")
    if base_sha:
        return base_sha
    _require(_git(repo_root, "fetch", "--no-tags", "origin", "master"), "git fetch --no-tags origin master")
    return _require(_git(repo_root, "merge-base", "FETCH_HEAD", current or "HEAD"), "git merge-base")


def _has_changes(repo_root: pathlib.Path, base: str, current: str | None) -> bool:
    revisions = [base, current] if current else [base]
    result = _git(repo_root, "diff", "--quiet", *revisions, "--", _STATUSLINE_DIR)
    if result.returncode == 1:
        return True
    _require(result, "git diff")
    if current:
        return False
    untracked = _require(_git(repo_root, "ls-files", "--others", "--exclude-standard", "--", _STATUSLINE_DIR), "git ls-files")
    return bool(untracked)


def _require_metadata(repo_root: pathlib.Path, metadata_command: collections.abc.Sequence[str], revision: str | None) -> None:
    """`revision`（省略時は作業ツリー）のstatuslineで`cargo metadata --locked`を確かめる。  pyfltr: allow-comment"""
    if revision is None:
        _require(
            subprocess.run(list(metadata_command), cwd=repo_root, capture_output=True, text=True, check=False),
            "cargo metadata --locked",
        )
        return
    with tempfile.TemporaryDirectory(prefix="statusline-metadata-") as temporary:
        archive = subprocess.run(
            ["git", "archive", "--format=tar", revision, "--", _STATUSLINE_DIR], cwd=repo_root, capture_output=True, check=False
        )
        if archive.returncode != 0:
            detail = archive.stderr.decode("utf-8", errors="replace").strip()
            raise CheckError(f"{revision}の{_STATUSLINE_DIR}の取り出しに失敗した（終了コード{archive.returncode}）: {detail}")
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(temporary, filter="data")
        manifest = str(pathlib.Path(temporary, _MANIFEST))
        command = [manifest if part == _MANIFEST else part for part in metadata_command]
        _require(
            subprocess.run(command, cwd=repo_root, capture_output=True, text=True, check=False),
            f"cargo metadata --locked（{revision}）",
        )


def _read_version(text: str) -> str:
    return str(tomllib.loads(text)["package"]["version"])


def check(
    repo_root: pathlib.Path, *, metadata_command: collections.abc.Sequence[str] = _DEFAULT_METADATA_COMMAND
) -> str | None:
    """検査を実行し、失敗理由を返す。成功時は`None`を返す。

    前提となる操作の失敗は`CheckError`を送出する。
    """
    current = os.environ.get("CURRENT_SHA") or None
    base = _base_revision(repo_root, current)
    if not _has_changes(repo_root, base, current):
        print("statuslineの変更がないため、バージョン検査を省略する。対応不要。")
        return None

    base_version = _read_version(_require(_git(repo_root, "show", f"{base}:{_MANIFEST}"), "基点のCargo.tomlの取得"))
    if current:
        current_version = _manifest_version_at(repo_root, current)
    else:
        current_version = _read_version((repo_root / _MANIFEST).read_text(encoding="utf-8"))
    if base_version == current_version:
        return "statuslineの変更にはCargo.tomlのバージョン更新が必要である。"

    _require_metadata(repo_root, metadata_command, current)

    tag = f"statusline-v{current_version}"
    tag_result = _git(repo_root, "ls-remote", "--exit-code", "--refs", "origin", f"refs/tags/{tag}")
    if tag_result.returncode == 0 and not _published_same_source(repo_root, tag, current):
        return (
            f"statuslineのバージョンに対応する既存タグがある: {tag}。"
            "rust/claude-statusline/Cargo.tomlのversionを未公開のバージョンへ上げ、"
            "同ディレクトリでcargo checkを実行してCargo.lockを更新してから再検査してください。"
        )
    if tag_result.returncode != 2:
        _require(tag_result, f"タグ{tag}の照会")
    return None


def _published_same_source(repo_root: pathlib.Path, tag: str, current: str | None) -> bool:
    """originのタグのcommitの`rust/claude-statusline/`が比較先（省略時は作業ツリー）と同一かを返す。  pyfltr: allow-comment"""
    _require(
        _git(repo_root, "fetch", "--no-tags", "--force", "origin", f"refs/tags/{tag}:refs/tags/{tag}"),
        f"git fetch origin refs/tags/{tag}",
    )
    return not _has_changes(repo_root, f"refs/tags/{tag}^{{commit}}", current)


def _manifest_version_at(repo_root: pathlib.Path, revision: str) -> str:
    return _read_version(_require(_git(repo_root, "show", f"{revision}:{_MANIFEST}"), f"{revision}のCargo.tomlの取得"))


def _release_tag_failure(repo_root: pathlib.Path, tag: str, current: str) -> tuple[str | None, bool]:
    """originのタグを取得し、`current`以外を指すタグの失敗理由とタグの有無を返す。"""
    _require(_git(repo_root, "fetch", "--tags", "--force", "origin"), "git fetch --tags origin")
    tagged = _git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
    # `--quiet`はタグがない場合だけ診断を出さずに終了1を返す。commit以外を指すタグ（終了1と診断）と
    # 参照の読取失敗（終了128）は不在として扱わず、前提の失敗としてリリースを止める。
    if tagged.returncode == 1 and not tagged.stderr.strip():
        return None, False
    _require(tagged, f"タグ{tag}の照会")
    current_commit = _require(_git(repo_root, "rev-parse", "--verify", f"{current}^{{commit}}"), "比較先commitの解決")
    if tagged.stdout.strip() != current_commit and _has_changes(repo_root, tagged.stdout.strip(), current_commit):
        return (
            f"既存タグが別のソースのcommitを指している: {tag}。タグを上書きせず、"
            "git ls-remote originと公開対象commitの情報を添えてリリース担当者へ報告してください。",
            True,
        )
    return None, True


def release_prepare(
    repo_root: pathlib.Path,
    current: str,
    *,
    metadata_command: collections.abc.Sequence[str] = _DEFAULT_METADATA_COMMAND,
) -> tuple[str | None, dict[str, str]]:
    """`current`を公開済みのmasterと比べてリリースの要否とバージョンを判定し、失敗理由と出力値を返す。  pyfltr: allow-comment"""
    base = _base_revision(repo_root, current)
    if not _has_changes(repo_root, base, current):
        print("statuslineの変更がないため、リリースを省略する。対応不要。")
        return None, {"changed": "false", "version": "", "tag": ""}
    _require_metadata(repo_root, metadata_command, current)
    version = _manifest_version_at(repo_root, current)
    tag = f"statusline-v{version}"
    failure, _ = _release_tag_failure(repo_root, tag, current)
    return failure, {"changed": "true", "version": version, "tag": tag}


def release_tag_state(repo_root: pathlib.Path, current: str) -> tuple[str | None, dict[str, str]]:
    """`current`のバージョンのタグがoriginにあるかを判定し、失敗理由と出力値を返す。"""
    tag = f"statusline-v{_manifest_version_at(repo_root, current)}"
    failure, exists = _release_tag_failure(repo_root, tag, current)
    return failure, {"tag_exists": "true" if exists else "false"}


def main(argv: collections.abc.Sequence[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="statuslineのバージョンとタグを判定する。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--release-prepare", action="store_true", help="リリースの要否とバージョンを判定する（release-statusline.yaml用）"
    )
    mode.add_argument(
        "--release-tag-state", action="store_true", help="バージョンのタグの有無を判定する（release-statusline.yaml用）"
    )
    parser.add_argument("--github-output", type=pathlib.Path, help="release用の判定結果を`key=value`行で追記するファイル")
    args = parser.parse_args(argv)
    release = args.release_prepare or args.release_tag_state
    if release and args.github_output is None:
        parser.error(Check.MISTAKE.explain("--release-prepareと--release-tag-stateには--github-outputが必要である"))

    toplevel = _git(pathlib.Path.cwd(), "rev-parse", "--show-toplevel")
    try:
        repo_root = pathlib.Path(_require(toplevel, "git rev-parse --show-toplevel"))
        if release:
            current = os.environ.get("CURRENT_SHA", "")
            if not current:
                raise CheckError(
                    Check.MISTAKE.explain("release用の判定には環境変数CURRENT_SHAへ対象commitを指定する必要がある")
                )
            if args.release_prepare:
                failure, outputs = release_prepare(repo_root, current)
            else:
                failure, outputs = release_tag_state(repo_root, current)
        else:
            failure, outputs = check(repo_root), {}
    except CheckError as error:
        print(str(error), file=sys.stderr)
        return 2
    if failure is not None:
        print(failure, file=sys.stderr)
        print(Check.MISTAKE, file=sys.stderr)
        return 1
    if release:
        with args.github_output.open("a", encoding="utf-8") as file:
            file.writelines(f"{key}={value}\n" for key, value in outputs.items())
    return 0


if __name__ == "__main__":
    sys.exit(main())
