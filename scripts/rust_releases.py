"""`rust/`のバイナリ（atk-launcherとstatusLine）のGitHub Releaseを、クレートのGitツリーのOIDを付けたタグで公開・照合する。

`needed`は配布物を作る要否を、`tags`は完全なReleaseがまだない公開の対象を、CIとReleaseのワークフローへ出力する。
`publish`は、成功したCIの実行が作った配布物の来歴を確かめて公開する。同じソースのReleaseがあれば何もしない。
ソースが同じなら同じタグになるため、公開のためにバージョン番号を変える作業はない。
CIのランナーの`python3`で依存を入れずに動かすため、標準ライブラリだけを使う。
"""

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import tempfile

from check_rejection import Check

_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "ak110/dotfiles")
_GUIDE = "https://github.com/ak110/dotfiles/blob/master/docs/development/operations-shell-statusline.md"
_DEVELOP = "develop"
_MASTER = "master"
_RELEASE_PREFIX = "release/"


@dataclasses.dataclass(frozen=True)
class Binary:
    crate: str
    title: str
    # `ci.yaml`の`common-ci-owner`の出力と、`needed`の出力の名前。 pyfltr: allow-comment(連動先)
    output: str
    # `ci.yaml`が配布物の成果物へ付ける名前の先頭。 pyfltr: allow-comment(連動先)
    artifact_prefix: str
    # `ci.yaml`が作り、`pytools/_internal/`の導入処理が取得する名前。 pyfltr: allow-comment(連動先)
    assets: tuple[str, ...]

    @property
    def source(self) -> str:
        return f"rust/{self.crate}"

    def tag(self, oid: str, *, develop: bool) -> str:
        return f"{self.crate}-develop-{oid}" if develop else f"{self.crate}-{oid}"


BINARIES = (
    Binary(
        "atk-launcher",
        "atk-launcher",
        "launcher_release",
        "atk-launcher-release-",
        ("atk-launcher-x86_64-unknown-linux-musl", "atk-launcher-x86_64-pc-windows-msvc.exe"),
    ),
    Binary(
        "claude-statusline",
        "claude-statusline",
        "statusline_release",
        "statusline-release-",
        ("claude-statusline-x86_64-unknown-linux-gnu", "claude-statusline-x86_64-pc-windows-msvc.exe"),
    ),
)


def _run(*argv: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False)


def _require(result: subprocess.CompletedProcess[str], operation: str) -> str:
    if result.returncode != 0:
        raise RuntimeError(f"{operation}に失敗した（終了コード{result.returncode}）: {result.stderr.strip()}")
    return result.stdout.strip()


def source_oid(repo: pathlib.Path, binary: Binary, revision: str) -> str:
    return _require(_run("git", "rev-parse", f"{revision}:{binary.source}", cwd=repo), f"{binary.source}のGitツリーの取得")


def release_problems(repo: pathlib.Path, binary: Binary, tag: str, *, prerelease: bool = False) -> list[str]:
    viewed = _run("gh", "release", "view", tag, "--repo", _REPOSITORY, "--json", "isDraft,isPrerelease,assets", cwd=repo)
    if viewed.returncode != 0:
        return [f"{tag}のReleaseを照会できない（未公開か照会の失敗）: {viewed.stderr.strip()}"]
    release = json.loads(viewed.stdout)
    problems = []
    if release["isDraft"]:
        problems.append(f"{tag}のReleaseが下書きのまま")
    if release["isPrerelease"] is not prerelease:
        problems.append(f"{tag}のReleaseが{'正式版' if prerelease else 'プレリリース'}")
    uploaded = {asset["name"] for asset in release["assets"] if asset.get("state", "uploaded") == "uploaded"}
    if missing := [name for name in binary.assets if name not in uploaded]:
        problems.append(f"{tag}のReleaseに配布物が無い: {' '.join(missing)}")
    return problems


def _published(repo: pathlib.Path, binary: Binary, *, develop: bool) -> bool:
    oid = source_oid(repo, binary, "HEAD")
    # リリースブランチは正式なReleaseを公開するため、develop用のプレリリースがあっても作る。
    # pyfltr: allow-comment(判断の理由)
    return not release_problems(repo, binary, binary.tag(oid, develop=False)) or (
        develop and not release_problems(repo, binary, binary.tag(oid, develop=True), prerelease=True)
    )


def needed(repo: pathlib.Path, ref: str) -> dict[str, bool]:
    develop = ref == f"refs/heads/{_DEVELOP}"
    return {binary.output: not _published(repo, binary, develop=develop) for binary in BINARIES}


def tags(repo: pathlib.Path, branch: str) -> list[dict[str, str]]:
    develop = branch == _DEVELOP
    # masterの未公開や不完全なReleaseも渡し、`publish`に理由を示して失敗させる。
    # pyfltr: allow-comment(判断の理由)
    return [
        {"crate": binary.crate, "tag": binary.tag(source_oid(repo, binary, "HEAD"), develop=develop)}
        for binary in BINARIES
        if not _published(repo, binary, develop=develop)
    ]


def _tag_exists(repo: pathlib.Path, tag: str) -> bool:
    result = _run("git", "ls-remote", "--exit-code", "origin", f"refs/tags/{tag}", cwd=repo)
    if result.returncode == 2:
        return False
    _require(result, f"タグ{tag}の照会")
    return True


