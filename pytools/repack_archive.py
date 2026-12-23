# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import fnmatch
import functools
import logging
import os
import pathlib
import re
import shutil
import sys
import typing
import zipfile
lazy import concurrent.futures
lazy import multiprocessing

import pydantic
from agent_toolkit._common import private_directory
lazy import natsort
lazy import pytilpack.pathlib
lazy import pytilpack.zipfile
lazy import send2trash
lazy import tqdm
lazy import yaml
lazy from pdf2image import convert_from_path
lazy from pdf2image.exceptions import PDFInfoNotInstalledError

from pytools._internal import libarchive_resolver, repack_archive_args
from pytools._internal.cli import setup_logging
lazy from pytools import imageconverter, rename

logger = logging.getLogger(__name__)

_BACKUP_DIR_NAME = "bk"
_WORKDIR_PREFIX = "repack-archive-"

_ARCHIVE_SUFFIXES: tuple[str, ...] = (
    ".tar.bz2",
    ".tar.zst",
    ".tar.gz",
    ".tar.xz",
    ".tbz2",
    ".tgz",
    ".txz",
    ".cbz",
    ".cbr",
    ".cb7",
    ".iso",
    ".zip",
    ".rar",
    ".tar",
    ".cab",
    ".7z",
)

EntrySeverity = typing.Literal["warning", "error"]
EntryFailure = tuple[str, EntrySeverity, str]


class _InlineRenameRule(pydantic.BaseModel):
    pattern: str
    replacement: str
    target: typing.Literal["both", "file", "dir"] = "both"
    model_config = pydantic.ConfigDict(extra="forbid")


class _PatternFileRule(pydantic.BaseModel):
    pattern_file: str
    model_config = pydantic.ConfigDict(extra="forbid")


class _ImageConfig(pydantic.BaseModel):
    output_type: typing.Literal["jpeg", "png", "webp"] = "jpeg"
    max_width: int = 2048
    max_height: int = 1536
    jpeg_quality: int = 90
    repack_png: bool = False
    model_config = pydantic.ConfigDict(extra="forbid")


class _ConditionalDirectoryRule(pydantic.BaseModel):
    pattern: str
    if_sibling: str
    model_config = pydantic.ConfigDict(extra="forbid")


class RepackConfig(pydantic.BaseModel):
    ignore_files: list[str] = pydantic.Field(default_factory=list)
    ignore_dirs: list[str | _ConditionalDirectoryRule] = pydantic.Field(default_factory=list)
    rename_rules: list[_InlineRenameRule | _PatternFileRule] = pydantic.Field(default_factory=list)
    image: _ImageConfig = pydantic.Field(default_factory=_ImageConfig)
    model_config = pydantic.ConfigDict(extra="forbid")


@typing.final
class _CompiledRules:
    def __init__(
        self,
        ignore_file_patterns: list[str],
        ignore_dir_patterns: list[re.Pattern[str]],
        conditional_ignore_dirs: list[tuple[re.Pattern[str], re.Pattern[str]]],
        rename_rules: list[rename.RenameRule],
    ) -> None:
        self.ignore_file_patterns = ignore_file_patterns
        self.ignore_dir_patterns = ignore_dir_patterns
        self.conditional_ignore_dirs = conditional_ignore_dirs
        self.rename_rules = rename_rules

    def should_ignore_file(self, basename: str) -> bool:
        return any(fnmatch.fnmatch(basename, pattern) for pattern in self.ignore_file_patterns)

    def excluded_directories(self, entries: typing.Iterable[tuple[pathlib.PurePath, bool]]) -> set[pathlib.PurePath]:
        if not self.ignore_dir_patterns and not self.conditional_ignore_dirs:
            return set()

        directories: set[pathlib.PurePath] = set()
        file_parents: set[pathlib.PurePath] = set()
        for path, is_dir in entries:
            directory = path if is_dir else path.parent
            if not is_dir:
                file_parents.add(directory)
            while directory.name and directory not in directories:
                directories.add(directory)
                directory = directory.parent

        excluded: set[pathlib.PurePath] = set()
        if self.conditional_ignore_dirs:
            siblings: dict[pathlib.PurePath, list[pathlib.PurePath]] = {}
            for directory in directories:
                siblings.setdefault(directory.parent, []).append(directory)
            excluded = {
                directory
                for group in siblings.values()
                for directory in group
                if any(
                    pattern.search(directory.name)
                    and any(other != directory and condition.search(other.name) for other in group)
                    for pattern, condition in self.conditional_ignore_dirs
                )
            }

        # ファイルを持つ枝の共通祖先は平坦化で消えるため、無条件の除外名でも内容を残す。  # pyfltr: allow-comment
        wrapper: pathlib.PurePath | None = None
        if self.ignore_dir_patterns:
            for directory in file_parents:
                if _under_excluded(directory, excluded):
                    continue
                if wrapper is None:
                    wrapper = directory
                while not directory.is_relative_to(wrapper):
                    wrapper = wrapper.parent
        if wrapper is not None:
            excluded.update(
                directory
                for directory in directories
                if directory != wrapper
                and directory.is_relative_to(wrapper)
                and any(pattern.search(directory.name) for pattern in self.ignore_dir_patterns)
            )
        return excluded


