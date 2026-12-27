# PYTHON_ARGCOMPLETE_OK

import argparse
import contextlib
import fnmatch
import functools
import logging
import pathlib
import re
import shutil
import stat
import sys
import typing
import zipfile
lazy import concurrent.futures
lazy import multiprocessing

import pydantic
from agent_toolkit._common import atomic_file, private_directory
lazy import natsort
lazy import pytilpack.pathlib
lazy import pytilpack.zipfile
lazy import send2trash
lazy import tqdm
lazy import yaml
lazy from pdf2image import convert_from_path, pdfinfo_from_path
lazy from pdf2image.exceptions import PDFInfoNotInstalledError, PDFSyntaxError

from pytools._internal import file_ops, libarchive_resolver, repack_archive_args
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
            try:
                _trash_backup(backup_root / target.name, entry_failures)
            except Exception as error:  # noqa: BLE001  # 対象ごとの失敗を記録し、失敗一覧へ加える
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

    links: dict[pathlib.Path, pathlib.Path | None] = {}
    if dry_run:
        logger.info("[dry-run] backup: %s -> %s", target, bk_entry)
    else:
        if not is_archive:
            links = _link_destinations(target)
        shutil.move(str(target), str(bk_entry))

    source_for_extract = bk_entry
    entry_failures: list[EntryFailure] = []
    workspace: pathlib.Path | None = None
    try:
        if dry_run:
            work_dir = parent / f"{stem}.__dry_run__"
            logger.info("[dry-run] mkworkdir: %s", work_dir)
        else:
            workspace = private_directory.make_temporary(parent, _WORKDIR_PREFIX)
            work_dir = workspace / "files"

        if dry_run:
            label = "render pdf" if is_pdf else "extract" if is_archive else "copy filtered"
            logger.info("[dry-run] %s %s -> %s", label, source_for_extract, work_dir)
        else:
            entry_failures.extend(
                _fill_work_dir(source_for_extract, work_dir, compiled, config, links, is_pdf=is_pdf, is_archive=is_archive)
            )
            entry_failures.extend(_convert_work_dir(work_dir, config, log_root=target.parent))
            if compiled.ignore_dir_patterns and not is_pdf and not any(file_ops.is_file(p) for p in _work_entries(work_dir)):
                deferred = _CompiledRules(
                    compiled.ignore_file_patterns, [], compiled.conditional_ignore_dirs, compiled.rename_rules
                )
                entry_failures = _fill_work_dir(
                    source_for_extract, work_dir, deferred, config, links, is_pdf=False, is_archive=is_archive
                )
                entry_failures.extend(_convert_work_dir(work_dir, config, log_root=target.parent))
                _flatten_single_root(work_dir)
                if _remove_ignored_directories(work_dir, compiled):
                    _flatten_single_root(work_dir)
                    if not any(work_dir.iterdir()):
                        raise ValueError("対象ファイルが0件のためスキップします")
            _flatten_single_root(work_dir)

        zip_path = parent / f"{stem}.zip"
        if dry_run:
            logger.info("[dry-run] write zip: %s", zip_path)
        else:
            tmp_zip = work_dir.with_name("output.zip")
            _write_uncompressed_zip(work_dir, tmp_zip)
            atomic_file.replace_file(tmp_zip, zip_path)
            logger.info("created: %s", zip_path)
    except BaseException:
        if not dry_run and bk_entry.exists() and not target.exists():
            shutil.move(str(bk_entry), str(target))
        raise
    finally:
        if workspace is not None:
            shutil.rmtree(workspace, ignore_errors=True)

    return entry_failures


def _fill_work_dir(
    source: pathlib.Path,
    work_dir: pathlib.Path,
    compiled: _CompiledRules,
    config: RepackConfig,
    links: dict[pathlib.Path, pathlib.Path | None],
    *,
    is_pdf: bool,
    is_archive: bool,
) -> list[EntryFailure]:
    if is_pdf:
        return _render_pdf(source, work_dir, config.image)
    if is_archive:
        return _extract_archive(source, work_dir, compiled)
    return _copy_filtered(source, work_dir, compiled, links)