def publish(repo: pathlib.Path, binary: Binary, *, branch: str, head: str, run_id: str) -> str:
    develop = branch == _DEVELOP
    if not develop and branch != _MASTER and not branch.startswith(_RELEASE_PREFIX):
        raise ValueError(Check.AUTHORITY.explain(f"配布物を公開する対象のブランチではない: {branch}"))
    oid = source_oid(repo, binary, head)
    tag = binary.tag(oid, develop=develop)
    if develop and not release_problems(repo, binary, stable := binary.tag(oid, develop=False)):
        return f"同じソースの正式版を使う: {stable}"
    viewed = _run("gh", "release", "view", tag, "--repo", _REPOSITORY, "--json", "isDraft,isPrerelease", cwd=repo)
    if viewed.returncode and viewed.stderr.strip() != "release not found":
        _require(viewed, f"{tag}の下書きの照会")
    existing = json.loads(viewed.stdout) if not viewed.returncode else None
    draft = existing is not None and existing["isDraft"] and existing["isPrerelease"] is develop
    if not draft and (existing is not None or _tag_exists(repo, tag)):
        if problems := release_problems(repo, binary, tag, prerelease=develop):
            raise RuntimeError("、".join(problems))
        return f"同じソースの配布物は公開済み: {tag}"
    if branch == _MASTER:
        # masterのCIは配布物をビルドしない。リリース手順はマージ前にリリースブランチで公開する。
        # pyfltr: allow-comment(判断の理由)
        raise RuntimeError(
            f"masterへ入ったソースのReleaseがマージ前に公開されていない: {tag}。"
            "リリースブランチのRelease Rust binariesの実行結果を確かめ、リリースブランチで公開してください。"
        )
    with tempfile.TemporaryDirectory() as directory:
        _download_and_create(
            repo, binary, tag, branch=branch, head=head, run_id=run_id, folder=pathlib.Path(directory), draft=draft
        )
    return f"公開した: {tag}"


def _download_and_create(
    repo: pathlib.Path, binary: Binary, tag: str, *, branch: str, head: str, run_id: str, folder: pathlib.Path, draft: bool
) -> None:
    pattern = f"{binary.artifact_prefix}*"
    download = ("gh", "run", "download", run_id, "--repo", _REPOSITORY, "--pattern", pattern, "--dir", str(folder))
    _require(_run(*download, cwd=repo), f"CIの実行{run_id}の配布物の取得")
    files = []
    for name in binary.assets:
        path = folder / f"{binary.artifact_prefix}{name}" / name
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f"CIの実行{run_id}に署名済みの配布物がない: {name}")
        verify = ("gh", "attestation", "verify", str(path), "--repo", _REPOSITORY, "--deny-self-hosted-runners")
        signer = ("--signer-workflow", f"{_REPOSITORY}/.github/workflows/ci.yaml")
        origin = ("--source-ref", f"refs/heads/{branch}", "--source-digest", head)
        _require(_run(*verify, *signer, *origin, cwd=repo), f"{name}のビルド来歴の検証")
        files.append(str(path))
    notes = (
        f"{binary.title}のLinux・Windows用バイナリ。\n\n"
        f"[ビルド来歴の検証手順]({_GUIDE}#{binary.crate}配布バイナリのビルド来歴を検証する)"
        f"・[証明一覧](https://github.com/{_REPOSITORY}/attestations)"
    )
    # リポジトリ全体の latest は、更新前のバージョンが使う最後の`statusline-v`のReleaseに残す。
    # pyfltr: allow-comment(判断の理由)
    options = ["--latest=false", *(["--prerelease"] if branch == _DEVELOP else [])]
    target = (tag, "--repo", _REPOSITORY)
    if not draft:
        create = ("gh", "release", "create", *target, "--draft", "--target", head)
        _require(_run(*create, *options, "--title", tag, "--notes", notes, cwd=repo), f"{tag}の下書きの作成")
    _require(_run("gh", "release", "upload", *target, *files, "--clobber", cwd=repo), f"{tag}の配布物の送信")
    edit = ("gh", "release", "edit", *target, "--draft=false", "--target", head)
    _require(_run(*edit, *options, cwd=repo), f"{tag}の公開")


def _write_output(values: dict[str, str]) -> None:
    text = "".join(f"{name}={value}\n" for name, value in values.items())
    print(text, end="")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("needed", help="HEADのソースの配布物をCIで作るかを、GITHUB_OUTPUTへ出す")
    build.add_argument("--ref", required=True, help="プッシュしたref（refs/heads/<branch>）")
    listed = commands.add_parser(
        "tags", help="完全なReleaseがまだないHEADのソースの公開タグを、ワークフローのmatrixとしてGITHUB_OUTPUTへ出す"
    )
    listed.add_argument("--branch", required=True, help="CIを起動したブランチ")
    release = commands.add_parser("publish", help="CIの実行が作った配布物を確かめて公開する。公開済みなら何もしない")
    release.add_argument("--crate", required=True, choices=[binary.crate for binary in BINARIES], help="公開するクレート")
    release.add_argument("--branch", required=True, help="CIを起動したブランチ（develop、release/<名前>、master）")
    release.add_argument("--head", required=True, help="CIが検証したコミットの完全OID")
    release.add_argument("--run-id", required=True, help="配布物を作ったCIの実行のID")
    args = parser.parse_args(argv)
    repo = pathlib.Path.cwd()
    try:
        if args.command == "needed":
            _write_output({name: str(value).lower() for name, value in needed(repo, args.ref).items()})
        elif args.command == "tags":
            _write_output({"releases": json.dumps(tags(repo, args.branch))})
        else:
            binary = next(binary for binary in BINARIES if binary.crate == args.crate)
            print(publish(repo, binary, branch=args.branch, head=args.head, run_id=args.run_id))
    except (OSError, RuntimeError, ValueError) as error:
        print(f"{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