def _under_excluded(directory: pathlib.PurePath, excluded: set[pathlib.PurePath]) -> bool:
    return bool(excluded) and (directory in excluded or any(parent in excluded for parent in directory.parents))


def main(args: argparse.Namespace | None = None) -> None:
    if args is None:
        args = repack_archive_args.parse_args()

    setup_logging(verbose=args.verbose)

    targets = [t.resolve() for t in args.targets]
    config_path = _resolve_config_path(args.config, targets)
    config = _load_config(config_path)
    compiled = _compile_rules(config, config_path.parent if config_path else pathlib.Path.cwd())

    _preflight_check(targets, compiled=compiled, backup_dir=args.backup_dir)
    parallel = args.jobs > 1 and len(targets) > 1 and not args.dry_run
    if parallel:
        _check_parallel_paths(targets, compiled, args.backup_dir)
    run_target = functools.partial(
        _run_target,
        config=config,
        compiled=compiled,
        backup_dir_override=args.backup_dir,
        dry_run=args.dry_run,
    )
    results: typing.Iterable[tuple[str | None, list[EntryFailure]]]
    if parallel:
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=min(args.jobs, len(targets)),
            mp_context=multiprocessing.get_context("spawn"),
            initializer=setup_logging,
            initargs=(args.verbose,),
        ) as pool:
            results = list(pool.map(run_target, targets))
    else:
        results = map(run_target, targets)

    failed_targets: list[tuple[pathlib.Path, str]] = []
    failed_entries: list[tuple[pathlib.Path, str, EntrySeverity, str]] = []
    for target, (failure, entry_failures) in zip(targets, results, strict=True):
        if failure is not None:
            failed_targets.append((target, failure))
            continue
        if not args.no_trash and not args.dry_run:
            backup_root = _backup_root(target, args.backup_dir)
            # 別のバックアップ先でも、ごみ箱で同じ名前を割り当てると原本が上書きされる。  # pyfltr: allow-comment
            try:
                _trash_backup(backup_root / target.name, entry_failures)
            except Exception as error:  # noqa: BLE001  # 対象ごとの失敗を記録し、失敗一覧へ数える
                _log_target_failure(target)
                failed_targets.append((target, str(error)))
                continue
            with contextlib.suppress(OSError):
                backup_root.rmdir()
        logger.info("")
        for entry_path, severity, error in entry_failures:
            failed_entries.append((target, entry_path, severity, error))

    error_entries = [e for e in failed_entries if e[2] == "error"]
    warning_entries = [e for e in failed_entries if e[2] == "warning"]
    if failed_targets:
        logger.warning(
            (
                "\n失敗したターゲット (%d件)。"
                "原本とバックアップを保持し、以下の原因を解消して対象だけをrepack-archiveで再実行してください:"
            ),
            len(failed_targets),
        )
        for path, err in failed_targets:
            logger.warning("  %s: %s", path, err)
    if error_entries:
        logger.warning(
            (
                "\n失敗したエントリ (%d件)。"
                "バックアップを保持しています。"
                "欠落した内容を原本と比較し、再取得・権限修正後にバックアップを入力としてrepack-archive "
                "-b <別のバックアップ先>で再実行してください:"
            ),
            len(error_entries),
        )
        for tp, ep, _sv, err in error_entries:
            logger.warning("  %s :: %s: %s", tp, ep, err)
    if warning_entries:
        logger.warning(
            (
                "\n警告のエントリ (%d件)。"
                "バックアップを保持しています。"
                "出力ZIPを開いて原本と比較し、問題がなければバックアップを手動で削除できます。"
                "欠損があれば原本を再取得してrepack-archive -b <別のバックアップ先>で再実行してください:"
            ),
            len(warning_entries),
        )
        for tp, ep, _sv, err in warning_entries:
            logger.warning("  %s :: %s: %s", tp, ep, err)
    if failed_targets or error_entries:
        sys.exit(1)
    sys.exit(0)


def _resolve_config_path(explicit: pathlib.Path | None, targets: list[pathlib.Path]) -> pathlib.Path | None:
    if explicit is not None:
        return explicit.resolve()
    for target in targets:
        candidate = target.parent / "repack-archive.yaml"
        if candidate.is_file():
            return candidate.resolve()
    cwd_candidate = pathlib.Path.cwd() / "repack-archive.yaml"
    if cwd_candidate.is_file():
        return cwd_candidate.resolve()
    return None


