from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import time
from typing import NamedTuple

from agent_toolkit._common import file_times
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.inherited_venv import strip_inherited_venv
from agent_toolkit._git import command as _git_command

VERSION = 5

_SCAN_SECONDS = 10
_SCAN_ENTRIES = 250_000
_CACHE_NAMES = frozenset(
    {"__pycache__", ".ruff_cache", ".hypothesis", ".pytest_cache", ".mypy_cache", ".textlintcache", ".launch-uv-cache"}
)
_RECORD_PATTERNS = ("lib/python*/site-packages/*.dist-info/RECORD", "Lib/site-packages/*.dist-info/RECORD")
_LEGACY_CACHE_ROOTS = frozenset({".venv", "node_modules", "agent-toolkit-agy", "agent-toolkit-codex", "agent-basics-agy"})

_CACHE_TAG_NAME = "CACHEDIR.TAG"
_CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
_SETTLE_ATTEMPTS = 3
_SETTLE_SECONDS = 1.1
_CONTENT_FILE_BYTES = 1024 * 1024
_CONTENT_TOTAL_BYTES = 64 * 1024 * 1024
_HISTORY_NAME = "agent-toolkit-verification-outputs.json"
_HISTORY_COMMANDS = 8
_HISTORY_PLACES = 20_000

type _Attributes = tuple[int, int, int, int, int, int]


class _ScanBudget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + _SCAN_SECONDS
        self.remaining = _SCAN_ENTRIES

    def take_entry(self) -> None:
        self.remaining -= 1
        self.check()

    def check(self) -> None:
        if self.remaining < 0 or time.monotonic() >= self.deadline:
            raise OSError("検証入力の走査上限を超えた")


def _attributes(value: os.stat_result) -> _Attributes:
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns, value.st_ctime_ns


class _Unsettled(OSError):
    def __init__(self, stamp_ns: int) -> None:
        super().__init__("検証入力の時刻を同定できない")
        self.settles_ns = file_times.settles_at(stamp_ns)


# pnpmは依存のファイルを保管先やほかの作業ツリーとハードリンクで共有し、よそでの導入や削除でもctimeが変わる。
# pyfltr: allow-comment(外部制約)
def _stable_attributes(value: os.stat_result, read_ns: int, *, dependency: bool = False) -> tuple[int, ...]:
    shared = dependency and value.st_nlink > 1
    for stamp in (value.st_mtime_ns,) if shared else (value.st_mtime_ns, value.st_ctime_ns):
        if not file_times.settled(stamp, read_started_ns=read_ns):
            raise _Unsettled(stamp)
    return _attributes(value)[:-1] if shared else _attributes(value)


