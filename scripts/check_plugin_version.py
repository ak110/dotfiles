#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""masterへの反映で配布プラグインのバージョンが上がっていることを確かめる。  pyfltr: allow-comment

対象は`.claude-plugin/marketplace.json`の`plugins[]`が`source`で指すプラグイン（agent-toolkit、agent-basics）である。
master向けのPRとmasterへのpushで、配布物に差分があれば配布するバージョンが上がっていることを確かめる。
差分の判定は `.claude/skills/agent-toolkit-edit/SKILL.md`「配布時の採番」と一致させる。

CIでは比較基点を`BASE_SHA`、マージ候補またはpushしたcommitを`CURRENT_SHA`で指定する。
手元で明示的に検査する場合は、既定でorigin/masterの最新の先端と作業ツリーを比較する。
pre-pushは全refで非公開語を照合し、masterの非削除行でバージョンを検査する。
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Iterable

import verification_records
from check_rejection import Check

_MARKETPLACE = ".claude-plugin/marketplace.json"
_MANIFEST = ".claude-plugin/plugin.json"
_ZERO_OID = re.compile(r"0+")
_REVIEW_STATIC_EXEMPT_BRANCHES = frozenset({"develop", "master", "main"})
_REVIEW_STATIC_EXEMPT_PREFIXES = ("release/", "ci-candidate/")


class CheckError(Exception):
    """検査の前提となる操作が失敗したことを表す。"""


def _git(repo_root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo_root, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False
    )


def _require(result: subprocess.CompletedProcess[str], operation: str) -> str:
    if result.returncode != 0:
        raise CheckError(
            f"{operation}に失敗した（終了コード{result.returncode}）: {result.stderr.strip()}。"
            "表示された原因（Gitの接続・認証、比較基点の指定、upstreamの設定）を解消して同じ検証コマンドを再実行してください。"
        )
    return result.stdout.strip()


def _plugins(repo_root: pathlib.Path, current: str | None = None) -> list[tuple[str, str]]:
    try:
        text = (
            _require(_git(repo_root, "show", f"{current}:{_MARKETPLACE}"), f"比較先の{_MARKETPLACE}の取得")
            if current is not None
            else (repo_root / _MARKETPLACE).read_text(encoding="utf-8")
        )
        data = json.loads(text)
    except (OSError, ValueError) as error:
        raise CheckError(
            f"{_MARKETPLACE}を読めない: {error}。JSONとして読める内容へ直して同じ検証コマンドを再実行してください"
        ) from error
    entries = data.get("plugins", []) if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("name"), str) for entry in entries
    ):
        raise CheckError(
            Check.MISTAKE.explain(
                f"{_MARKETPLACE}の`plugins`が、`name`を持つエントリの配列ではない。"
                "各エントリへ`name`と`source`を書いて同じ検証コマンドを再実行してください"
            )
        )
    plugins = []
    for entry in entries:
        source = entry.get("source")
        if not isinstance(source, str) or not source.startswith("./"):
            raise CheckError(
                Check.MISTAKE.explain(
                    f"{_MARKETPLACE}の`{entry.get('name')}`の`source`がリポジトリ内の相対パスではない: {source!r}。"
                    f"`source`を`./<プラグインのディレクトリ>`の形へ直して同じ検証コマンドを再実行してください"
                )
            )
        plugins.append((str(entry["name"]), source.removeprefix("./").rstrip("/")))
    if not plugins:
        raise CheckError(
            Check.MISTAKE.explain(
                f"{_MARKETPLACE}に`plugins[]`が無い。配布プラグインのエントリを`plugins[]`へ戻して同じ検証コマンドを再実行してください"
            )
        )
    return plugins