def _load_config(path: pathlib.Path | None) -> RepackConfig:
    if path is None:
        logger.info("設定ファイル未指定。各設定項目の初期値で実行する")
        return RepackConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return RepackConfig.model_validate(raw)


def _compile_rules(config: RepackConfig, base_dir: pathlib.Path) -> _CompiledRules:
    ignore_dir_patterns = [re.compile(p, re.IGNORECASE) for p in config.ignore_dirs if isinstance(p, str)]
    conditional_ignore_dirs = [
        (re.compile(rule.pattern, re.IGNORECASE), re.compile(rule.if_sibling, re.IGNORECASE))
        for rule in config.ignore_dirs
        if isinstance(rule, _ConditionalDirectoryRule)
    ]
    rename_rules: list[rename.RenameRule] = []
    for entry in config.rename_rules:
        if isinstance(entry, _InlineRenameRule):
            rename_rules.append(
                rename.RenameRule(
                    pattern=re.compile(entry.pattern),
                    replacement=entry.replacement,
                    target=entry.target,
                )
            )
        else:
            pf_path = (base_dir / entry.pattern_file).resolve()
            rename_rules.extend(rename.load_pattern_file(pf_path, ignore_case=True))
    return _CompiledRules(
        ignore_file_patterns=list(config.ignore_files),
        ignore_dir_patterns=ignore_dir_patterns,
        conditional_ignore_dirs=conditional_ignore_dirs,
        rename_rules=rename_rules,
    )


def _preflight_check(targets: list[pathlib.Path], *, compiled: _CompiledRules, backup_dir: pathlib.Path | None) -> None:
    target_set = set(targets)
    seen_outputs: dict[pathlib.Path, pathlib.Path] = {}
    seen_stems: dict[pathlib.Path, pathlib.Path] = {}
    for target in targets:
        if not target.exists():
            raise FileNotFoundError(
                f"TARGET が存在しません: {target}。存在するアーカイブ・PDF・ディレクトリを指定してください。"
            )
        stem = _output_stem(target, rename_rules=compiled.rename_rules)
        output_path = target.parent / f"{stem}.zip"

        if output_path not in target_set and output_path.exists():
            raise FileExistsError(
                f"出力 ZIP が既存ファイルと衝突します: {output_path}。"
                f"既存ZIPを別の場所へ退避するか、rename_rulesで別の出力名を指定してください。"
            )
        prior_out = seen_outputs.get(output_path)
        if prior_out is not None and prior_out != target:
            raise ValueError(
                f"出力 ZIP が衝突します: {prior_out} と {target} は同じ {output_path} "
                f"を生成しようとしています。"
                f"入力を別のディレクトリへ分けるか、rename_rulesで別の出力名を指定してください。"
            )
        seen_outputs[output_path] = target

        stem_path = target.parent / stem
        prior_stem = seen_stems.get(stem_path)
        if prior_stem is not None and prior_stem != target:
            raise ValueError(
                f"作業ディレクトリ用の stem が衝突します: {prior_stem} と {target}。"
                f"入力を別のディレクトリへ分けるか、rename_rulesで別の名前を指定してください。"
            )
        seen_stems[stem_path] = target

        bk_root = _backup_root(target, backup_dir)
        bk_entry = bk_root / target.name
        if bk_entry.exists():
            raise FileExistsError(
                f"バックアップ先が既に存在します: {bk_entry}。"
                f"既存バックアップを退避するか、-bで衝突しない別のバックアップディレクトリを指定してください。"
            )


def _backup_root(target: pathlib.Path, override: pathlib.Path | None) -> pathlib.Path:
    return target.parent / _BACKUP_DIR_NAME if override is None else override


def _check_parallel_paths(targets: list[pathlib.Path], compiled: _CompiledRules, backup_dir: pathlib.Path | None) -> None:
    exclusive: dict[pathlib.Path, pathlib.Path] = {}
    ancestors: dict[pathlib.Path, pathlib.Path] = {}
    for target in targets:
        stem = _output_stem(target, rename_rules=compiled.rename_rules)
        temporary_zip = target.parent / f"{stem}.zip.tmp"
        if temporary_zip.exists() or temporary_zip.is_symlink():
            raise FileExistsError(
                f"並列処理で使う一時ZIPが既に存在します: {temporary_zip}。"
                "既存ファイルを確認してから別の場所へ退避し、再実行してください。"
            )
        claimed = {
            target,
            (target.parent / f"{stem}.zip").resolve(),
            temporary_zip.resolve(),
            (_backup_root(target, backup_dir) / target.name).resolve(),
        }
        for path in claimed:
            other = exclusive.get(path) or ancestors.get(path)
            if other is None:
                other = next((exclusive[parent] for parent in path.parents if parent in exclusive), None)
            if other is not None:
                raise ValueError(
                    f"並列処理の対象パスが重なります: {other} と {target} ({path})。"
                    "入力を分けるか、出力名やバックアップ先を変更してください。"
                )
        for path in claimed:
            exclusive[path] = target
            for parent in path.parents:
                ancestors[parent] = target


