"""統合の事前確認で示す、統合時の必須検査の内訳を取得する。

設定を`lane-integration`と別の表に置くのは、旧版の`atk lane integrate`が`lane-integration`の知らないキーを拒否し、
設定を加えたcommitを統合できなくなるためである。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import tomllib
import typing

from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._common import process_tree

TIMEOUT_SECONDS = 180
_SLOT_OPTION = "--verification-manages-slot"


class Listing(typing.TypedDict):
    argv: list[str]
    status: typing.Literal["未実行"]
    checks: list[str] | None
    reason: str | None
    """`checks`を取得できず、内訳が不明な理由。  pyfltr: allow-comment"""


def describe(cwd: pathlib.Path, base: str, candidate: str, project: list[list[str]], *, skip: bool = False) -> list[Listing]:
    """必須検査の各argvへ、一覧取得用のargvが返した検査名を対応させる。検査は実行せず、取得の失敗では例外を出さない。

    `skip`なら、数十秒かかる取得を省く。続く統合が検査を自分で実行し、内訳を読む担当がいない時に使う。
    pyfltr: allow-comment
    """
    if skip:
        reason = "--omit-check-namesの指定により、内訳を取得していない"
        return [{"argv": argv, "status": "未実行", "checks": None, "reason": reason} for argv in project]
    listers = _listers(cwd, base, candidate) if project else {}
    result: list[Listing] = []
    for argv in project:
        checks, reason = _checks(cwd, listers.get(_key(argv[:-1])), base)
        result.append({"argv": argv, "status": "未実行", "checks": checks, "reason": reason})
    return result


def _key(argv: list[str]) -> tuple[str, ...]:
    return tuple(value for value in argv if value != _SLOT_OPTION)


def _listers(cwd: pathlib.Path, base: str, candidate: str) -> dict[tuple[str, ...], object]:
    """必須検査のargvごとの、一覧取得用の設定。両方のcommitにあれば候補の設定を使う。  pyfltr: allow-comment"""
    found: dict[tuple[str, ...], object] = {}
    for commit in (base, candidate):
        if not _lane_records.git(cwd, "ls-tree", commit, "--", "pyproject.toml"):
            continue
        tables = tomllib.loads(_lane_records.git(cwd, "show", f"{commit}:pyproject.toml")).get("tool", {})
        toolkit = tables.get("agent-toolkit", {})
        policy = toolkit.get("lane-integration-checks")
        if (verification := toolkit.get("lane-integration", {}).get("verification")) and policy is not None:
            found[_key(verification)] = policy.get("list") if isinstance(policy, dict) else policy
    return found


def _checks(cwd: pathlib.Path, lister: object, base: str) -> tuple[list[str] | None, str | None]:
    if lister is None:
        return None, "一覧の取得が未設定（pyproject.tomlの[tool.agent-toolkit.lane-integration-checks]のlist）"
    if not isinstance(lister, list) or not lister or not all(isinstance(value, str) and value for value in lister):
        return None, "[tool.agent-toolkit.lane-integration-checks]のlistが空でない文字列のargv配列でない"
    try:
        completed = process_tree.run_with_timeout([*lister, base], cwd=cwd, capture_output=True, timeout=TIMEOUT_SECONDS)
    except process_tree.ReclaimError as error:
        residual = error.retry()
        return None, "一覧の取得が中断した" + (f"。残った子孫: {'; '.join(residual)}" if residual else "")
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"一覧を取得できない: {error}"
    if completed.returncode:
        detail = completed.stderr.decode("utf-8", errors="replace").strip().splitlines()
        return None, f"一覧の取得が終了{completed.returncode}: {detail[-1] if detail else '診断の出力なし'}"
    try:
        names = json.loads(completed.stdout)
    except ValueError:
        names = None
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        return None, "一覧の取得の標準出力が、検査名のJSONの配列でない"
    return names, None
