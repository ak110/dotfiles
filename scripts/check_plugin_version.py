#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""差分の判定は `.claude/skills/agent-toolkit-edit/references/distribution.md`「配布時の採番」と一致させる。
pyfltr: allow-comment(連動先)
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
from collections.abc import Iterable

import verification_records
from check_rejection import Check

_MARKETPLACE = ".claude-plugin/marketplace.json"
_MANIFEST = ".claude-plugin/plugin.json"
_ZERO_OID = re.compile(r"0+")
_REVIEW_STATIC_EXEMPT_BRANCHES = frozenset({"develop", "master", "main"})
# `ci-candidate/`と`ci-lane/`は、scripts/ci_candidate.pyが同じ照合をし、記録がなければその場で検査を動かす。
# `handoff/`は、引き渡しのコマンドがプッシュの前にscripts/merge_queue_verify.pyで先端を確かめる
# （取り消しのブランチは手順が確かめる）。
# `tmp/`は、意図的に失敗する変更でCIの失敗の出方を確かめる、取り込まないブランチである。
# pyfltr: allow-comment(判断の理由)
_REVIEW_STATIC_EXEMPT_PREFIXES = ("release/", "ci-candidate/", "ci-lane/", "handoff/", "tmp/")
# plugin-versionの上限7分からcheckout最大5分を引いた残り2分以内に収め、接続停止を3回で失敗終了させる。
# pyfltr: allow-comment(判断の理由)
_FETCH_TIMEOUTS_SECONDS: tuple[float, ...] = (20.0, 20.0, 40.0)


class CheckError(Exception):
    pass


def _git(repo_root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo_root, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False
    )


def _stop_process_group(process: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)


def _run_git_fetch(repo_root: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
    argv = ["git", "fetch", "--no-tags", "origin", "refs/heads/master"]
    with subprocess.Popen(
        argv,
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=os.name != "nt",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process_group(process)
            with contextlib.suppress(OSError, ValueError):
                process.communicate(timeout=5)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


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


def _fetch_master(repo_root: pathlib.Path, timeouts: tuple[float, ...] = _FETCH_TIMEOUTS_SECONDS) -> None:
    for attempt, timeout in enumerate(timeouts, start=1):
        try:
            result = _run_git_fetch(repo_root, timeout)
        except subprocess.TimeoutExpired:
            if attempt == len(timeouts):
                total = sum(timeouts)
                raise CheckError(
                    f"公開済みmasterの取得が応答なしで停止した（{len(timeouts)}回、上限計{total:g}秒）。"
                    "通信状態を確認して同じ検証コマンドを再実行してください。"
                ) from None
            continue
        _require(result, "公開済みmasterの取得")
        return


def _base_revision(repo_root: pathlib.Path) -> str:
    base_sha = os.environ.get("BASE_SHA", "")
    if base_sha:
        if _ZERO_OID.fullmatch(base_sha):
            raise CheckError(
                Check.MISTAKE.explain(
                    "BASE_SHAが全0のOIDで、比較する公開済みコミットが無い（新規ブランチのプッシュなど）。"
                    "BASE_SHAへ公開先の直前の公開済みコミットを指定して再実行してください"
                )
            )
        return _commit(repo_root, base_sha, f"BASE_SHA（{base_sha}）の解決")
    _fetch_master(repo_root, _FETCH_TIMEOUTS_SECONDS)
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
        base = _commit(repo_root, base, "プッシュ前のリモート先端の解決")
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


def _check_review_static_push(repo_root: pathlib.Path, local_oid: str, remote_ref: str) -> str | None:
    if not remote_ref.startswith("refs/heads/") or _ZERO_OID.fullmatch(local_oid):
        return None
    branch = remote_ref.removeprefix("refs/heads/")
    if branch in _REVIEW_STATIC_EXEMPT_BRANCHES or branch.startswith(_REVIEW_STATIC_EXEMPT_PREFIXES):
        return None
    if not verification_records.needs_review_static(repo_root, local_oid):
        return None
    return (
        f"{remote_ref}: commit {local_oid[:12]} に対する--review-staticの有効な成功記録が無い"
        "（基点が統合先に含まれる成功記録が必要）。"
        "`uv run --frozen python scripts/pyfltr_precommit.py --review-static <着手時の基点> --whole` を実行してから"
        "再プッシュしてください。"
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
    sends = any(not _ZERO_OID.fullmatch(oid) for line in lines for oid in line.split()[1:2])
    if len(arguments) < 3 or not sends:
        return check_push(repo, lines)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(pathlib.Path(__file__).with_name("check_push_terms.py")), arguments[2]],
        cwd=repo,
        input="".join(lines),
        encoding="utf-8",
        check=False,
    )
    if result.returncode:
        return ["公開前の照合を通過できませんでした。診断を確認してから再度送信してください。"]
    return check_push(repo, lines)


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