def _output_stem(target: pathlib.Path, *, rename_rules: list[rename.RenameRule] | None = None) -> str:
    name = target.name
    lowered = name.lower()
    base_stem: str | None = None
    for suffix in _ARCHIVE_SUFFIXES:
        if lowered.endswith(suffix):
            base_stem = name[: -len(suffix)]
            break
    if base_stem is None:
        base_stem = target.stem if target.is_file() else name
    if rename_rules:
        is_dir = not target.is_file()
        renamed = rename.apply_rules_to_name(base_stem, rename_rules, is_dir=is_dir)
        if renamed:
            base_stem = renamed
    return base_stem


def _run_target(
    target: pathlib.Path,
    *,
    config: RepackConfig,
    compiled: _CompiledRules,
    backup_dir_override: pathlib.Path | None,
    dry_run: bool,
) -> tuple[str | None, list[EntryFailure]]:
    try:
        return None, _process_target(
            target,
            config=config,
            compiled=compiled,
            backup_dir_override=backup_dir_override,
            dry_run=dry_run,
        )
    except Exception as error:  # noqa: BLE001  # 対象ごとの失敗を記録して結果へ返す
        _log_target_failure(target)
        return str(error), []


def _log_target_failure(target: pathlib.Path) -> None:
    logger.exception(
        "%s: 処理失敗。後続ターゲットは続行します。"
        "原本とバックアップの所在・以下の原因を確認し、修正後にこのターゲットだけでrepack-archiveを再実行してください。",
        target,
    )


def _process_target(
    target: pathlib.Path,
    *,
    config: RepackConfig,
    compiled: _CompiledRules,
    backup_dir_override: pathlib.Path | None,
    dry_run: bool,
) -> list[EntryFailure]:
    """1 つの TARGET を処理する。失敗時は作業ディレクトリを削除し原本を戻す。

    TARGET はアーカイブ・ディレクトリ・PDF のいずれか。PDF は各ページを画像へ
    ラスタライズしてから後続の画像変換・平坦化・無圧縮 ZIP 化処理へ渡す。

    冒頭で末尾 Central Directory を欠いた破損 ZIP を ``ValueError`` で拒否する。
    バックアップ・展開・ZIP 生成といった副作用を起こす前段で判定するため、
    途中で libarchive が展開不能となって作業ディレクトリだけが残る事態を避けられる。

    アーカイブ内の個別エントリ警告・失敗は (エントリパス, severity, メッセージ)
    のリストとして返す。空でない場合、欠落の可能性があるためバックアップを保持する
    (``send2trash`` を呼ばない)。
    """
    logger.info("== %s ==", target)
    _check_truncated_zip(target)
    parent = target.parent
    stem = _output_stem(target, rename_rules=compiled.rename_rules)
    is_archive = target.is_file()
    is_pdf = is_archive and target.suffix.lower() == ".pdf"

    bk_root = _backup_root(target, backup_dir_override)
    bk_entry = bk_root / target.name
    if not dry_run:
        bk_root.mkdir(parents=True, exist_ok=True)

    if dry_run:
        logger.info("[dry-run] backup: %s -> %s", target, bk_entry)
    else:
        shutil.move(str(target), str(bk_entry))

    source_for_extract = bk_entry
    entry_failures: list[EntryFailure] = []
    work_dir: pathlib.Path | None = None
    # 原本を退避した直後から出力ZIPの確定までを1つの保護区間にする。
    # 作業ディレクトリの作成など準備段の失敗でも、原本を元のパスへ戻す。
    try:
        if dry_run:
            work_dir = parent / f"{stem}.__dry_run__"
            logger.info("[dry-run] mkworkdir: %s", work_dir)
        else:
            work_dir = private_directory.make_temporary(parent, _WORKDIR_PREFIX)

        if dry_run:
            label = "render pdf" if is_pdf else "extract" if is_archive else "copy filtered"
            logger.info("[dry-run] %s %s -> %s", label, source_for_extract, work_dir)
        else:
            entry_failures.extend(
                _fill_work_dir(source_for_extract, work_dir, compiled, config, is_pdf=is_pdf, is_archive=is_archive)
            )
            entry_failures.extend(_convert_work_dir(work_dir, config, log_root=target.parent))
            if compiled.ignore_dir_patterns and not is_pdf and not any(p.is_file() for p in work_dir.rglob("*")):
                # 保持側が展開・変換の失敗ですべて消えると、除外名の枝は単独ラッパーとして残る。  # pyfltr: allow-comment
                # 名前だけの早期除外では判定できないため、このときだけ全体を展開してから除く。  # pyfltr: allow-comment
                deferred = _CompiledRules(
                    compiled.ignore_file_patterns, [], compiled.conditional_ignore_dirs, compiled.rename_rules
                )
                entry_failures = _fill_work_dir(
                    source_for_extract, work_dir, deferred, config, is_pdf=False, is_archive=is_archive
                )
                entry_failures.extend(_convert_work_dir(work_dir, config, log_root=target.parent))
                _flatten_single_root(work_dir)
                if _remove_ignored_directories(work_dir, compiled):
                    _flatten_single_root(work_dir)
                    if not any(work_dir.iterdir()):
                        raise ValueError("対象ファイルが0件のためスキップします")
            _flatten_single_root(work_dir)

        # 6. 無圧縮 ZIP 作成 (出力 stem は rename_rules 適用後)
        zip_path = parent / f"{stem}.zip"
        tmp_zip = parent / f"{stem}.zip.tmp"
        if dry_run:
            logger.info("[dry-run] write zip: %s", zip_path)
        else:
            _write_uncompressed_zip(work_dir, tmp_zip)
            os.replace(tmp_zip, zip_path)
            logger.info("created: %s", zip_path)
    except BaseException:
        # Ctrl+Cでも、原本をバックアップ先に置いたまま終えない。  pyfltr: allow-comment
        if not dry_run:
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)
            (parent / f"{stem}.zip.tmp").unlink(missing_ok=True)
            if bk_entry.exists() and not target.exists():
                shutil.move(str(bk_entry), str(target))
        raise

    if not dry_run and work_dir is not None:
        shutil.rmtree(work_dir, ignore_errors=True)

    return entry_failures


