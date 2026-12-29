import argparse
import contextlib
import dataclasses
import datetime
import hashlib
import os
import pathlib
import re
import stat
import sys
import uuid
import zlib
from collections.abc import Generator, Iterable, Iterator, Mapping

from agent_toolkit._atk import git_sync, git_sync_lock, outcome, secret_values, wi_save
from agent_toolkit._atk.wi import entries, sync
from agent_toolkit._atk.wi.constants import HISTORY_NAME as HISTORY_NAME
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import message_format
from agent_toolkit._common.rejection import Check

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", re.IGNORECASE)
_RETIRED_COUNTER = "cumulative-bytes"
"""旧バージョンが全WIの合計を書くファイル。

旧バージョンが動くホストのために残し、読み書きしない。 pyfltr: allow-comment(判断の理由)
"""


HISTORY_MARKER = re.compile(
    r"^<!-- atk:history:([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}) -->\r?\n", re.MULTILINE
)


def _valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name) and not name.endswith(".") and not _RESERVED.fullmatch(name.split(".")[0]))


def validate_name(name: str) -> None:
    if not _valid_name(name):
        raise _rejected(
            f"添付名に使用できない名前: {name!r}",
            next_action="半角英数字で始め、半角英数字・ピリオド・下線・ハイフンだけの128文字以内の名前にする",
        )


