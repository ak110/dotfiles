import codecs
import contextlib
import contextvars
import dataclasses
import json
import logging
import math
import ntpath
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent import futures
from pathlib import Path, PureWindowsPath
from typing import cast

from agent_toolkit._common import atomic_file
lazy import pytilpack.jsonc
lazy from agent_toolkit._common import process_tree

from pytools._internal import log_format

logger = logging.getLogger(__name__)


COMMAND_TIMEOUT = 30
RUNTIME_CACHE_DIRECTORIES = frozenset({"__pycache__", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache"})

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def mise_shim_directories() -> set[Path]:
    data_dir = os.environ.get("MISE_DATA_DIR")
    candidates = [Path(data_dir) / "shims" if data_dir else Path.home() / ".local" / "share" / "mise" / "shims"]
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "mise" / "shims")
    return {safe_resolve(candidate) for candidate in candidates if candidate.is_dir()}


def executable_name(value: str) -> str:
    name = PureWindowsPath(value).name
    return name[:-4] if name.lower().endswith(".exe") else name


def resolve_executable(name: str, *, preferred_directories: Sequence[Path] = ()) -> Path | None:
    shim_directories = mise_shim_directories()
    path_directories = (Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry)
    seen: set[Path] = set()
    for directory in (*preferred_directories, *path_directories):
        resolved_directory = safe_resolve(directory)
        if resolved_directory in seen or resolved_directory in shim_directories:
            continue
        seen.add(resolved_directory)
        found = shutil.which(name, path=str(directory))
        if found is not None:
            return safe_resolve(Path(found))
    return None


def resolve_uv_path() -> Path | None:
    return resolve_executable("uv", preferred_directories=(Path.home() / ".local" / "bin",))


def find_dotfiles_root() -> Path | None:
    candidate = Path(__file__).resolve().parent.parent.parent
    if (candidate / ".claude-plugin" / "marketplace.json").is_file():
        return candidate
    return None


def strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text)


def format_cli_error(result: subprocess.CompletedProcess[str] | None) -> str:
    """Claude Code CLI は本質的なエラーメッセージを標準出力に書き込むことがあり、標準エラー出力のみでは原因特定が難しい。
    pyfltr: allow-comment(外部制約)
    """
    if result is None:
        return "(実行に失敗)"
    parts: list[str] = []
    stderr = strip_ansi(result.stderr or "").strip()
    stdout = strip_ansi(result.stdout or "").strip()
    if stderr:
        parts.append(f"stderr: {stderr}")
    if stdout:
        parts.append(f"stdout: {stdout}")
    return " / ".join(parts) if parts else f"exit {result.returncode}"


class DeadlineError(Exception):
    pass


_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("subprocess_deadline", default=None)


@contextlib.contextmanager
def deadline(at: float | None) -> Generator[None]:
    token = _deadline.set(at)
    try:
        check_deadline()
        yield
    finally:
        _deadline.reset(token)


def update_stage_deadline() -> float | None:
    try:
        value = float(os.environ.get("UPDATE_DOTFILES_STAGE_DEADLINE", ""))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def current_deadline() -> float | None:
    return _deadline.get()


def check_deadline() -> None:
    limit = _deadline.get()
    if limit is not None and time.monotonic() >= limit:
        raise DeadlineError