def _fill_work_dir(
    source: pathlib.Path,
    work_dir: pathlib.Path,
    compiled: _CompiledRules,
    config: RepackConfig,
    *,
    is_pdf: bool,
    is_archive: bool,
) -> list[EntryFailure]:
    if is_pdf:
        _render_pdf(source, work_dir, config.image)
        return []
    if is_archive:
        return _extract_archive(source, work_dir, compiled)
    return _copy_filtered(source, work_dir, compiled)


def _convert_work_dir(work_dir: pathlib.Path, config: RepackConfig, *, log_root: pathlib.Path) -> list[EntryFailure]:
    # 4. 画像変換 (rename_rules はアーカイブ内エントリへ適用しない)
    result = imageconverter.convert_directory(
        work_dir,
        output_type=config.image.output_type,
        max_width=config.image.max_width,
        max_height=config.image.max_height,
        jpeg_quality=config.image.jpeg_quality,
        repack_png=config.image.repack_png,
        remove_failed=True,
        log_root=log_root,
    )
    return [(path.relative_to(work_dir).as_posix(), severity, msg) for path, severity, msg in result.events]


def _trash_backup(backup: pathlib.Path, failures: list[EntryFailure]) -> None:
    if failures:
        logger.warning(
            (
                "エントリ警告/失敗が %d 件あったためバックアップを保持する: %s。"
                "出力ZIPと原本を比較し、欠損がなければこのバックアップを手動で削除できます。"
            ),
            len(failures),
            backup,
        )
        return

    try:
        send2trash.send2trash(str(backup))
        logger.info("trash: %s", backup)
    except OSError as error:
        logger.warning(
            "ゴミ箱送り失敗: %s (%s)。出力ZIPの内容を確認し、不要ならこのバックアップを手動で削除してください。",
            backup,
            error,
        )


def _check_truncated_zip(target: pathlib.Path) -> None:
    r"""先頭が ``PK\\x03\\x04`` で末尾 EOCD を欠く ZIP を ``ValueError`` で拒否する。

    ``zipfile.is_zipfile`` は末尾の End Of Central Directory record を必須とし、
    EOCD を欠いた末尾切り詰め ZIP では ``False`` を返す。先頭 4 バイトが
    ZIP ローカルファイルヘッダーのマジック ``PK\\x03\\x04`` と一致する場合は
    本来 ZIP として生成されたファイルが途中で途絶した可能性が高く、後段の
    libarchive へ渡しても展開途中で停止する。エンドユーザーに再取得を促すため、
    バックアップ作成等の副作用を起こす前にここで明示的に拒否する。

    判定はファイル拡張子を使わない。先頭 4 バイトが一致しないファイル
    (自己解凍 EXE・破損 tar 等) は対象外で、従来通り libarchive へ渡す。
    ディレクトリ入力や読み取り失敗時は何もしない。
    """
    if not target.is_file():
        return
    if zipfile.is_zipfile(target):
        return
    try:
        with target.open("rb") as fp:
            head = fp.read(4)
    except OSError:
        return
    if head == b"PK\x03\x04":
        raise ValueError(
            f"{target.name}: ZIP末尾のCentral Directoryが欠落している。"
            "ファイルが途中で途絶している可能性があるため再取得すること"
        )