def _safe_stat(path: pathlib.Path, *, directory: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or not (
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    ):
        raise ValueError(Check.DATA.explain(f"添付の保存先に通常のファイルまたはディレクトリ以外がある: {path}"))
    return info


def _directory(private_notes: pathlib.Path, filename: str) -> pathlib.Path:
    if not filename.endswith(".md"):
        raise ValueError(Check.MISTAKE.explain("WIのファイル名を指定する"))
    stem = filename[:-3]
    validate_name(stem)
    if stem.casefold() == _RETIRED_COUNTER:
        raise ValueError(Check.DATA.explain("旧バージョンの記録ファイルと同名のWIには添付できない"))
    root = private_notes / "attachments"
    _safe_stat(root, directory=True)
    folder = root / stem
    _safe_stat(folder, directory=True)
    return folder


def _items(private_notes: pathlib.Path, filename: str) -> list[pathlib.Path]:
    if _safe_stat(private_notes / "attachments", directory=True) is None:
        return []
    if not filename.endswith(".md") or not _valid_name(filename[:-3]) or filename[:-3].casefold() == _RETIRED_COUNTER:
        return []
    folder = _directory(private_notes, filename)
    if not folder.exists():
        return []
    return sorted(folder.iterdir())


def _is_attachment(item: pathlib.Path) -> bool | None:
    try:
        return _valid_name(item.name) and stat.S_ISREG(item.lstat().st_mode)
    except FileNotFoundError:
        return None


def paths(private_notes: pathlib.Path, filename: str) -> list[pathlib.Path]:
    return [item for item in _items(private_notes, filename) if _is_attachment(item)]


def skipped_names(private_notes: pathlib.Path, filename: str) -> list[str]:
    return [item.name for item in _items(private_notes, filename) if _is_attachment(item) is False]


def paths_for_removal(private_notes: pathlib.Path, wi_paths: Iterable[pathlib.Path]) -> list[pathlib.Path]:
    return [item for wi_path in wi_paths for item in paths(private_notes, wi_path.name)]


def _read(path: pathlib.Path, limit: int) -> bytes:
    if _safe_stat(path) is None:
        raise FileNotFoundError(path)
    with path.open("rb") as file:
        return file.read(limit + 1)


_LIMIT_MIB = {"file": 5, "item": 20, "total": 500}


def _limit(kind: str) -> int:
    return _LIMIT_MIB[kind] * 1024 * 1024


SCREEN_LIMITS = {kind: _limit(kind) for kind in ("file", "item")}


_LIMIT_LABELS = {"file": "1ファイル", "item": "1件のWIの合計", "total": "全WIの合計"}


_LIMIT_ACTIONS = {
    "file": "{name}を小さくするか分割して添付し直す",
    "item": "{name}を小さくするか、ほかの添付を外す",
    "total": "{name}を残りの容量に収まる大きさにするか、外す。使っていない添付を`atk wi detach`で外しても減る",
}


def _limit_reason(kind: str, current: int, limit: int) -> str:
    return f"添付の上限超過（{_LIMIT_LABELS[kind]}、追加後: {current}バイト、上限: {limit}バイト）"


def _limit_error(kind: str, current: int, limit: int) -> ValueError:
    return ValueError(Check.MISTAKE.explain(_limit_reason(kind, current, limit)))


def _is_png(data: bytes) -> bool:
    if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        return False
    chunks = memoryview(data)
    offset = 8
    has_pixels = False
    while offset + 12 <= len(chunks):
        length = int.from_bytes(chunks[offset : offset + 4], "big")
        end = offset + 8 + length
        if end + 4 > len(chunks):
            return False
        kind = data[offset + 4 : offset + 8]
        if zlib.crc32(chunks[offset + 4 : end]) != int.from_bytes(chunks[end : end + 4], "big"):
            return False
        if kind == b"IDAT":
            has_pixels |= length > 0
        if kind == b"IEND":
            return has_pixels and length == 0 and end + 4 == len(chunks)
        offset = end + 4
    return False


def raster_type(data: bytes) -> str | None:
    if _is_png(data):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 14 and data.endswith(b";"):
        return "image/gif"
    if (
        len(data) >= 20
        and data[:4] == b"RIFF"
        and data[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X")
        and int.from_bytes(data[4:8], "little") == len(data) - 8
    ):
        return "image/webp"
    return None


def read_attachment(private_notes: pathlib.Path, filename: str, name: str) -> tuple[bytes, str | None]:
    validate_name(name)
    limit = _limit("file")
    data = _read(_directory(private_notes, filename) / name, limit)
    if len(data) > limit:
        raise _limit_error("file", len(data), limit)
    return data, raster_type(data)


def _contains_secret(data: bytes, catalog: secret_values.Catalog) -> bool:
    """文字でないデータにだけ使う。 pyfltr: allow-comment(判断の理由)"""
    # 秘匿値の名前はASCIIなので、NULのないデータはUTF-16・32の秘匿値を含まない。
    # 大きな添付では検査の間に画面の応答も止まるため、結果の変わらない文字コードを省く。
    # pyfltr: allow-comment(判断の理由)
    encodings = ["latin-1"]
    if not data.isascii():
        encodings.append("utf-8")
    if b"\0" in data:
        encodings += ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeError:
            continue
        if secret_values.redact_for_storage(text, catalog) != text:
            return True
    return False


_NOT_TEXT = re.compile(r"[\0-\x07\x0b\x0e-\x1a\x1c-\x1f]")


def mask(data: bytes, catalog: secret_values.Catalog) -> bytes:
    """画像や書庫の中身を書き換えると壊れるため、文字のデータだけを伏せる。 pyfltr: allow-comment(判断の理由)"""
    if raster_type(data) is not None:
        return data
    if b"\0" not in data:
        # 文字コードを決めずに伏せるため、UTF-8として読めないバイトはそのまま残す。 pyfltr: allow-comment(判断の理由)
        text = data.decode("utf-8", errors="surrogateescape")
        masked = secret_values.redact_for_storage(text, catalog)
        return data if masked == text else masked.encode("utf-8", errors="surrogateescape")
    for encoding in ("utf-32-le", "utf-32-be", "utf-16-le", "utf-16-be"):
        try:
            text = data.decode(encoding)
        except UnicodeError:
            continue
        if _NOT_TEXT.search(text):
            continue
        masked = secret_values.redact_for_storage(text, catalog)
        if masked != text:
            return masked.encode(encoding)
    return data


def has_marker(data: bytes) -> bool:
    encodings = ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
    return any(message_format.SECRET_MARKER_PREFIX.encode(encoding) in data for encoding in encodings)


def _report_masked(names: Iterable[str]) -> None:
    if names := list(names):
        # 値を標準出力へ返すコマンドの途中でも保存するため、標準エラーへ書く。 pyfltr: allow-comment(判断の理由)
        print(f"{outcome.INFO_PREFIX}秘匿値を伏せて保存した: {'、'.join(names)}", file=sys.stderr)


def _stored(root: pathlib.Path) -> int:
    return sum(item.stat().st_size for item in root.glob("*/*") if item.is_file())


def _rejected(reason: str, *, next_action: str, check: Check = Check.MISTAKE) -> WebInputError:
    return WebInputError(check.explain(reason), next_action=next_action)


class AttachmentConflict(RuntimeError):
    pass


@dataclasses.dataclass
class Changes:
    added: Iterable[tuple[str, bytes]] = ()
    removed: Mapping[str, str | None] = dataclasses.field(default_factory=dict)
    reports: bool = True
    paths: list[pathlib.Path] = dataclasses.field(default_factory=list, init=False)
    masked: list[str] = dataclasses.field(default_factory=list, init=False)
    saved_post_id: str | None = dataclasses.field(default=None, init=False)
    added_hashes: dict[str, str] = dataclasses.field(default_factory=dict, init=False)

    @contextlib.contextmanager
    def applied(self, private_notes: pathlib.Path, filename: str) -> Generator[None]:
        folder = _directory(private_notes, filename)
        existing = {item.name: item for item in paths(private_notes, filename)}
        removed = [_removable(existing, name) for name in self.removed]
        originals = {}
        checked = {}
        for path in removed:
            expected = self.removed[path.name]
            if expected is None:
                originals[path] = path.read_bytes()
            else:
                _verify(path, path, expected)
                checked[path] = expected
        kept = [item for item in existing.values() if item not in removed]
        stored = _stored(folder.parent) - sum(path.stat().st_size for path in removed)
        pending, self.masked = _checked_additions(folder, kept, self.added, stored=stored)
        self.added_hashes = {path.name: hashlib.sha256(data).hexdigest() for path, data in pending.items()}
        self.paths = list(dict.fromkeys([*pending, *removed]))
        with contextlib.ExitStack() as stack:
            for path, expected in checked.items():
                stack.enter_context(_detached(path, expected))
            installed = []
            try:
                for path in originals:
                    if path not in pending:
                        wi_save.remove(path)
                for path, data in pending.items():
                    try:
                        wi_save.write(path, data, exclusive=path in checked)
                    except FileExistsError as error:
                        raise AttachmentConflict(f"編集中に添付が変わりました: {path.name}") from error
                    installed.append(path)
                for path in checked:
                    if path not in pending and path.exists():
                        raise AttachmentConflict(f"編集中に添付が変わりました: {path.name}")
                yield
            except BaseException:
                for path in installed:
                    if path.is_file() and path.read_bytes() == pending[path]:
                        wi_save.remove(path, missing_ok=True)
                for path, data in originals.items():
                    wi_save.write(path, data)
                raise
        if self.reports:
            _report_masked(self.masked)

    def relative_paths(self, private_notes: pathlib.Path) -> list[str]:
        return [path.relative_to(private_notes).as_posix() for path in self.paths]


def _verify(path: pathlib.Path, current: pathlib.Path, expected: str) -> None:
    if _safe_stat(current) is None or hashlib.sha256(current.read_bytes()).hexdigest() != expected:
        raise AttachmentConflict(f"編集中に添付が変わりました: {path.name}")


@contextlib.contextmanager
def _detached(path: pathlib.Path, expected: str) -> Generator[None]:
    journal = git_sync_lock.journal_for(path)
    if journal:
        change = journal.remember(path, None)
        moved = journal.directory / (hashlib.sha256(change.name.encode()).hexdigest() + ".removed")
    else:
        moved = path.with_name(f".{uuid.uuid4().hex}.removed")
    try:
        path.rename(moved)
    except FileNotFoundError as error:
        raise AttachmentConflict(f"編集中に添付が変わりました: {path.name}") from error
    try:
        _verify(path, moved, expected)
        yield
    except BaseException:
        try:
            os.link(moved, path)
        except FileExistsError as error:
            raise AttachmentConflict(f"編集中に添付が再作成されました: {path.name}。移動した添付: {moved}") from error
        if not journal:
            moved.unlink()
        raise
    if not journal:
        moved.unlink()


def _removable(existing: dict[str, pathlib.Path], name: str) -> pathlib.Path:
    validate_name(name)
    if name not in existing:
        raise _rejected(
            f"添付が見つからない: {name}",
            next_action="画面では「保存」をもう一度押す。CLIでは`atk wi attachments <WI>`で今の添付を確かめる",
        )
    path = existing[name]
    if name.casefold() == HISTORY_NAME and HISTORY_MARKER.match(_read(path, 128).decode("ascii", errors="replace")):
        raise _rejected(
            "経緯は添付の削除では消せない",
            next_action="内容は`atk wi show <WI> --history`で確認する",
            check=Check.DATA,
        )
    return path


def _checked_additions(
    folder: pathlib.Path, existing: list[pathlib.Path], added: Iterable[tuple[str, bytes]], *, stored: int
) -> tuple[dict[pathlib.Path, bytes], list[str]]:
    total = stored
    current = sum(item.stat().st_size for item in existing)
    names = {item.name.casefold() for item in existing}
    pending: dict[pathlib.Path, bytes] = {}
    masked: list[str] = []
    rename = "別の名前にして添付し直す"
    catalog: secret_values.Catalog | None = None
    for name, data in added:
        validate_name(name)
        if name.casefold() == HISTORY_NAME:
            raise _rejected("history.mdは経緯の記録に使うため、別の添付名を指定する", next_action=rename, check=Check.MISTAKE)
        if name.casefold() in names:
            raise _rejected(f"同名の添付がある: {name}", next_action=rename, check=Check.MISTAKE)
        names.add(name.casefold())
        catalog = catalog or secret_values.collect()
        original = data
        if len(data) <= _limit("file") and (data := mask(data, catalog)) != original:
            masked.append(name)
        current += len(data)
        total += len(data)
        for kind, size in (("file", len(data)), ("item", current), ("total", total)):
            if size > _limit(kind):
                raise _rejected(
                    f"{name}を添付できない。現在の全WIの合計: {stored}バイト。{_limit_reason(kind, size, _limit(kind))}",
                    next_action=_LIMIT_ACTIONS[kind].format(name=name),
                )
        if (b"\0" in data or raster_type(data) is not None) and _contains_secret(data, catalog):
            raise _rejected(
                f"文字でない添付に秘匿値が含まれ、伏せられない: {name}",
                next_action=f"{name}を外すか、秘匿値を除いたファイルを添付し直す",
                check=Check.SECRET,
            )
        pending[folder / name] = data
    return pending, masked


def read_source(source: pathlib.Path) -> bytes:
    try:
        with source.open("rb") as file:
            return file.read(_limit("file") + 1)
    except OSError as error:
        raise WebInputError(
            f"添付を読めない: {source}（{error}）", next_action="ファイルのパスと読み取り権限を確認して再実行する"
        ) from error


def _read_sources(sources: list[pathlib.Path]) -> Iterator[tuple[str, bytes]]:
    for source in sources:
        validate_name(source.name)
        yield source.name, read_source(source)


def saved_as(saved: bytes, source: bytes) -> bool:
    return saved in (source, mask(source, secret_values.collect()))


def _add(
    private_notes: pathlib.Path, filename: str, sources: list[pathlib.Path], *, replace: bool = False
) -> list[pathlib.Path]:
    saved = {path.name.casefold(): path for path in paths(private_notes, filename) if path.name.casefold() != HISTORY_NAME}
    added = [
        (name, data)
        for name, data in _read_sources(sources)
        if (existing := saved.get(name.casefold())) is None or not saved_as(existing.read_bytes(), data)
    ]
    added_names = {name.casefold() for name, _ in added}
    replaced = [path.name for key, path in saved.items() if key in added_names]
    if replaced and not replace:
        raise _rejected(
            f"中身の違う同名の添付がある: {'、'.join(replaced)}",
            next_action="新しい中身に差し替える時は`--replace`を付けて再実行する。両方を残す時は別の名前にして添付し直す",
        )
    changes = Changes(added=added, removed=dict.fromkeys(replaced))
    with changes.applied(private_notes, filename):
        pass
    return changes.paths


def cmd_attachments(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    names = entries.validate_named_filenames(private_notes, [args.filename])
    reading = args.wi_subcommand == "attachments"
    with sync.repo_lock(private_notes):
        with git_sync.continue_undecided() if reading else contextlib.nullcontext():
            sync.push_pending_commits(private_notes)
            sync.pull(private_notes)
        selected, _ = entries.read_named_entries(private_notes, names, target_repo=None)
        if not selected:
            raise ValueError(Check.MISTAKE.explain(f"WIが見つからない: {args.filename}"))
        filename = selected[0][0].name
        if reading:
            for path in paths(private_notes, filename):
                print(path.relative_to(private_notes).as_posix())
            return
        if args.wi_subcommand == "attach":
            changed = _add(private_notes, filename, args.paths, replace=args.replace)
        else:
            changes = Changes(removed=dict.fromkeys(args.names))
            with changes.applied(private_notes, filename):
                changed = changes.paths
        sync.commit_and_push(
            private_notes,
            f"chore: {args.wi_subcommand} WI files",
            [path.relative_to(private_notes).as_posix() for path in changed],
        )
        if changed:
            outcome.report_success(f"{filename}の添付を更新した")
        else:
            outcome.report_success(f"{filename}に同じ中身で添付済みのため、変更はない")


def write_histories(
    private_notes: pathlib.Path,
    bodies: dict[pathlib.Path, bytes],
    records: dict[str, list[str]],
    now: datetime.datetime,
    *,
    dry_run: bool = False,
) -> list[str]:
    pending: dict[pathlib.Path, bytes] = {}
    masked: list[str] = []
    catalog: secret_values.Catalog | None = None
    growth = 0
    stamp = now.astimezone(datetime.UTC).isoformat(timespec="seconds")
    for filename, sections in records.items():
        folder = _directory(private_notes, filename)
        path = folder / HISTORY_NAME
        existing = paths(private_notes, filename)
        if any(item.name.casefold() == path.name and item.name != path.name for item in existing):
            raise ValueError(Check.DATA.explain("経緯と同名の添付があるため既存の添付を確認する"))
        previous = _read(path, _limit("file")) if path in existing else b""
        if path in existing and not HISTORY_MARKER.match(previous.decode("utf-8")):
            raise ValueError(Check.DATA.explain("既存のhistory.mdは経緯の形式でないため添付を確認する"))
        added = "".join(f"<!-- atk:history:{stamp} -->\n{section}\n" for section in sections).encode()
        if any(HISTORY_MARKER.search(section) for section in sections):
            raise ValueError(Check.MISTAKE.explain("経緯の区切り行が本文にあるため、行頭に空白を入れて再実行する"))
        catalog = catalog or secret_values.collect()
        if (hidden := mask(added, catalog)) != added:
            added = hidden
            masked.append(f"{filename}の経緯")
        growth += len(added)
        pending[path] = previous + added
        for kind, size in (("file", len(pending[path])), ("item", sum(p.stat().st_size for p in existing) + len(added))):
            if size > _limit(kind):
                raise _limit_error(kind, size, _limit(kind))
    if records:
        total = _stored(private_notes / "attachments") + growth
        if total > _limit("total"):
            raise _limit_error("total", total, _limit("total"))
    pending.update(bodies)
    if dry_run:
        return []
    originals: dict[pathlib.Path, bytes | None] = {}
    try:
        for path, data in pending.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            previous_bytes = path.read_bytes() if path.exists() else None
            wi_save.write(path, data)
            originals[path] = previous_bytes
    except OSError:
        for path, saved in reversed(originals.items()):
            if saved is None:
                wi_save.remove(path, missing_ok=True)
            else:
                wi_save.write(path, saved)
        raise
    _report_masked(masked)
    return [path.relative_to(private_notes).as_posix() for path in pending]