def run_subprocess(
    cmd: list[str],
    *,
    timeout: float | None = None,
    cwd: Path | None = None,
    tag: str | None = None,
    env_overrides: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    encoding: str = "utf-8",
) -> subprocess.CompletedProcess[str] | None:
    """Windowsでは `text=True` で `encoding` を指定しないとロケールのエンコーディング（cp932）を使い、CLIのUTF-8出力で
    UnicodeDecodeErrorが発生するため、エンコーディングをUTF-8に明示し、不正バイトが混入しても例外が発生しないよう
    `errors="replace"` を併用する。 pyfltr: allow-comment(外部制約)
    """
    if env is not None and env_overrides is not None:
        raise ValueError("envとenv_overridesは同時に指定できない")
    check_deadline()
    limit = _deadline.get()
    remaining = None if limit is None else limit - time.monotonic()
    limited = remaining is not None and (timeout is None or remaining < timeout)
    if limited:
        timeout = remaining
    child_env: dict[str, str] | None = dict(env) if env is not None else None
    if env_overrides is not None:
        child_env = os.environ.copy()
        child_env.update(env_overrides)
    try:
        # 取り消しの合図を渡すと、起点が先に終わった後の孫も、プロセスグループ（WindowsはJob）で止められる。
        # pyfltr: allow-comment(判断の理由)
        return process_tree.run_with_timeout(
            cmd,
            capture_output=True,
            timeout=timeout,
            cancelled=threading.Event(),
            text=True,
            encoding=encoding,
            errors="replace",
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            env=child_env,
        )
    except subprocess.TimeoutExpired as e:
        if limited:
            raise DeadlineError from e
        label = tag or cmd[0]
        rest = " ".join(cmd[1:])
        logger.info(
            log_format.format_status(
                label,
                f"`{rest}` が{e.timeout:g}秒以内に終わらず中断した。"
                "呼び出し元へ失敗を返して処理を継続した。"
                "外部と通信するコマンドなら接続先へのネットワーク到達（プロキシ設定を含む）を、"
                "それ以外なら同じ資源を使う他のプロセスが無いかを確かめてから`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return None
    except (OSError, subprocess.SubprocessError) as e:
        label = tag or cmd[0]
        rest = " ".join(cmd[1:])
        logger.info(
            log_format.format_status(
                label,
                f"`{rest}` 実行に失敗: {e}。"
                "呼び出し元へ失敗を返して処理を継続した。"
                "表示されたコマンドの実行ファイル・引数とアクセス権を確認して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return None


_SAVE_AS_UTF8 = "このファイルをUTF-8で保存し直して`update-dotfiles`を再実行する"


def load_json_dict(
    path: Path,
    default: dict[str, object] | None = None,
    *,
    tag: str | None = None,
) -> dict[str, object] | None:
    if default is None:
        default = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except UnicodeDecodeError as e:
        if tag is not None:
            logger.info(
                log_format.format_status(tag, f"{path} をUTF-8として読めない: {e}。{_SAVE_AS_UTF8}"), extra=log_format.SHOW
            )
        return None
    except OSError as e:
        if tag is not None:
            logger.info(
                log_format.format_status(
                    tag,
                    f"{path} の読み込みに失敗: {e}。このファイルの読み取り権限を修正して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        if tag is not None:
            logger.info(
                log_format.format_status(
                    tag,
                    f"{path} の JSON 解析に失敗: {e}。"
                    "このファイルをトップレベルがオブジェクトのJSONへ修正して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
        return None
    if not isinstance(data, dict):
        if tag is not None:
            logger.info(
                log_format.format_status(
                    tag,
                    f"{path} がトップレベル dict でないためスキップ。"
                    "このファイルをトップレベルがオブジェクトのJSONへ修正して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
        return None
    return cast("dict[str, object]", data)


def link_destination(path: Path) -> Path:
    return path.resolve() if path.is_symlink() else path


def _settings_destination(path: Path) -> tuple[Path, int | None]:
    destination = link_destination(path)
    return destination, stat.S_IMODE(destination.stat().st_mode) if destination.exists() else None


def read_settings_text(path: Path, *, newline: str | None = None) -> str | None:
    """新しい設定ファイルを扱う時は、`user_settings_files_test.py`の表へ足し、空・BOM・UTF-8以外・リンクの扱いを
    確かめる。 pyfltr: allow-comment(連動先)
    """
    try:
        return path.read_text(encoding="utf-8", newline=newline)
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise ValueError(f"{path} をUTF-8として読めません: {error}。{_SAVE_AS_UTF8}") from error


def write_settings_text(
    path: Path, content: str, *, source: str | None, mode: int | None = None, tag: str | None = None
) -> bool:
    destination, current = _settings_destination(path)
    expected = source.encode("utf-8") if source is not None else None

    def verify_source() -> None:
        try:
            actual = destination.read_bytes()
        except FileNotFoundError:
            actual = None
        if actual != expected:
            raise OSError("設定を読み取った後に別の処理が編集したため保存を中止しました")

    return _atomic_write(destination, content, mode=current if mode is None else mode, tag=tag, before_replace=verify_source)


def normalized_settings_text(source: str | None) -> str:
    return (source or "").replace("\r\n", "\n").replace("\r", "\n")


def read_settings(path: Path) -> tuple[str | None, dict]:
    source = read_settings_text(path, newline="")
    if source is None:
        return None, {}
    text = normalized_settings_text(source).removeprefix("\ufeff")
    if not text.strip():
        return source, {}
    try:
        data = pytilpack.jsonc.loads(text)
    except json.JSONDecodeError as error:
        raise json.JSONDecodeError(f"{path} をJSONとして読めません: {error.msg}", error.doc, error.pos) from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} のルートにはJSONオブジェクトが必要です")
    return source, data


def _atomic_write(
    path: Path,
    content: str | bytes,
    *,
    mode: int | None,
    tag: str | None,
    before_replace: Callable[[], None] | None = None,
) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        if tag is not None:
            logger.info(
                log_format.format_status(
                    tag,
                    f"ディレクトリ作成に失敗: {e}。{path.parent}の書き込み権限を修正して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
        return False
    try:
        atomic_file.atomic_write(path, content, mode=mode, before_replace=before_replace)
        return True
    except OSError as e:
        if tag is not None:
            logger.info(
                log_format.format_status(
                    tag,
                    f"{path} の書き込みに失敗: {e}。"
                    "このファイルと親ディレクトリの書き込み権限を修正し、"
                    "ファイルを使用中のアプリを終了して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
        return False


def atomic_write_text(path: Path, content: str, *, mode: int | None = None, tag: str | None = None) -> bool:
    return _atomic_write(path, content.replace("\n", os.linesep), mode=mode, tag=tag)


def atomic_write_bytes(path: Path, content: bytes, *, mode: int | None = None, tag: str | None = None) -> bool:
    return _atomic_write(path, content, mode=mode, tag=tag)


def json_values_equal(left: object, right: object) -> bool:
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(json_values_equal(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(json_values_equal(a, b) for a, b in zip(left, right, strict=True))
    return isinstance(left, bool) == isinstance(right, bool) and left == right


@dataclasses.dataclass(frozen=True)
class _Appended:
    last: object
    values: list[object]


def _collect_value_only_updates(
    original: object,
    updated: object,
    path: tuple[str | int, ...] = (),
    owned: tuple[str, ...] | None = None,
) -> dict[Sequence[str | int], object] | None:
    if path == owned:
        return {} if json_values_equal(original, updated) else {path: updated}
    if isinstance(original, list) and isinstance(updated, list) and len(original) == len(updated):
        original, updated = dict(enumerate(original)), dict(enumerate(updated))
    if isinstance(original, dict) and isinstance(updated, dict):
        if original.keys() != updated.keys():
            return None
        result: dict[Sequence[str | int], object] = {}
        for key, value in original.items():
            sub = _collect_value_only_updates(value, updated[key], (*path, key), owned)
            if sub is None:
                return None
            result.update(sub)
        return result
    if json_values_equal(original, updated):
        return {}
    if (
        isinstance(original, list)
        and isinstance(updated, list)
        and original
        and not isinstance(original[-1], (list, dict))
        and json_values_equal(original, updated[: len(original)])
    ):
        return {(*path, len(original) - 1): _Appended(original[-1], updated[len(original) :])}
    if isinstance(original, (list, dict)) or isinstance(updated, (list, dict)):
        return None
    return {path: updated}


def _edit_jsonc_values(source: str, updates: Mapping[Sequence[str | int], object]) -> str:
    appended = {f"appended-{uuid.uuid4()}": value for value in updates.values() if isinstance(value, _Appended)}
    placeholders = {id(value): name for name, value in appended.items()}
    updates = {path: placeholders.get(id(value), value) for path, value in updates.items()}
    prefix = "\ufeff" if source.startswith("\ufeff") else ""
    text = source.removeprefix(prefix)
    edited = pytilpack.jsonc.edit(text, updates)
    for name, value in appended.items():
        elements = [json.dumps(element, ensure_ascii=False) for element in (value.last, *value.values)]
        edited = re.sub(
            rf'(\s*)"{name}"',
            lambda matched, elements=elements: matched[1] + f",{matched[1]}".join(elements),
            edited,
        )
    return prefix + edited


def _insert_settings(source: str, additions: dict, *, has_members: bool, path: tuple[str, ...]) -> str:
    # オブジェクトをnullに置換した時、最初に違う文字が対象の開き波括弧。 pyfltr: allow-comment(判断の理由)
    text = source.removeprefix("\ufeff")
    replaced = pytilpack.jsonc.edit(text, {path: None})
    start = len(source) - len(text) + next(i for i, ch in enumerate(replaced) if text[i] != ch) + 1
    rest = source[start:]
    indent = rest[: len(rest) - len(rest.lstrip())]
    entries = [f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}" for key, value in additions.items()]
    return source[:start] + indent + ("," + indent).join(entries) + ("," if has_members else "") + rest


_JSONC_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*(?:\r\n?|\n|$)|/\*.*?\*/|[,:{}]', re.DOTALL)


def _replace_setting(source: str, path: Sequence[str | int], replacement: str | None) -> str:
    marker = str(uuid.uuid4())
    marked = _edit_jsonc_values(source, {path: marker})
    quoted = json.dumps(marker)
    before, _, after = marked.partition(quoted)
    previous = source[len(before) : len(source) - len(after)]
    comments = "".join(token[0] for token in _JSONC_TOKEN.finditer(previous) if token[0].startswith("/"))
    if replacement is not None:
        return before + comments + replacement + after
    edited = before + comments + quoted + after
    tokens = [token for token in _JSONC_TOKEN.finditer(edited) if not token[0].startswith("/")]
    index = next(i for i, token in enumerate(tokens) if token[0] == quoted)
    removed = tokens[index - 2 : index + 1]
    if tokens[index + 1][0] == ",":
        removed.append(tokens[index + 1])
    elif tokens[index - 3][0] == ",":
        removed.insert(0, tokens[index - 3])
    for token in reversed(removed):
        edited = edited[: token.start()] + edited[token.end() :]
    return edited


def _edit_settings(source: str, original: dict, data: dict, owned: tuple[str, ...] | None) -> str:
    edited = source
    for key in original.keys() - data.keys():
        edited = _replace_setting(edited, (key,), None)
    additions = {key: value for key, value in data.items() if key not in original}
    if additions:
        edited = _insert_settings(edited, additions, has_members=bool(original.keys() & data.keys()), path=())
    updates: dict[Sequence[str | int], object] = {}
    for key, value in data.items():
        if key not in original or json_values_equal(original[key], value):
            continue
        previous = original[key]
        if isinstance(previous, dict) and isinstance(value, dict) and owned != (key,):
            additions = {k: v for k, v in value.items() if k not in previous}
            if additions:
                edited = _insert_settings(edited, additions, has_members=bool(previous), path=(key,))
                previous = previous | additions
        changes = _collect_value_only_updates(previous, value, (key,), owned)
        if changes is None:
            edited = _replace_setting(edited, (key,), json.dumps(value, ensure_ascii=False))
        else:
            if owned is not None and owned in changes:
                edited = _replace_setting(edited, owned, json.dumps(changes.pop(owned), ensure_ascii=False))
            updates.update(changes)
    if updates:
        edited = _edit_jsonc_values(edited, updates)
    if not json_values_equal(pytilpack.jsonc.loads(edited.removeprefix("\ufeff")), data):
        raise ValueError("設定の編集結果が一致しません")
    return edited


def apply_managed_settings(settings_path: Path, managed: dict, *, legacy_keys: tuple[str, ...] = ()) -> bool | None:
    source, original = read_settings(settings_path)
    data = original.copy()

    for key in legacy_keys:
        data.pop(key, None)

    for key, value in managed.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = data[key] | value
        else:
            data[key] = value

    short = log_format.home_short(settings_path)
    if json_values_equal(data, original):
        logger.info(log_format.format_status(short, "変更なし"))
        return False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if not write_settings_hybrid(settings_path, original, data, source=source, preserve_bom=True, tag=short):
        return None
    logger.info(log_format.format_status(short, "更新しました"))
    return True


def write_settings_hybrid(
    path: Path,
    original: dict,
    data: dict,
    *,
    source: str | None,
    tag: str | None = None,
    preserve_bom: bool = False,
    owned: tuple[str, ...] | None = None,
) -> bool:
    if source is not None and source.removeprefix("\ufeff").strip():
        try:
            edited = _edit_settings(source, original, data, owned)
        except KeyError, IndexError, TypeError, ValueError:
            pass
        else:
            return edited == source or write_settings_text(path, edited, source=source, tag=tag)
    bom = "\ufeff" if preserve_bom and source and source.startswith("\ufeff") else ""
    return write_settings_text(path, bom + json.dumps(data, ensure_ascii=False, indent=2) + "\n", source=source, tag=tag)


def atomic_write_json(path: Path, data: object, *, tag: str | None = None, preserve_bom: bool = False) -> bool:
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if preserve_bom:
        try:
            with path.open("rb") as stream:
                if stream.read(len(codecs.BOM_UTF8)) == codecs.BOM_UTF8:
                    content = "\ufeff" + content
        except FileNotFoundError:
            pass
        except OSError as error:
            if tag is not None:
                logger.info(
                    log_format.format_status(tag, f"{path} のBOMを確認できないため書き込めません: {error}"),
                    extra=log_format.SHOW,
                )
            return False
    return atomic_write_text(path, content, tag=tag)


def is_link_like(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def remove_link_like(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    else:
        path.rmdir()


def remove_tree(path: Path) -> None:
    if is_link_like(path):
        remove_link_like(path)
    else:
        shutil.rmtree(path)


def windows_comparison_path(path: Path) -> PureWindowsPath:
    value = str(path)
    if value[:8].lower() == "\\\\?\\unc\\":
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return PureWindowsPath(ntpath.normpath(value))


FILE_WORKERS = 16
"""Windowsでは、ファイルを開くたびにウイルス検査を待つ。書いた後の初回の読み取りは1件約5ミリ秒かかり、16本の並列で約10倍、
複製は約2.5倍速い（2026年12月25日の測定）。 pyfltr: allow-comment(外部制約)
"""
_READ_AHEAD_EXCLUDED = frozenset({".venv", "node_modules", "__pycache__"})


def read_ahead(root: Path) -> None:
    """後の処理は1件ずつ読むため、Windowsの初回の読み取りを先に並列で済ませる。 pyfltr: allow-comment(外部制約)"""
    if os.name != "nt":
        return

    def read(path: Path) -> None:
        with contextlib.suppress(OSError):
            path.read_bytes()

    with futures.ThreadPoolExecutor(FILE_WORKERS) as pool:
        for directory, names, filenames in os.walk(root):
            names[:] = [name for name in names if name not in _READ_AHEAD_EXCLUDED]
            for name in filenames:
                pool.submit(read, Path(directory, name))


def copy_tree(source: Path, target: Path) -> None:
    copies: list[futures.Future[object]] = []
    with futures.ThreadPoolExecutor(FILE_WORKERS) as pool:

        def copy(src: str, dst: str) -> None:
            copies.append(pool.submit(shutil.copy2, src, dst))

        shutil.copytree(source, target, copy_function=copy)
    for copied in copies:
        copied.result()