def _is_reference(value: os.stat_result) -> bool:
    return stat.S_ISLNK(value.st_mode) or bool(getattr(value, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _in_node_modules(path: str | pathlib.Path) -> bool:
    return f"{os.sep}node_modules{os.sep}" in str(path)


@dataclasses.dataclass
class Snapshot:
    attributes: Attributes = dataclasses.field(default_factory=dict)
    executable: object = None
    paths: dict[str, object] = dataclasses.field(default_factory=dict)
    listed_directories: set[str] = dataclasses.field(default_factory=set)
    environments: set[str] = dataclasses.field(default_factory=set)
    tagged_caches: set[str] = dataclasses.field(default_factory=set)
    linked_roots: set[str] = dataclasses.field(default_factory=set)
    contents: dict[str, bytes] = dataclasses.field(default_factory=dict)

    def read_contents(self) -> None:
        """同じ内容を書き直すだけの出力を変化とみなさないために、変更前の内容を控える。
        pyfltr: allow-comment(判断の理由)
        """
        remaining = _CONTENT_TOTAL_BYTES
        for path in self.paths:
            if _in_node_modules(path) or path in self.environments or any(_under(path, root) for root in self.linked_roots):
                continue
            if any(_under(path, cache) for cache in self.tagged_caches):
                continue
            if (digest := _content(path)) is not None:
                self.contents[path], size = digest
                remaining -= size
                if remaining < 0:
                    return

    def rewrote_same_content(self, path: str) -> bool:
        before = self.contents.get(path)
        return before is not None and (after := _content(path)) is not None and after[0] == before


def _content(path: str) -> tuple[bytes, int] | None:
    try:
        value = os.lstat(path)
        if not stat.S_ISREG(value.st_mode) or value.st_size > _CONTENT_FILE_BYTES:
            return None
        with open(path, "rb") as stream:
            content = stream.read(_CONTENT_FILE_BYTES + 1)
    except OSError:
        return None
    return hashlib.blake2b(content, digest_size=16, salt=(value.st_mode & 0o7777).to_bytes(2)).digest(), len(content)


class _Scan:
    def __init__(self, cwd: pathlib.Path, read_ns: int, budget: _ScanBudget) -> None:
        self.snapshot = Snapshot()
        self.read_ns = read_ns
        self.budget = budget
        self._cwd = str(cwd.resolve(strict=True))

    def file(self, path: str | pathlib.Path, entry: os.stat_result) -> object:
        if not _is_reference(entry):
            if not stat.S_ISREG(entry.st_mode):
                raise OSError("通常のファイルでない入力を同定できない")
            return (_stable_attributes(entry, self.read_ns, dependency=_in_node_modules(path)),)
        link = _stable_attributes(entry, self.read_ns)
        try:
            target = os.stat(path)
        except OSError as error:
            if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                raise
            return ("missing", link, os.readlink(path))
        if stat.S_ISDIR(target.st_mode):
            resolved = os.path.realpath(path, strict=True)
            self._add_linked_root(resolved)
            return ("link", link, resolved)
        if not stat.S_ISREG(target.st_mode):
            raise OSError("参照先の検証入力を同定できない")
        return (link, _stable_attributes(target, self.read_ns, dependency=_in_node_modules(os.path.realpath(path))))

    def _add_linked_root(self, resolved: str) -> None:
        """`cwd`の下は、追跡対象かGitの無視対象の一覧で同定する。
        pyfltr: allow-comment(判断の理由)
        """
        parts = pathlib.Path(resolved).parts
        if _under(resolved, self._cwd):
            skipped = _CACHE_NAMES | {".git"}
            if skipped.isdisjoint(parts[len(pathlib.Path(self._cwd).parts) :]):
                return
        # pnpmのパッケージは、自身の外にある隣のリンクから依存を読む。 pyfltr: allow-comment(外部制約)
        if "node_modules" in parts:
            resolved = str(pathlib.Path(*parts[: parts.index("node_modules") + 1]))
        self.snapshot.linked_roots.add(resolved)

    def tree(self, root: pathlib.Path) -> str:
        fingerprint = hashlib.blake2b(digest_size=16)

        base = str(root)

        def record(path: str, identity: object) -> None:
            self.snapshot.paths[path] = identity
            fingerprint.update(os.fsencode(path[len(base) :]) + b"\0")
            fingerprint.update(repr(identity).encode("utf-8", "surrogatepass") + b"\0")

        pending = [root]
        while pending:
            self.budget.check()
            directory = pending.pop()
            before = directory.lstat()
            if not stat.S_ISDIR(before.st_mode) or _is_reference(before):
                raise OSError("検証入力のディレクトリが変わった")
            if directory == root:
                record(base, ("dir", before.st_dev, before.st_ino, before.st_mode))
            with os.scandir(directory) as entries:
                children = []
                for entry in entries:
                    self.budget.take_entry()
                    children.append(entry)
            for entry in sorted(children, key=lambda child: child.name):
                self.budget.check()
                entry_stat = os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(entry_stat.st_mode) and not _is_reference(entry_stat):
                    if root.name in _LEGACY_CACHE_ROOTS and entry.name in _CACHE_NAMES:
                        continue
                    pending.append(pathlib.Path(entry.path))
                    record(entry.path, ("dir", entry_stat.st_dev, entry_stat.st_ino, entry_stat.st_mode))
                    continue
                record(entry.path, self.file(entry.path, entry_stat))
                if entry.name == _CACHE_TAG_NAME and stat.S_ISREG(entry_stat.st_mode):
                    with open(entry.path, "rb") as stream:
                        if stream.read(len(_CACHE_TAG)) == _CACHE_TAG:
                            self.snapshot.tagged_caches.add(str(directory))
            if _attributes(directory.lstat()) != _attributes(before):
                raise OSError("走査中に検証入力のディレクトリが変わった")
        return fingerprint.hexdigest()


# `uv run`は`pyproject.toml`の時刻が変わるとeditableの配布物を導入し直し、起動スクリプトを書き換える。
# ファイルの属性で同定すると検証の途中の再導入で前後の同定値がずれ、成功を再利用できない。
# pyfltr: allow-comment(判断の理由)
# 作業ツリー自身を編集可能な形で導入した配布物は、バージョンをGitから決めるとコミットのたびに名前とMETADATAが変わる。
# どちらも照合済みのHEADと追跡ファイルから決まるため、同定に含めない。 pyfltr: allow-comment(判断の理由)
def _virtual_environment(root: pathlib.Path, cwd: pathlib.Path, budget: _ScanBudget) -> str:
    fingerprint = hashlib.blake2b(digest_size=16)
    fingerprint.update((root / "pyvenv.cfg").read_bytes() + b"\0")
    records = sorted({path.resolve(strict=True) for pattern in _RECORD_PATTERNS for path in root.glob(pattern)})
    for record in records:
        budget.take_entry()
        distribution = record.parent.name
        ignored = [f"{distribution}/uv_cache.json,"]
        name = distribution
        if _installed_from(record.parent, cwd):
            ignored.append(f"{distribution}/METADATA,")
            name = distribution.removesuffix(".dist-info").rpartition("-")[0] + ".dist-info"
        prefixes = tuple(os.fsencode(value) for value in ignored)
        lines = [
            line.replace(os.fsencode(distribution + "/"), os.fsencode(name + "/"), 1)
            for line in record.read_bytes().splitlines()
            if not line.startswith(prefixes)
        ]
        relative = record.parent.parent.relative_to(root.resolve(strict=True)) / name
        fingerprint.update(os.fsencode(relative) + b"\0")
        fingerprint.update(b"\n".join(lines) + b"\0")
    return "venv:" + fingerprint.hexdigest()


def _installed_from(distribution: pathlib.Path, source: pathlib.Path) -> bool:
    try:
        origin = json.loads((distribution / "direct_url.json").read_text(encoding="utf-8"))
        return origin["dir_info"]["editable"] is True and pathlib.Path.from_uri(origin["url"]).resolve() == source.resolve()
    except OSError, ValueError, KeyError, TypeError:
        return False


type Attributes = dict[str, object]


def verification_input_attributes(argv: list[str], cwd: pathlib.Path) -> Attributes | None:
    snapshot, _ = identify(argv, cwd)
    return None if snapshot is None else snapshot.attributes


def identify(argv: list[str], cwd: pathlib.Path) -> tuple[Snapshot | None, str | None]:
    env = dict(os.environ)
    strip_inherited_venv(env)
    search = os.pathsep.join(str(cwd / part) for part in env.get("PATH", os.defpath).split(os.pathsep))
    command = str(cwd / argv[0]) if os.path.dirname(argv[0]) else argv[0]
    executable = shutil.which(command, path=search)
    if executable is None:
        return None, f"実行ファイルを解決できない: {argv[0]}"
    try:
        for _attempt in range(_SETTLE_ATTEMPTS - 1):
            try:
                return _scan(cwd / executable, cwd), None
            except _Unsettled as error:
                wait = (error.settles_ns - time.time_ns()) / 1_000_000_000
                if wait > _SETTLE_SECONDS:
                    raise
                time.sleep(max(wait, 0) + 0.001)
        return _scan(cwd / executable, cwd), None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return None, f"{type(error).__name__}: {error}"


def _scan(executable: pathlib.Path, cwd: pathlib.Path) -> Snapshot:
    budget = _ScanBudget()
    ignored = _git_command.run(
        ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
        cwd,
        capture_output=True,
        timeout=_SCAN_SECONDS,
    )
    if ignored.returncode:
        raise OSError(f"Gitの無視対象の一覧を取得できない（終了{ignored.returncode}）")
    scan = _Scan(cwd, time.time_ns(), budget)
    snapshot = scan.snapshot
    for name in ignored.stdout.split(b"\0"):
        if not name:
            continue
        budget.take_entry()
        relative = pathlib.Path(os.fsdecode(name))
        if not _CACHE_NAMES.isdisjoint(relative.parts):
            continue
        path = cwd / relative
        key = str(path)
        entry = path.lstat()
        if stat.S_ISDIR(entry.st_mode) and not _is_reference(entry):
            snapshot.listed_directories.add(key)
            if (path / "pyvenv.cfg").is_file():
                snapshot.environments.add(key)
                snapshot.paths[key] = snapshot.attributes[key] = _virtual_environment(path, cwd, budget)
            else:
                snapshot.attributes[key] = scan.tree(path)
        else:
            snapshot.paths[key] = identity = scan.file(path, entry)
            snapshot.attributes[key] = repr(identity)
    scanned: set[str] = set()
    while remaining := snapshot.linked_roots - scanned:
        root = min(remaining)
        scanned.add(root)
        if not any(_under(root, other) for other in scanned - {root}):
            snapshot.attributes[root] = scan.tree(pathlib.Path(root))
    snapshot.executable = scan.file(executable, executable.lstat())
    snapshot.attributes[f"executable:{executable}"] = repr(snapshot.executable)
    budget.check()
    return snapshot


def after_run(before: Snapshot, argv: list[str], cwd: pathlib.Path) -> tuple[Attributes | None, str | None]:
    """書いたプロセスはOSの権限なしに特定できないため、検査の出力とみなすのは、同じ検査の実行中に新しくできた
    無視対象のディレクトリ、CACHEDIR.TAGを持つキャッシュ、`node_modules`のツール用の隠しディレクトリ、
    同じ検査の前の実行でも変わった場所に限り、依存とリンク先は含めない。
    `dist`などの名前だけで出力とみなす案は、入力の変更を見逃すため採らない。
    pyfltr: allow-comment(判断の理由)
    """
    after, failure = identify(argv, cwd)
    if after is None:
        return None, f"実行後に{failure}"
    history = _History.load(cwd)
    changed = _changed_places(before.paths, after.paths)
    created = {
        path
        for path in after.listed_directories - before.paths.keys()
        if not _dependency(path, cwd, before, after) and not any(_under(known, path) for known in before.paths)
    }
    earlier = history.commands.get(digest := _argv_digest(argv), _Outputs())
    outputs = created | before.tagged_caches | after.tagged_caches | (earlier.directories & before.paths.keys())
    unexplained: list[str] = []
    places: set[str] = set()
    for path, place in changed.items():
        if _dependency(path, cwd, before, after):
            unexplained.append(path)
            continue
        if path in outputs or any(str(parent) in outputs for parent in pathlib.Path(path).parents):
            continue
        if _tool_directory(path, cwd, before, after) or before.rewrote_same_content(path):
            continue
        places.add(place)
        if place not in earlier.places:
            unexplained.append(path)
    if before.executable != after.executable:
        unexplained.append(argv[0])
    history.save(
        cwd,
        digest,
        _Outputs(
            frozenset(created | (earlier.directories & after.paths.keys())),
            frozenset(places if len(places) <= _HISTORY_PLACES else ()),
        ),
    )
    if unexplained:
        return None, "実行の前後で検証入力が変わった: " + ", ".join(sorted(unexplained)[:5])
    return after.attributes, None


def _changed_places(before: dict[str, object], after: dict[str, object]) -> dict[str, str]:
    """追加と削除は、名前が毎回変わる出力を前の実行と照合できるよう、置き場所で表す。
    pyfltr: allow-comment(判断の理由)
    """
    changed: dict[str, str] = {}
    for path in before.keys() | after.keys():
        if path in before and path in after:
            if before[path] != after[path]:
                changed[path] = path
            continue
        present, absent = (after, before) if path in after else (before, after)
        parent = str(pathlib.Path(path).parent)
        if parent in present and parent not in absent:
            continue
        changed[path] = os.path.join(parent, "*") if parent in present else path
    return changed


def _dependency(path: str, cwd: pathlib.Path, *snapshots: Snapshot) -> bool:
    for snapshot in snapshots:
        if path in snapshot.environments or any(_under(path, root) for root in snapshot.linked_roots):
            return True
    parts = pathlib.Path(path).relative_to(cwd).parts
    if "node_modules" not in parts:
        return False
    inside = parts[parts.index("node_modules") + 1 :]
    # npmのパッケージ名は`.`で始められず、ツールのキャッシュ（`.vite`など）は`.`で始まる。 pyfltr: allow-comment(外部制約)
    return not inside or not inside[0].startswith(".") or inside[0] in {".pnpm", ".bin"}


def _tool_directory(path: str, cwd: pathlib.Path, *snapshots: Snapshot) -> bool:
    parts = pathlib.Path(path).relative_to(cwd).parts
    if "node_modules" not in parts:
        return False
    directory = str(cwd.joinpath(*parts[: parts.index("node_modules") + 2]))
    identities = [snapshot.paths[directory] for snapshot in snapshots if directory in snapshot.paths]
    return bool(identities) and all(isinstance(identity, tuple) and identity[0] == "dir" for identity in identities)


def _argv_digest(argv: list[str]) -> str:
    return hashlib.sha256(json.dumps(argv).encode("utf-8")).hexdigest()


class _Outputs(NamedTuple):
    directories: frozenset[str] = frozenset()
    places: frozenset[str] = frozenset()


@dataclasses.dataclass
class _History:
    """Gitの管理領域に置き、作業ツリーの削除と一緒に消す。
    pyfltr: allow-comment(判断の理由)
    """

    commands: dict[str, _Outputs] = dataclasses.field(default_factory=dict)

    @staticmethod
    def _path(cwd: pathlib.Path) -> pathlib.Path:
        output = _git_command.query(
            ["rev-parse", "--path-format=absolute", "--git-path", _HISTORY_NAME], cwd, timeout=_SCAN_SECONDS
        )
        assert output is not None
        return pathlib.Path(output.rstrip("\r\n"))

    @classmethod
    def load(cls, cwd: pathlib.Path) -> _History:
        try:
            saved = json.loads(cls._path(cwd).read_text(encoding="utf-8"))
            return cls(
                {
                    digest: _Outputs(frozenset(outputs["directories"]), frozenset(outputs["places"]))
                    for digest, outputs in saved.items()
                }
            )
        except OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError:
            return cls()

    def save(self, cwd: pathlib.Path, digest: str, outputs: _Outputs) -> None:
        if outputs == self.commands.get(digest, _Outputs()):
            return
        recorded = {key: value for key, value in self.commands.items() if key != digest}
        recorded[digest] = outputs
        content = {
            key: {"directories": sorted(recorded[key].directories), "places": sorted(recorded[key].places)}
            for key in list(recorded)[-_HISTORY_COMMANDS:]
        }
        # 履歴を残せない環境では、次の実行でも出力と区別できず再利用しないだけになる。 pyfltr: allow-comment(判断の理由)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            atomic_write(self._path(cwd), json.dumps(content, ensure_ascii=True) + "\n")
