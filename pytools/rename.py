# PYTHON_ARGCOMPLETE_OK
"""正規表現でリネーム。

単発のパターン指定に加えて、rgrename互換のパターンファイル（TAB区切りUTF-8）も
`-f/--pattern-file`で読み込める。
"""

import argparse
import dataclasses
import logging
import os
import pathlib
import re
import sys
import typing

from pytools._internal.cli import enable_completion, setup_logging

logger = logging.getLogger(__name__)

RuleTarget = typing.Literal["both", "file", "dir"]


@dataclasses.dataclass(frozen=True)
class RenameRule:
    pattern: re.Pattern[str]
    replacement: str
    target: RuleTarget = "both"

    def applies_to(self, is_dir: bool) -> bool:
        if self.target == "both":
            return True
        if self.target == "file":
            return not is_dir
        return is_dir


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-i", "--ignore-case", action="store_true")
    parser.add_argument("-d", "--dry-run", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-f", "--pattern-file", type=pathlib.Path, help="rgrename 互換のパターンファイル")
    parser.add_argument("-r", "--recursive", action="store_true")
    parser.add_argument(
        "-t",
        "--target-dir",
        type=pathlib.Path,
        default=pathlib.Path(),
        help="処理対象ディレクトリ (省略時: カレント)",
    )
    parser.add_argument("-P", "--make-parents", action="store_true", help="改名先ディレクトリを作成する")
    parser.add_argument("-O", "--overwrite", action="store_true", help="既存ファイル/ディレクトリを上書き許可する")
    fd_group = parser.add_mutually_exclusive_group()
    fd_group.add_argument("-F", "--files-only", action="store_true")
    fd_group.add_argument("-D", "--dirs-only", action="store_true")
    parser.add_argument("pattern", type=str, nargs="?", help="正規表現 (pattern-file 指定時は省略可)")
    parser.add_argument("replacement", type=str, nargs="?", help="置換文字列 (pattern-file 指定時は省略可)")
    parser.add_argument("targets", nargs="*", type=pathlib.Path)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--stem", action="store_true", help="replace stem only. (default, ignored in pattern-file mode)")
    mode_group.add_argument("--name", action="store_true", help="replace name only.")
    mode_group.add_argument("--fullpath", action="store_true", help="replace fullpath.")
    enable_completion(parser)
    args = parser.parse_args()
    pattern: str | None = args.pattern
    replacement: str | None = args.replacement

    setup_logging(verbose=args.verbose)

    if args.pattern_file:
        rules = load_pattern_file(args.pattern_file, ignore_case=args.ignore_case)
        if pattern and replacement:
            flags = re.IGNORECASE if args.ignore_case else 0
            rules.append(RenameRule(pattern=re.compile(pattern, flags=flags), replacement=replacement))
        if not rules:
            parser.error(
                "パターンファイルに有効なエントリがありません。"
                "UTF-8のTAB区切りで「正規表現<TAB>置換文字列」または「F/D<TAB>正規表現<TAB>置換文字列」の行を指定してください。"
            )
        failures = rename_tree(
            args.target_dir,
            rules,
            files_only=args.files_only,
            dirs_only=args.dirs_only,
            recursive=args.recursive,
            enable_mkdir=args.make_parents,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
        )
        sys.exit(1 if failures else 0)

    if not pattern or replacement is None:
        parser.error("pattern と replacement を指定するか、-f でパターンファイルを指定してください")
        return

    targets = args.targets
    if len(targets) <= 0:
        targets = _list_entries(args.target_dir, recursive=args.recursive)

    flags = 0
    if args.ignore_case:
        flags |= re.IGNORECASE
    regex = re.compile(pattern, flags=flags)
    failures = 0
    for src_path in targets:
        if (args.files_only and src_path.is_dir()) or (args.dirs_only and not src_path.is_dir()):
            continue
        try:
            if args.fullpath:
                dst_path = pathlib.Path(regex.sub(replacement, str(src_path)))
                if src_path == dst_path:
                    continue
                print(f"{src_path} -> {dst_path}")
            elif args.name:
                dst_name = regex.sub(replacement, src_path.name).strip()
                dst_path = src_path.parent / dst_name
                if src_path == dst_path:
                    continue
                print(f"{src_path.name} -> {dst_name}")
            else:
                dst_stem = regex.sub(replacement, src_path.stem).strip()
                dst_path = src_path.parent / (dst_stem + src_path.suffix)
                if src_path == dst_path:
                    continue
                print(f"{src_path.stem} -> {dst_stem}")
            if _is_occupied(src_path, dst_path) and not args.overwrite:
                failures += 1
                print(
                    f"{src_path}: 改名先が既にあるためスキップします: {dst_path}。両方を保持します。"
                    f"衝突しない置換を指定してください。上書きしてよい場合だけ--overwriteを指定してください。"
                )
                continue
            if not args.dry_run:
                _rename(src_path, dst_path, make_parents=args.make_parents, overwrite=args.overwrite)
        except OSError as e:
            failures += 1
            print(
                f"{src_path}: rename failed ({e})。"
                f"後続の処理は続行します。"
                f"移動先の衝突・権限と使用中のアプリを確認して再実行してください。"
            )
    sys.exit(1 if failures else 0)


def _list_entries(root: pathlib.Path, *, recursive: bool) -> list[pathlib.Path]:
    """親の改名で子のパスが無効にならないよう、深い階層から並べて返す。  pyfltr: allow-comment"""
    entries = list(root.rglob("*") if recursive else root.iterdir())
    entries.sort(key=lambda p: (-len(p.parts), not p.is_dir()))
    return entries


def _is_occupied(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """改名先を別の項目が使っているかを返す（大小文字だけの改名は除く）。  pyfltr: allow-comment"""
    if not os.path.lexists(dst):
        return False
    return src.name.casefold() != dst.name.casefold() or not src.samefile(dst)


def _rename(src: pathlib.Path, dst: pathlib.Path, *, make_parents: bool, overwrite: bool) -> None:
    if make_parents:
        dst.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        src.replace(dst)
    else:
        src.rename(dst)


def load_pattern_file(path: pathlib.Path, *, ignore_case: bool = False) -> list[RenameRule]:
    r"""Rgrename 互換のパターンファイルを読み込む。  pyfltr: allow-comment

    行形式 (TAB 区切り):

    - ``正規表現\\t置換文字列`` (ファイル・ディレクトリ両方)
    - ``F\\t正規表現\\t置換文字列`` (ファイルのみ)
    - ``D\\t正規表現\\t置換文字列`` (ディレクトリのみ)

    行頭 ``#`` と空行はスキップする。

    置換文字列は rgrename 互換で ``$N`` をキャプチャ参照、``$$`` をリテラル ``$`` として
    解釈する。Python の ``re.sub`` は ``\1`` 系のみを解釈するため、ロード時に ``$N``→
    ``\g<N>``・``$$``→``$`` への変換を行い、置換文字列内の既存 ``\`` は ``\\`` に
    エスケープする。YAML 直書きルール側はこの変換の対象外で、Python 流の ``\1`` 記法を保つ。
    """
    flags = re.IGNORECASE if ignore_case else 0
    rules: list[RenameRule] = []
    comment_re = re.compile(r"^\s*#")
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw or comment_re.match(raw):
            continue
        parts = raw.split("\t")
        if len(parts) == 2:
            rules.append(
                RenameRule(pattern=re.compile(parts[0], flags=flags), replacement=_convert_dollar_replacement(parts[1]))
            )
        elif len(parts) == 3:
            prefix, pattern_str, replacement = parts
            if prefix == "F":
                target: RuleTarget = "file"
            elif prefix == "D":
                target = "dir"
            else:
                logger.warning("%s:%d: 不正なプレフィクス '%s' (F/D のみ有効)", path, lineno, prefix)
                continue
            rules.append(
                RenameRule(
                    pattern=re.compile(pattern_str, flags=flags),
                    replacement=_convert_dollar_replacement(replacement),
                    target=target,
                )
            )
        else:
            logger.warning(
                (
                    "%s:%d: 書式が不正な行をスキップ。"
                    "UTF-8のTAB区切りで「正規表現<TAB>置換文字列」または「F/D<TAB>正規表現<TAB>置換文字列」へ修正してください。"
                ),
                path,
                lineno,
            )
    return rules


_DOLLAR_TOKEN_RE = re.compile(r"\$(\$|\d{1,2})")


def _convert_dollar_replacement(replacement: str) -> str:
    escaped = replacement.replace("\\", "\\\\")

    def repl(m: re.Match[str]) -> str:
        token = m.group(1)
        if token == "$":
            return "$"
        return rf"\g<{token}>"

    return _DOLLAR_TOKEN_RE.sub(repl, escaped)


def apply_rules_to_name(name: str, rules: typing.Iterable[RenameRule], *, is_dir: bool) -> str:
    result = name
    for rule in rules:
        if rule.applies_to(is_dir):
            result = rule.pattern.sub(rule.replacement, result)
    return result.strip()


def rename_tree(
    root: pathlib.Path,
    rules: list[RenameRule],
    *,
    files_only: bool = False,
    dirs_only: bool = False,
    recursive: bool = False,
    enable_mkdir: bool = False,
    overwrite: bool = False,
    dry_run: bool = False,
) -> int:
    """ディレクトリツリーを走査してルールを適用し、捕捉して続行した改名の失敗件数を返す。  pyfltr: allow-comment

    ディレクトリの改名は下位ツリーのパスを無効化するため、深い階層から処理する。
    """
    if files_only and dirs_only:
        raise ValueError("files_only と dirs_only は同時に指定できません")

    failures = 0
    for path in _list_entries(root, recursive=recursive):
        try:
            is_dir = path.is_dir()
            if files_only and is_dir:
                continue
            if dirs_only and not is_dir:
                continue
            new_name = apply_rules_to_name(path.name, rules, is_dir=is_dir)
            if new_name == path.name:
                continue
            if not new_name:
                logger.warning(
                    (
                        "置換後の名前が空になるためスキップ: %s。"
                        "元の名前を保持します。"
                        "改名が必要なら空にならない置換ルールへ修正して再実行してください。"
                    ),
                    path,
                )
                continue
            new_path = path.parent / new_name
            if _is_occupied(path, new_path) and not overwrite:
                logger.warning(
                    (
                        "既存のためスキップ: %s -> %s。"
                        "両方を保持します。"
                        "内容を比較して衝突しない置換ルールへ修正してください。"
                        "上書きしてよい場合だけ--overwriteを指定してください。"
                    ),
                    path,
                    new_path,
                )
                continue
            print(f"{path.name} -> {new_name}")
            if not dry_run:
                _rename(path, new_path, make_parents=enable_mkdir, overwrite=overwrite)
        except OSError as e:
            failures += 1
            logger.warning(
                (
                    "%s: rename 失敗 (%s)。"
                    "後続の処理は続行します。"
                    "移動先の衝突・権限と使用中のアプリを確認して再実行してください。"
                ),
                path,
                e,
            )
    return failures


if __name__ == "__main__":
    main()
