from __future__ import annotations

import argparse
import itertools
import json
import pathlib
import sys
from dataclasses import dataclass

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan.structure import is_agent_doc_target_file

_READER_DIFF_CHARACTER_LIMIT = 25_000
_READER_INPUT_CHARACTER_LIMIT = 125_000
_READER_FILE_LIMIT = 60


@dataclass(frozen=True)
class _ReaderInput:
    path: str
    diff_chars: int
    input_chars: int
    material: dict[str, str]


def _git_output(repository: pathlib.Path, *args: str) -> str:
    completed = _git_command.run(
        ["-C", str(repository), *args],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            completed.stderr.decode("utf-8", errors="replace").strip() or f"git {args[0]} exit {completed.returncode}"
        )
    return completed.stdout.decode("utf-8")


def _changed_paths(repository: pathlib.Path, base: str, target: str) -> list[str]:
    paths = _git_output(repository, "diff", "--name-only", "--no-renames", "-z", base, target, "--").split("\0")
    return sorted({path for path in paths if path})


def changed_agent_doc_paths(repository: pathlib.Path, base: str, target: str) -> list[str]:
    return [path for path in _changed_paths(repository, base, target) if is_agent_doc_target_file(path)]


def _reader_paths(repository: pathlib.Path, base: str, target: str) -> list[tuple[str, str | None]]:
    changes = iter(_git_output(repository, "diff", "--name-status", "-M", "-z", base, target, "--").split("\0"))
    paths: list[tuple[str, str | None]] = []
    for status in changes:
        if not status:
            break
        path = next(changes)
        before = None if status == "A" else path
        if status.startswith("R"):
            path = next(changes)
        if status != "D" and path.endswith((".md", ".md.tmpl")):
            paths.append((path, before))
    return sorted(paths)


def _save_material(directory: pathlib.Path, relative: str, text: str) -> str:
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="") as stream:
        stream.write(text)
    return str(path)


def _reader_context(path: str) -> tuple[str, ...]:
    parts = pathlib.PurePosixPath(path).parts
    if "skills" in parts:
        return parts[: parts.index("skills") + 2]
    return parts[:-1]


def _reader_fits(files: int, diff_chars: int, input_chars: int) -> bool:
    return (
        files <= _READER_FILE_LIMIT
        and diff_chars <= _READER_DIFF_CHARACTER_LIMIT
        and input_chars <= _READER_INPUT_CHARACTER_LIMIT
    )


def _reader_groups(entries: list[_ReaderInput]) -> list[dict[str, object]]:
    groups: list[list[_ReaderInput]] = []
    diffs = inputs = 0
    entries.sort(key=lambda entry: (_reader_context(entry.path), entry.path))
    for _, context in itertools.groupby(entries, key=lambda entry: _reader_context(entry.path)):
        batch = list(context)
        batch_diffs = sum(entry.diff_chars for entry in batch)
        batch_inputs = sum(entry.input_chars for entry in batch)
        if (
            groups
            and _reader_fits(len(batch), batch_diffs, batch_inputs)
            and not _reader_fits(len(groups[-1]) + len(batch), diffs + batch_diffs, inputs + batch_inputs)
        ):
            groups.append([])
            diffs = inputs = 0
        for entry in batch:
            if not groups or (
                groups[-1] and not _reader_fits(len(groups[-1]) + 1, diffs + entry.diff_chars, inputs + entry.input_chars)
            ):
                groups.append([])
                diffs = inputs = 0
            groups[-1].append(entry)
            diffs += entry.diff_chars
            inputs += entry.input_chars
    return [
        {
            "paths": [entry.path for entry in group],
            "成果物": [entry.material["現行本文"] for entry in group],
            "比較資料": [entry.material for entry in group],
        }
        for group in groups
    ]


def _reader_inputs(repository: pathlib.Path, base: str, target: str, directory: pathlib.Path) -> dict[str, object]:
    base_oid, target_oid = (
        _git_output(repository, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip()
        for revision in (base, target)
    )
    directory = directory.resolve()
    directory.mkdir(exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError(f"比較資料の保存先には空のディレクトリを指定する: {directory}")
    entries: list[_ReaderInput] = []
    for path, before in _reader_paths(repository, base_oid, target_oid):
        current = _git_output(repository, "show", f"{target_oid}:{path}")
        current_file = _save_material(directory / "head", path, current)
        diff_paths = (path,) if before is None or before == path else (before, path)
        diff = _git_output(
            repository,
            "--literal-pathspecs",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--text",
            "-M",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base_oid,
            target_oid,
            "--",
            *diff_paths,
        )
        input_chars = len(current)
        if before is None:
            before_file, diff_file = "新規", "全文"
        else:
            previous = _git_output(repository, "show", f"{base_oid}:{before}")
            before_file = _save_material(directory / "base", path, previous)
            diff_file = _save_material(directory / "diff", path + ".patch", diff)
            input_chars += len(previous) + len(diff)
        entries.append(
            _ReaderInput(
                path, len(diff), input_chars, {"比較元本文": before_file, "今回差分": diff_file, "現行本文": current_file}
            )
        )
    return {
        "repository": str(repository.resolve()),
        "base": base_oid,
        "head": target_oid,
        "起動単位": _reader_groups(entries),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "2つのrevision間で変更したエージェント向け文書のリポジトリ相対パスを、"
            "重複の無い昇順のJSON文字列配列として標準出力へ1行で書く。該当が無い場合は`[]`を書く。"
        )
    )
    parser.add_argument(
        "--repo",
        type=pathlib.Path,
        metavar="DIR",
        default=pathlib.Path.cwd(),
        help="対象リポジトリのパス（省略すると現在のディレクトリを使う）",
    )
    parser.add_argument("base", help="比較の基準とするrevision")
    parser.add_argument("target", help="比較の対象とするrevision")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--review-risk", action="store_true", help="全変更パスから低リスクまたは通常を1行で返す")
    modes.add_argument(
        "--reader-inputs",
        type=pathlib.Path,
        metavar="DIR",
        help="変更した文書の読者別探索の起動入力を返し、比較資料を空のDIRへ保存する",
    )
    args = parser.parse_args(argv)
    try:
        if args.reader_inputs is not None:
            print(json.dumps(_reader_inputs(args.repo, args.base, args.target, args.reader_inputs), ensure_ascii=False))
            return 0
        paths = _changed_paths(args.repo, args.base, args.target)
    except (OSError, RuntimeError, ValueError) as error:
        _next_action.report_failure(
            f"失敗: {error}",
            next_action="比較元・対象のrevisionと`--repo`を確認する。読者別探索用なら保存先に空のディレクトリを指定して再実行する",
        )
        return 1
    if args.review_risk:
        low_risk = all(path.endswith((".md", ".md.tmpl")) and not is_agent_doc_target_file(path) for path in paths)
        print("低リスク" if low_risk else "通常")
    else:
        print(json.dumps([path for path in paths if is_agent_doc_target_file(path)], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