def _commit(repo_root: pathlib.Path, revision: str, operation: str) -> str:
    return _require(_git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"), operation)


def _base_revision(repo_root: pathlib.Path) -> str:
    base_sha = os.environ.get("BASE_SHA", "")
    if base_sha:
        if _ZERO_OID.fullmatch(base_sha):
            raise CheckError(
                Check.MISTAKE.explain(
                    "BASE_SHAが全0のOIDで、比較する公開済みcommitが無い（新規ブランチのpushなど）。"
                    "BASE_SHAへ公開先の直前の公開済みcommitを指定して再実行してください"
                )
            )
        return _commit(repo_root, base_sha, f"BASE_SHA（{base_sha}）の解決")
    _require(_git(repo_root, "fetch", "--no-tags", "origin", "refs/heads/master"), "公開済みmasterの取得")
    return _commit(repo_root, "FETCH_HEAD", "取得したmasterの先端の解決")


def _changed_files(repo_root: pathlib.Path, base: str, current: str | None, root: str) -> list[str]:
    revisions = [base, current] if current else [base]
    names = _require(_git(repo_root, "diff", "--name-only", "-z", *revisions, "--", root), "git diff").split("\0")
    if not current:
        untracked = _require(_git(repo_root, "ls-files", "-z", "--others", "--exclude-standard", "--", root), "git ls-files")
        names.extend(untracked.split("\0"))
    return sorted({name for name in names if name and not name.endswith("_test.py")})


def _version(text: str, source: str) -> str:
    try:
        version = json.loads(text)["version"]
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError(Check.MISTAKE.explain("major.minor.patchの3つの数が必要"))
        return version
    except (ValueError, KeyError, TypeError) as error:
        raise CheckError(
            Check.MISTAKE.explain(
                f"{source}の`version`を読めない: {error}。"
                f"{source}がJSONとして読めて`version`の文字列を持つよう直してから同じ検証コマンドを再実行してください"
            )
        ) from error


def _version_numbers(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def check(repo_root: pathlib.Path, *, base: str | None = None, current: str | None = None) -> list[str]:
    """検査を実行し、バージョンを据え置いたプラグインごとの失敗理由を返す。

    前提となる操作の失敗は`CheckError`を送出する。
    """
    current = current if current is not None else os.environ.get("CURRENT_SHA") or None
    if current is not None:
        current = _commit(repo_root, current, f"CURRENT_SHA（{current}）の解決")
    if base is None:
        base = _base_revision(repo_root)
    elif _ZERO_OID.fullmatch(base):
        raise CheckError(
            Check.MISTAKE.explain("新規refの公開済み基点が無い。既存の公開先へ送るか、公開先の初回作成を別に扱ってください")
        )
    else:
        base = _commit(repo_root, base, "push前のリモート先端の解決")
    failures = []
    for name, root in _plugins(repo_root, current):
        changed = _changed_files(repo_root, base, current, root)
        if not changed:
            continue
        manifest = f"{root}/{_MANIFEST}"
        base_version = _version(_require(_git(repo_root, "show", f"{base}:{manifest}"), f"基点の{manifest}の取得"), manifest)
        if current is None:
            try:
                text = (repo_root / manifest).read_text(encoding="utf-8")
            except OSError as error:
                raise CheckError(
                    f"作業ツリーの{manifest}を読めない: {error}。"
                    "プラグインのディレクトリを削除・移動した場合は`.claude-plugin/marketplace.json`も合わせて直し、"
                    "同じ検証コマンドを再実行してください"
                ) from error
            current_version = _version(text, manifest)
        else:
            current_version = _version(
                _require(_git(repo_root, "show", f"{current}:{manifest}"), f"比較先の{manifest}の取得"), manifest
            )
        if _version_numbers(current_version) <= _version_numbers(base_version):
            listed = "、".join(changed[:5]) + (f"ほか{len(changed) - 5}件" if len(changed) > 5 else "")
            failures.append(
                f"{name}の配布物に差分があるがバージョンが公開済みの{base_version}を上回っていない"
                f"（現在: {current_version}、{listed}）。"
                f"`uv run --frozen python scripts/agent_toolkit_bump.py --plugin {name} <patch|minor|major>` の "
                "`<patch|minor|major>` を変更に合う種別（修正はpatch、機能追加はminor、明示指定があるときだけmajor）に"
                "置き換えてリポジトリのルートで実行してください。更新したファイルをコミットしてから再検査してください。"
            )
    return failures


def _integration_refs(repo_root: pathlib.Path) -> list[str]:
    refs: list[str] = []
    for ref in ("refs/heads/develop", "refs/remotes/origin/develop"):
        if _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0:
            refs.append(ref)
    return refs


def _is_ancestor(repo_root: pathlib.Path, ancestor: str, descendant: str) -> bool:
    return _git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _check_review_static_push(repo_root: pathlib.Path, local_oid: str, remote_ref: str) -> str | None:
    if not remote_ref.startswith("refs/heads/") or _ZERO_OID.fullmatch(local_oid):
        return None
    branch = remote_ref.removeprefix("refs/heads/")
    if branch in _REVIEW_STATIC_EXEMPT_BRANCHES or branch.startswith(_REVIEW_STATIC_EXEMPT_PREFIXES):
        return None
    integration_refs = _integration_refs(repo_root)
    if any(_is_ancestor(repo_root, local_oid, ref) for ref in integration_refs):
        return None
    bases = verification_records.matching_review_static_bases(repo_root, local_oid)
    valid = any(
        base != local_oid
        and _is_ancestor(repo_root, base, local_oid)
        and any(_is_ancestor(repo_root, base, ref) for ref in integration_refs)
        for base in bases
    )
    if valid:
        return None
    return (
        f"{remote_ref}: commit {local_oid[:12]} に対する--review-staticの有効な成功記録が無い"
        "（基点が統合先に含まれる成功記録が必要）。"
        "`uv run --frozen python scripts/pyfltr_precommit.py --review-static <着手時の基点>` を実行してから再pushしてください。"
    )


def check_push(repo_root: pathlib.Path, lines: Iterable[str]) -> list[str]:
    failures: list[str] = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            raise CheckError(Check.MISTAKE.explain("Gitのpre-push入力に4フィールドが無い"))
        _local_ref, local_oid, remote_ref, remote_oid = fields
        if any(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) is None for oid in (local_oid, remote_oid)):
            raise CheckError(Check.MISTAKE.explain("Gitのpre-push入力に完全なOIDが必要"))
        if remote_ref == "refs/heads/master" and not _ZERO_OID.fullmatch(local_oid):
            failures.extend(f"{remote_ref}: {failure}" for failure in check(repo_root, base=remote_oid, current=local_oid))
            continue
        if failure := _check_review_static_push(repo_root, local_oid, remote_ref):
            failures.append(failure)
    return failures


def _pre_push(repo: pathlib.Path, arguments: list[str]) -> list[str]:
    lines = list(sys.stdin)
    if len(arguments) < 3:
        return check_push(repo, lines)
    from agent_toolkit._atk.config_settings import saved_private_terms  # noqa: PLC0415
    from agent_toolkit._git.public_destination import github_repo, private_repository  # noqa: PLC0415
    from agent_toolkit._git.push_guard import check_updates  # noqa: PLC0415

    url = arguments[2]
    terms = saved_private_terms()
    private = bool(terms) and private_repository(github_repo(url), repo)
    failures, notice = check_updates(repo, url, lines, terms, private=private)
    if notice:
        print(notice, file=sys.stderr)
    return failures or check_push(repo, lines)


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    try:
        repo_root = pathlib.Path(
            _require(_git(pathlib.Path.cwd(), "rev-parse", "--show-toplevel"), "git rev-parse --show-toplevel")
        )
        arguments = sys.argv[1:]
        failures = _pre_push(repo_root, arguments) if arguments[:1] == ["--pre-push"] else check(repo_root)
    except CheckError as error:
        print(str(error), file=sys.stderr)
        return 2
    for failure in failures:
        print(failure, file=sys.stderr)
    if failures:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
