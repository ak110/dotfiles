"""private-notesのrebaseで競合したファイルのうち、内容の判断が要らないものを合成して続ける。

WIのファイルと経緯は`wi/entry_merge.py`、退避・再開と重なった競合は`wi/archive_merge.py`、共有設定（`atk-config.json`）は本モジュールがキー単位で合成する。

共有先へ届かない間にcommitした共有設定は、復帰後の同期で共有先の上へ載せ直す。
JSONの行単位の比較では、別々のキーの変更でも隣り合う行なら競合するため、
載せ直すcommitが変えたキーだけを共有先の内容へ適用する。
同じキーを双方が別の値へ変えていた場合は、先に共有先へ届いた値を採用する。
他の環境が既に読んだ値を、後から届いた変更で覆さないためである。
採用しなかったキーは名前だけを警告で示し、資格情報を含み得る値は出力しない。  pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
from collections.abc import Callable
from typing import Any

from agent_toolkit._atk import outcome
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME as FILENAME
from agent_toolkit._atk.wi import archive_merge, entry_merge, frontmatter
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

_MISSING = object()
_MARKER = re.compile(rb"^(?:<<<<<<< HEAD\r?$|>>>>>>> [0-9a-f]{4,64} \()", re.MULTILINE)

# 退避で消えたWIと、似た内容の新しいWIをGitが改名とみなすと、手元の変更を別のWIへ書き込む。  # pyfltr: allow-comment
# 競合時にGitが出す手の`rebase --continue`の案内は、`atk wi commit`で続ける案内と食い違うため出さない。  # pyfltr: allow-comment
_REBASE = (
    *("-c", "submodule.recurse=false", "-c", "merge.renames=false"),
    *("-c", "advice.mergeConflict=false", "rebase"),
)
# 既定の`ort`は、Git 2.47.3では改名の検出を止める指定を読まない。`recursive`はどの版でも読む。  # pyfltr: allow-comment
REBASE = (*_REBASE, "-s", "recursive")

# JSON文字列の1キーに表を入れる設定と、合成する入れ子の深さ。  pyfltr: allow-comment
# リポジトリの登録はリポジトリ単位、アカウントの設定はアカウントの行と設定キーの単位で合成する。  pyfltr: allow-comment
_TABLE_DEPTHS = {"repositories": 1, "account_settings": 2}


def merge(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """`theirs`が`base`から変えたキーを`ours`へ適用し、合成結果と`ours`の値を残したキーを返す。  pyfltr: allow-comment"""
    merged = dict(ours)
    kept: list[str] = []
    for key in sorted(base.keys() | theirs.keys()):
        old, new, current = base.get(key, _MISSING), theirs.get(key, _MISSING), ours.get(key, _MISSING)
        if new in (old, current):
            continue
        if current == old:
            _assign(merged, key, new)
            continue
        depth = _TABLE_DEPTHS.get(key)
        table = _merge_table(old, current, new, depth) if depth is not None else None
        if table is None:
            kept.append(key)
            continue
        merged[key], kept_paths = table
        kept.extend(f"{key}.{path}" for path in kept_paths)
    return merged, kept


def _assign(target: dict[str, Any], key: str, value: object) -> None:
    if value is _MISSING:
        target.pop(key, None)
    else:
        target[key] = value


def _merge_table(base: object, ours: object, theirs: object, depth: int) -> tuple[str, list[str]] | None:
    """JSON文字列の表を`depth`段の入れ子まで合成する。表として読めなければ`None`を返す。  pyfltr: allow-comment

    基点に表がないときは、両方の端末が表を初めて作った場合として空の表から合成する。
    """
    if base is _MISSING:
        base = "{}"
    if not all(isinstance(value, str) for value in (base, ours, theirs)):
        return None
    try:
        parsed = [json.loads(str(value or "{}")) for value in (base, ours, theirs)]
    except json.JSONDecodeError:
        return None
    if not all(isinstance(value, dict) for value in parsed):
        return None
    merged, kept = _merge_rows(*parsed, depth)
    return json.dumps(merged, ensure_ascii=False, sort_keys=True), kept


def _merge_rows(
    base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any], depth: int
) -> tuple[dict[str, Any], list[str]]:
    merged = dict(ours)
    kept: list[str] = []
    for key in sorted(base.keys() | theirs.keys()):
        old, new, current = base.get(key, _MISSING), theirs.get(key, _MISSING), ours.get(key, _MISSING)
        if new in (old, current):
            continue
        if current == old:
            _assign(merged, key, new)
            continue
        rows = [{} if value is _MISSING else value for value in (old, current, new)]
        if depth > 1 and all(isinstance(row, dict) for row in rows):
            row, kept_keys = _merge_rows(*rows, depth - 1)
            _assign(merged, key, row if row else _MISSING)
            kept.extend(f"{key}.{inner}" for inner in kept_keys)
        else:
            kept.append(key)
    return merged, kept


def _stage(notes: pathlib.Path, number: int) -> dict[str, Any] | None:
    result = git_command.run(["show", f":{number}:{FILENAME}"], cwd=notes, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        return {} if number == 1 else None
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def conflicts(notes: pathlib.Path) -> list[str] | None:
    result = git_command.run(
        ["diff", "--name-only", "--diff-filter=U", "-z"], cwd=notes, check=False, capture_output=True, text=True
    )
    return None if result.returncode != 0 else [name for name in result.stdout.split("\0") if name]


def _entry_stage(notes: pathlib.Path, number: int, name: str) -> str | None:
    result = git_command.run(["show", f":{number}:{name}"], cwd=notes, check=False, capture_output=True)
    return frontmatter.decode_entry_text(result.stdout) if result.returncode == 0 else None


def _resolve_entry(notes: pathlib.Path, name: str) -> bool:
    try:
        base, upstream, local = (_entry_stage(notes, number, name) for number in (1, 2, 3))
    except UnicodeDecodeError:
        return False
    merged = None if upstream is None or local is None else entry_merge.merge(name, base, upstream, local)
    if merged is None:
        return False
    atomic_write(notes / name, merged)
    git_command.run(["add", "--", name], cwd=notes, check=True, capture_output=True)
    return True


def _resolve(notes: pathlib.Path) -> bool:
    stages = [_stage(notes, number) for number in (1, 2, 3)]
    if any(stage is None for stage in stages):
        return False
    base, ours, theirs = (stage or {} for stage in stages)
    # rebase中のoursは載せ直す先（共有先の内容）、theirsは載せ直すこの環境のcommitである。  pyfltr: allow-comment
    merged, kept = merge(base, ours, theirs)
    atomic_write(notes / FILENAME, json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    git_command.run(["add", "--", FILENAME], cwd=notes, check=True, capture_output=True)
    if kept:
        outcome.report_warning(
            f"共有設定{notes / FILENAME}で、この環境が送信前に変えた次のキーは、共有先で先に変わっていた値を採用した: "
            + "、".join(kept),
            next_action="この環境で変えた値を使う場合は、`atk config set <キー> <値>`で設定し直す",
        )
    return True


def _stage_edited(notes: pathlib.Path, names: set[str]) -> bool:
    """人が競合を直したファイルをindexへ入れる。競合の印か、印を付けられない形式のファイルが残れば何もせず偽を返す。

    pyfltr: allow-comment
    """
    for path in (notes / name for name in names):
        if path.is_file() and (b"\0" in (data := path.read_bytes()) or _MARKER.search(data)):
            return False
    git_command.run(["add", "--update", "--", "."], cwd=notes, check=True, capture_output=True)
    return True


def continue_rebase(notes: pathlib.Path, *, rebasing: Callable[[pathlib.Path], bool], edited: bool = False) -> bool:
    """rebaseの競合を合成して続け、rebaseを終えたかを返す。

    合成できない競合が残る場合は、合成できるファイルだけを解消して止まる。
    rebaseの途中でも共有設定を読めるようにし、残る競合は呼び出し元の手順で解消させる。
    `edited`は、今止まっている競合を人が直し終えたことを表し、競合の印のないファイルをその内容で確定する。
    pyfltr: allow-comment
    """
    while rebasing(notes):
        names = conflicts(notes)
        if names is None or not (names or edited):
            return False
        rest = archive_merge.resolve(notes, names)
        rest -= {name for name in sorted(rest) if (_resolve(notes) if name == FILENAME else _resolve_entry(notes, name))}
        if not _stage_edited(notes, rest) if edited else rest:
            return False
        edited = False
        try:
            git_command.run(
                [*_REBASE, "--continue"],
                env=git_command.repository_environment(GIT_EDITOR="true"),
                cwd=notes,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError:
            if not conflicts(notes):
                return False
    return True