def _convert_work_dir(work_dir: pathlib.Path, config: RepackConfig, *, log_root: pathlib.Path) -> list[EntryFailure]:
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
    r"""``zipfile.is_zipfile`` は末尾の End Of Central Directory record を必須とし、EOCD を欠いた末尾切り詰め ZIP では ``
    False`` を返す。
    先頭 4 バイトがZIP ローカルファイルヘッダーのマジック ``PK\\x03\\x04`` と一致する場合は本来 ZIP として生成された
    ファイルが途中で途絶した可能性が高く、後段のlibarchive へ渡しても展開途中で停止する。
    pyfltr: allow-comment(判断の理由)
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


def _render_pdf(pdf: pathlib.Path, dest: pathlib.Path, image_config: _ImageConfig) -> list[EntryFailure]:
    dest.mkdir(parents=True, exist_ok=True)
    convert = functools.partial(convert_from_path, str(pdf), size=(None, image_config.max_height))
    reasons: list[str] = []
    try:
        try:
            images = convert(strict=True)
        except PDFSyntaxError as error:
            images = convert()
            reasons.append(" / ".join(str(error).split("\n")).strip(" /"))
        page_count = pdfinfo_from_path(str(pdf))["Pages"]
    except PDFInfoNotInstalledError as e:
        raise RuntimeError(
            "PDF を画像化するには Poppler (pdftoppm) のインストールが必要です。\n"
            "  Debian/Ubuntu: apt-get install poppler-utils\n"
            "  macOS: brew install poppler\n"
            "  Windows: poppler のバイナリを入手して PATH へ追加してください。"
        ) from e
    if not images:
        raise ValueError("PDFのページを1枚も画像にできませんでした")
    if len(images) != page_count:
        reasons.append(f"{page_count}ページのうち{len(images)}ページだけを画像にできました")
    for reason in reasons:
        logger.warning(
            "%s: PDFの一部を正しく描画できませんでした: %s。"
            "バックアップを保持します。出力ZIPと原本を比べ、欠けたページは原本から取り出すか、原本を再取得して再実行してください。",
            pdf.name,
            reason,
        )
    with tqdm.tqdm(total=len(images), desc="render", unit="page", ascii=True, ncols=100) as pbar:
        for i, image in enumerate(images):
            try:
                image.save(dest / f"{i + 1:04d}.png", "PNG")
            finally:
                image.close()
            pbar.update(1)
    return [(pdf.name, "error", reason) for reason in reasons]


@functools.cache
def _load_libarchive() -> typing.Any:
    """``import libarchive`` 自体がグローバル副作用を伴い、WindowsではDLL解決の過程で例外を送出する。
    libarchive-cの未ガードな ``LoadLibrary(None)`` が ``TypeError`` を送出するケースも捕捉する必要があるため、ここで
    は ``Exception`` を広めに捕捉する。 pyfltr: allow-comment(外部制約)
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
    r"""Windows版libarchive-cは非UTF-8エントリ名（CP932など）をLatin-1相当でstr化するため、SJISの2バイト目に含まれる ``
    0x5C`` がバックスラッシュとして混入しPython側でディレクトリ区切りと誤認される事故が起きる。
    pyfltr: allow-comment(外部制約)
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


_UNNAMED_ENTRY = "（名前のない項目）"


def _record_extraction_failure(archive: pathlib.Path, entry_path: str, error: OSError, failures: list[EntryFailure]) -> None:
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


def _open_new(path: pathlib.Path, mode: int, *, is_hardlink: bool = False) -> typing.BinaryIO:
    if is_hardlink or stat.S_ISLNK(mode):
        raise OSError("リンクは展開できません")
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        raise OSError("通常のファイルではないため展開できません")
    try:
        return path.open("xb")
    except FileExistsError as error:
        raise OSError("同じ場所へ展開する項目が書庫内に複数あります") from error


def _extract_zip(archive: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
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
                    _record_extraction_failure(archive, _UNNAMED_ENTRY, OSError("項目名が空です"), failures)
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
                    with zf.open(info) as src, _open_new(out_path, info.external_attr >> 16) as fp:
                        shutil.copyfileobj(src, fp)
                except OSError as e:
                    _record_extraction_failure(archive, entry_path, e, failures)
    if target_count == 0 or (excluded and file_count == 0):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _extract_with_libarchive(archive: pathlib.Path, dest: pathlib.Path, compiled: _CompiledRules) -> list[EntryFailure]:
    """libarchiveは逐次走査しかできないため、tqdmのtotalを埋めるには事前にエントリ数を数える以外の手段がない。
    pyfltr: allow-comment(外部制約)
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
                _record_extraction_failure(archive, _UNNAMED_ENTRY, OSError("項目名が空です"), failures)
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
                with _open_new(out_path, entry.filetype, is_hardlink=entry.islnk) as fp:
                    for block in entry.get_blocks():
                        fp.write(block)
            except OSError as e:
                _record_extraction_failure(archive, entry_path, e, failures)
    if target_count == 0 or (excluded and file_count == 0):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _link_destinations(root: pathlib.Path) -> dict[pathlib.Path, pathlib.Path | None]:
    """原本はバックアップ先へ動かした後に読むため、相対リンクは途中のどこかで別のファイルを指しうる。
    動かす前と後の最終的なリンク先を比べて見分ける。 pyfltr: allow-comment(判断の理由)
    """
    base = root.resolve()
    found: dict[pathlib.Path, pathlib.Path | None] = {}
    for path in file_ops.scan(root, file_ops.Failures(), ignore=lambda _path: True):
        if not path.is_symlink():
            continue
        try:
            destination = path.resolve(strict=True)
        except OSError:
            found[path.relative_to(root)] = None
            continue
        found[path.relative_to(root)] = destination.relative_to(base) if destination.is_relative_to(base) else destination
    return found