def _render_pdf(pdf: pathlib.Path, dest: pathlib.Path, image_config: _ImageConfig) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        images = convert_from_path(str(pdf), size=(None, image_config.max_height))
    except PDFInfoNotInstalledError as e:
        raise RuntimeError(
            "PDF を画像化するには Poppler (pdftoppm) のインストールが必要です。\n"
            "  Debian/Ubuntu: apt-get install poppler-utils\n"
            "  macOS: brew install poppler\n"
            "  Windows: poppler のバイナリを入手して PATH へ追加してください。"
        ) from e
    with tqdm.tqdm(total=len(images), desc="render", unit="page", ascii=True, ncols=100) as pbar:
        for i, image in enumerate(images):
            try:
                image.save(dest / f"{i + 1:04d}.png", "PNG")
            finally:
                image.close()
            pbar.update(1)


@functools.cache
def _load_libarchive() -> typing.Any:
    """libarchive-cを遅延importする（WindowsでのDLL解決を含む）。

    ``import libarchive`` 自体がグローバル副作用を伴い、WindowsではDLL解決の
    過程で例外を送出する。そのため ``repack-archive --help`` や既存テストの
    ``from pytools import repack_archive`` が失敗しないよう、実際にアーカイブ展開が
    必要になる瞬間までロードを遅延させる。

    WindowsではMSYS2由来の ``libarchive-13.dll`` が
    ``~/.local/lib/libarchive/`` 配下に配置されている前提で、``LIBARCHIVE``
    環境変数とDLL探索ディレクトリを補ってからimportする。
    探索条件は導入側の導入済み判定と共有する（``pytools._internal.libarchive_resolver``）。

    importが失敗した場合は復旧手順を含むRuntimeErrorを送出する。
    libarchive-cの未ガードな ``LoadLibrary(None)`` が ``TypeError`` を送出するケースも
    捕捉する必要があるため、ここでは ``Exception`` を広めに捕捉する。
    """
    message = (
        "libarchive の DLL を読み込めませんでした。"
        "Windows では update-dotfiles を再実行すると "
        r"%USERPROFILE%\.local\lib\libarchive\ に libarchive-13.dll と依存DLLを "
        "自動ダウンロードする。再実行後は新しい端末を開き直してから "
        "repack-archive をもう一度実行すること。"
    )

    if not libarchive_resolver.is_loadable():
        raise RuntimeError(message)
    try:
        import libarchive  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001  # 取り込み失敗を案内付きのRuntimeErrorへ変換する
        raise RuntimeError(message) from e
    return libarchive