def _copy_filtered(
    src: pathlib.Path,
    dest: pathlib.Path,
    compiled: _CompiledRules,
    links: dict[pathlib.Path, pathlib.Path | None],
) -> list[EntryFailure]:
    dest.mkdir(parents=True, exist_ok=True)
    scan_errors = file_ops.Failures()
    target_count = file_count = 0
    moved_links = _link_destinations(src)
    candidates = []
    for item in file_ops.scan(src, scan_errors):
        with scan_errors.keep_going(item):
            is_dir = file_ops.is_dir(item)
            if is_dir or not compiled.should_ignore_file(item.name):
                candidates.append((item.relative_to(src), is_dir))
    failures: list[EntryFailure] = [(path.relative_to(src).as_posix(), "error", reason) for path, reason in scan_errors.details]
    unreadable = {path for path, _ in scan_errors.details}
    excluded = compiled.excluded_directories(iter(candidates))
    for rel, is_dir in natsort.natsorted(candidates, key=lambda item: item[0].as_posix()):
        if src / rel in unreadable or _under_excluded(rel if is_dir else rel.parent, excluded):
            continue
        target_count += 1
        file_count += not is_dir
        try:
            target = dest / rel
            if is_dir:
                if (src / rel).is_symlink():
                    raise OSError("フォルダを指すリンクはコピーできません")
                target.mkdir(parents=True, exist_ok=True)
            elif moved_links.get(rel) != links.get(rel):
                raise OSError("フォルダの外などを指し、バックアップ先へ移すと元の内容を読めなくなるリンクはコピーできません")
            elif not file_ops.is_file(src / rel):
                raise OSError("リンク先がないか、通常のファイルではないためコピーできません")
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
    if not scan_errors.count and (target_count == 0 or (excluded and file_count == 0)):
        raise ValueError("対象ファイルが0件のためスキップします")
    return failures


def _work_entries(work_dir: pathlib.Path) -> list[pathlib.Path]:
    failures = file_ops.Failures()
    entries = file_ops.scan(work_dir, failures)
    if failures.details:
        path, reason = failures.details[0]
        raise OSError(f"{path}: {reason}")
    return entries


def _remove_ignored_directories(work_dir: pathlib.Path, compiled: _CompiledRules) -> bool:
    candidates = sorted(
        (path for path in _work_entries(work_dir) if file_ops.is_dir(path)),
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
    files = list(
        natsort.natsorted(
            (p for p in _work_entries(work_dir) if file_ops.is_file(p)),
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