def _extract_archive(archive: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
    r"""アーカイブ形式に応じて展開エンジンを切り替える。

    ZIPはPython標準の ``zipfile`` を使い、エンコーディング判定とパス検証を本ツール側で掌握する。
    Windows版libarchive-cは非UTF-8エントリ名（CP932など）をLatin-1相当でstr化するため、
    SJISの2バイト目に含まれる ``0x5C`` がバックスラッシュとして混入し
    Python側でディレクトリ区切りと誤認される事故が起きる。zipfileは
    中央ディレクトリのバイト列とbit 11（Unicode flag）を直接扱えるため、
    本ツール側でエンコーディング判定を掌握できる。
    ZIP以外（RAR / 7z / tarなど）はlibarchive-cに委ねる。個別エントリの ``OSError`` は
    捕捉してスキップし、（エントリパス, severity, エラー文字列）のリストとして戻り値で返す。
    アーカイブ全体での致命的エラーは再送出する。

    末尾 EOCD を欠いた破損 ZIP（先頭は ``PK\\x03\\x04`` だが ``is_zipfile`` が ``False``）
    は ``_process_target`` 冒頭の ``_check_truncated_zip`` で事前に拒否されるため、
    ここには到達しない。
    """
    if zipfile.is_zipfile(archive):
        return _extract_zip(archive, dest, compiled)
    return _extract_with_libarchive(archive, dest, compiled)


def _prepare_archive_entry(
    archive: pathlib.Path,
    entry_path: str,
    *,
    is_dir: bool,
    compiled: _CompiledRules,
    failures: list[EntryFailure],
) -> str | None:
    """両展開器でパスの安全性と除外を判定し、展開する相対パスを返す。"""

    normalized = entry_path.rstrip("/") if is_dir else entry_path
    if not pytilpack.zipfile.is_safe_relative_path(normalized):
        failures.append(
            (
                entry_path,
                "error",
                "不正なパスのためスキップ。バックアップを保持します。安全な相対パスを持つ原本を再取得して再実行してください。",
            )
        )
        logger.warning(
            "%s: 不正なパスのためスキップ: %r。バックアップを保持します。"
            "安全な相対パスを持つ原本を再取得して再実行してください。",
            archive.name,
            entry_path,
        )
        return None
    if not is_dir and compiled.should_ignore_file(pathlib.PurePosixPath(normalized).name):
        return None
    return normalized


def _archive_filter_entries(
    entries: typing.Iterable[tuple[str, bool]], compiled: _CompiledRules
) -> typing.Iterator[tuple[pathlib.PurePath, bool]]:
    for name, is_dir in entries:
        normalized = name.rstrip("/") if is_dir else name
        if normalized and pytilpack.zipfile.is_safe_relative_path(normalized):
            path = pathlib.PurePath(normalized)
            if is_dir or not compiled.should_ignore_file(path.name):
                yield path, is_dir


def _excluded_entry(normalized: str, *, is_dir: bool, excluded: set[pathlib.PurePath]) -> bool:
    if not excluded:
        return False
    path = pathlib.PurePath(normalized)
    return _under_excluded(path if is_dir else path.parent, excluded)


def _record_extraction_failure(archive: pathlib.Path, entry_path: str, error: OSError, failures: list[EntryFailure]) -> None:
    """継続する展開失敗を集計し、バックアップを使う復旧操作を表示する。"""
    failures.append((entry_path, "error", str(error)))
    logger.warning(
        "%s: エントリ展開失敗: %s (%s)。後続エントリは続行します。"
        "バックアップを保持し、原本の破損と展開先の権限・空き容量を確認して再実行してください。",
        archive.name,
        entry_path,
        error,
    )


def _create_extraction_path(dest: pathlib.Path, normalized: str, *, is_dir: bool) -> pathlib.Path | None:
    out_path = dest / normalized
    if is_dir:
        out_path.mkdir(parents=True, exist_ok=True)
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    return out_path


def _extract_zip(archive: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
    r"""``zipfile`` でストリーミング展開する。無視対象エントリはディスクに書かない。

    エンコーディング判定はエントリ単位で ``pytilpack.zipfile.decode_zipinfo_filename`` に委ねる。
    展開順は decode 後のエントリ名を natsort キーとした自然順 (デコード結果が空のエントリは
    末尾扱い) に並べ替える。
    Zip Slip 対策とエンコーディング崩れの保険として、``..``・先頭 ``/``・
    バックスラッシュ・``:``・Windows 流のドライブ表記を含むパスは
    ``pytilpack.zipfile.is_safe_relative_path`` で除外し、failures に追加する。
    NUL 文字は ``decode_zipinfo_filename`` 側で切り詰められて吸収される。
    ignoreフィルタ適用後の対象エントリが0件の場合は ``ValueError`` を送出する。
    """
    dest.mkdir(parents=True, exist_ok=True)
    failures: list[EntryFailure] = []
    target_count = file_count = 0
    with zipfile.ZipFile(archive) as zf:
        infos = [(info, pytilpack.zipfile.decode_zipinfo_filename(info) or "") for info in zf.infolist()]
        infos = list(natsort.natsorted(infos, key=lambda item: item[1] or "￿"))
        excluded = compiled.excluded_directories(
            _archive_filter_entries(((name, info.is_dir() or name.endswith("/")) for info, name in infos), compiled)
        )
        with tqdm.tqdm(total=len(infos), desc="extract", unit="file", ascii=True, ncols=100) as pbar:
            for info, entry_path in infos:
                pbar.update(1)
                if not entry_path:
                    continue
                is_dir = info.is_dir() or entry_path.endswith("/")
                normalized = _prepare_archive_entry(archive, entry_path, is_dir=is_dir, compiled=compiled, failures=failures)
                if normalized is None or _excluded_entry(normalized, is_dir=is_dir, excluded=excluded):
                    continue
                target_count += 1
                file_count += not is_dir
                try:
                    out_path = _create_extraction_path(dest, normalized, is_dir=is_dir)
                    if out_path is None:
                        continue
                    with zf.open(info) as src, out_path.open("wb") as fp:
                        shutil.copyfileobj(src, fp)
                except OSError as e:
                    _record_extraction_failure(archive, entry_path, e, failures)
    if target_count == 0 or (excluded and file_count == 0):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _extract_with_libarchive(archive: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
    """libarchive-cでZIP以外のアーカイブをストリーミング展開する。

    エントリ数を取るため一度全エントリを走査してから本展開を行う2パス構成。
    libarchiveは逐次走査しかできないため、tqdmのtotalを埋めるには事前に
    エントリ数を数える以外の手段がない。

    展開順は元アーカイブ記録順のまま据え置く（逐次走査制約のため事前ソート不可）。
    最終ZIPのnatsort順揃えは後段の ``_write_uncompressed_zip`` が担当する。
    ZIP経路と同じ安全な相対パス検証を出力パス構築前に適用し、作業領域外への
    書き込みにつながるエントリはfailuresへ記録してスキップする。
    ignoreフィルタ適用後の対象エントリが0件の場合は ``ValueError`` を送出する。
    """
    libarchive = _load_libarchive()
    count = 0
    with libarchive.file_reader(str(archive)) as reader:

        def names() -> typing.Iterator[tuple[str, bool]]:
            nonlocal count
            for entry in reader:
                count += 1
                yield entry.pathname or "", entry.isdir

        if compiled.ignore_dir_patterns or compiled.conditional_ignore_dirs:
            excluded = compiled.excluded_directories(_archive_filter_entries(names(), compiled))
        else:
            count = sum(1 for _ in reader)
            excluded = set()
    dest.mkdir(parents=True, exist_ok=True)
    failures: list[EntryFailure] = []
    target_count = file_count = 0
    with (
        tqdm.tqdm(total=count, desc="extract", unit="file", ascii=True, ncols=100) as pbar,
        libarchive.file_reader(str(archive)) as reader,
    ):
        for entry in reader:
            pbar.update(1)
            entry_path = entry.pathname or ""
            if not entry_path:
                continue
            is_dir = entry.isdir
            normalized = _prepare_archive_entry(archive, entry_path, is_dir=is_dir, compiled=compiled, failures=failures)
            if normalized is None or _excluded_entry(normalized, is_dir=is_dir, excluded=excluded):
                continue
            target_count += 1
            file_count += not is_dir
            try:
                out_path = _create_extraction_path(dest, normalized, is_dir=is_dir)
                if out_path is None:
                    continue
                with out_path.open("wb") as fp:
                    for block in entry.get_blocks():
                        fp.write(block)
            except OSError as e:
                _record_extraction_failure(archive, entry_path, e, failures)
    if target_count == 0 or (excluded and file_count == 0):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _copy_filtered(src: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
    """ディレクトリを再帰コピーしつつ、無視対象を省く。

    走査順は POSIX 区切りの相対パスを natsort キーとする自然順に揃える。
    個別ファイルの ``OSError`` は捕捉して (相対パス, severity, エラー文字列) のリストとして返す。
    ignoreフィルタ適用後の対象ファイルが0件の場合は ``ValueError`` を送出する。
    """
    dest.mkdir(parents=True, exist_ok=True)
    failures: list[EntryFailure] = []
    target_count = file_count = 0
    candidates = [
        (item.relative_to(src), item.is_dir())
        for item in src.rglob("*")
        if item.is_dir() or (item.is_file() and not compiled.should_ignore_file(item.name))
    ]
    excluded = compiled.excluded_directories(iter(candidates))
    for rel, is_dir in natsort.natsorted(candidates, key=lambda item: item[0].as_posix()):
        if _under_excluded(rel if is_dir else rel.parent, excluded):
            continue
        target_count += 1
        file_count += not is_dir
        try:
            target = dest / rel
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src / rel, target)
        except OSError as e:
            failures.append((rel.as_posix(), "error", str(e)))
            logger.warning(
                (
                    "%s: エントリコピー失敗: %s (%s)。"
                    "後続エントリは続行します。"
                    "バックアップを保持し、コピー元とコピー先の権限・空き容量を確認して再実行してください。"
                ),
                src.name,
                rel,
                e,
            )
    if target_count == 0 or (excluded and file_count == 0):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _remove_ignored_directories(work_dir: pathlib.Path, compiled: _CompiledRules) -> bool:
    candidates = sorted(
        (path for path in work_dir.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    removed = False
    for path in candidates:
        if any(pattern.search(path.name) for pattern in compiled.ignore_dir_patterns):
            shutil.rmtree(path)
            removed = True
    return removed


def _flatten_single_root(work_dir: pathlib.Path) -> None:
    pytilpack.pathlib.delete_empty_dirs(work_dir, keep_root=True)
    while True:
        entries = list(work_dir.iterdir())
        if len(entries) != 1 or not entries[0].is_dir():
            return
        inner = entries[0]

        staging = _reserve_flatten_staging(inner)
        inner.rename(staging)
        for child in list(staging.iterdir()):
            shutil.move(str(child), str(work_dir / child.name))
        staging.rmdir()


def _reserve_flatten_staging(inner: pathlib.Path) -> pathlib.Path:
    parent = inner.parent
    base = f"{inner.name}.__flatten_tmp__"
    candidate = parent / base
    index = 0
    while candidate.exists():
        index += 1
        candidate = parent / f"{base}{index}"
    return candidate


def _write_uncompressed_zip(work_dir: pathlib.Path, zip_path: pathlib.Path) -> None:
    """作業ディレクトリ配下を無圧縮ZIPとして出力する。

    エントリ順はPOSIX区切りの相対パスをnatsortキーとする自然順に揃える。
    """
    files = list(
        natsort.natsorted(
            (p for p in work_dir.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(work_dir).as_posix(),
        )
    )
    with (
        tqdm.tqdm(total=len(files), desc="zip", unit="file", ascii=True, ncols=100) as pbar,
        zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, strict_timestamps=False) as zf,
    ):
        for file in files:
            rel = file.relative_to(work_dir).as_posix()
            zf.write(file, arcname=rel)
            pbar.update(1)


if __name__ == "__main__":
    main()
