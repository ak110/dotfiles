import codecs
import contextlib
import contextvars
import dataclasses
import json
import logging
import ntpath
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import typing
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import cast

lazy import psutil
lazy import pytilpack.jsonc

from pytools._internal import log_format

logger = logging.getLogger(__name__)


COMMAND_TIMEOUT = 30

# agent-toolkitの`process_tree.RECLAIM_TIMEOUT_SECONDS`と同じ値にそろえる。 pyfltr: allow-comment(連動先)
_REAP_TIMEOUT_SECONDS = 5

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


class ProcessReclaimError(RuntimeError):
    """`run_subprocess`などが任意機能の失敗として吸収する`OSError`・`SubprocessError`に含めず、呼出元が後続の工程を始め
    ないよう`RuntimeError`の派生にする。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self, residual: list[str], processes: list[typing.Any], *, child: subprocess.Popen[typing.Any] | None = None
    ) -> None:
        super().__init__(
            f"子プロセスを回収できない: {residual}。表示されたPIDと起動コマンドを確認し、"
            "この実行が起動したプロセスなら終了してから呼出元を再実行する。"
            "終了できない場合は、この診断をdotfilesの管理者へ報告する"
        )
        self.residual = residual
        self.processes = processes
        self.child = child

    def retry(self) -> list[str]:
        alive = _reclaim_targets(self.processes)
        remaining = {item.pid for item in alive}
        if self.child is not None:
            if _reap_owned_child(self.child):
                self.child = None
            else:
                remaining.add(self.child.pid)
        self.residual = [entry for entry in self.residual if int(entry.split(":", 1)[0]) in remaining]
        self.processes = alive
        return self.residual


def _reclaim_targets(targets: list[typing.Any]) -> list[typing.Any]:
    for target in targets:
        with contextlib.suppress(psutil.Error, OSError):
            target.terminate()
    alive = _wait_process_resources(targets)
    for target in alive:
        with contextlib.suppress(psutil.Error, OSError):
            target.kill()
    return _wait_process_resources(alive)


def stop_owned_process(
    process: subprocess.Popen[typing.Any], *, stdin_grace_seconds: float = 0
) -> tuple[list[str], list[typing.Any]]:
    try:
        parent = psutil.Process(process.pid)
        targets = [*parent.children(recursive=True), parent]
    except psutil.NoSuchProcess:
        targets = []
    descriptions: dict[int, str] = {}
    for target in targets:
        with contextlib.suppress(psutil.Error, OSError):
            descriptions[target.pid] = f"{target.pid}: {target.name()}"
    if stdin_grace_seconds:
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=stdin_grace_seconds)
    alive = _reclaim_targets(targets)
    _reap_owned_child(process)
    owned = [target for target in alive if target.pid != process.pid]
    residual = [descriptions.get(target.pid, str(target.pid)) for target in owned]
    if process.poll() is None:
        residual.append(descriptions.get(process.pid, f"{process.pid}: 実行ファイル名を取得できない"))
        owned.extend(target for target in alive if target.pid == process.pid)
    return residual, owned


def _reap_owned_child(process: subprocess.Popen[typing.Any]) -> bool:
    try:
        process.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired, OSError:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=_REAP_TIMEOUT_SECONDS)
    return process.poll() is not None


def _wait_process_resources(targets: list[psutil.Process]) -> list[psutil.Process]:
    deadline = time.monotonic() + _REAP_TIMEOUT_SECONDS
    while targets:
        alive = []
        for target in targets:
            with contextlib.suppress(psutil.Error, OSError):
                if target.is_running() and target.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    alive.append(target)
        targets = alive
        if not targets or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return targets


def safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


@contextlib.contextmanager
def process_scope(
    *popenargs: typing.Any, close_streams: bool = True, **kwargs: typing.Any
) -> Generator[subprocess.Popen[typing.Any]]:
    process = subprocess.Popen(*popenargs, **kwargs)
    try:
        yield process
    finally:
        try:
            if process.poll() is None:
                residual, owned = stop_owned_process(process)
                if residual:
                    raise ProcessReclaimError(residual, owned, child=process)
        finally:
            if close_streams:
                with contextlib.ExitStack() as cleanup:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None:
                            cleanup.callback(stream.close)


def mise_shim_directories() -> set[Path]:
    data_dir = os.environ.get("MISE_DATA_DIR")
    candidates = [Path(data_dir) / "shims" if data_dir else Path.home() / ".local" / "share" / "mise" / "shims"]
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "mise" / "shims")
    return {safe_resolve(candidate) for candidate in candidates if candidate.is_dir()}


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
    """Claude Code CLI は本質的なエラーメッセージを stdout に書き込むことがあり、stderr のみでは原因特定が難しい。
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
        with process_scope(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding=encoding,
            errors="replace",
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            env=child_env,
        ) as process:
            stdout, stderr = process.communicate(timeout=timeout)
            return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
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


def write_settings_text(path: Path, content: str, *, mode: int | None = None, tag: str | None = None) -> bool:
    destination, current = _settings_destination(path)
    return atomic_write_text(destination, content, mode=current if mode is None else mode, tag=tag)


def read_settings(path: Path) -> tuple[str | None, dict]:
    source = read_settings_text(path, newline="")
    if source is None:
        return None, {}
    text = source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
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
    writer: Callable[[typing.IO[typing.Any]], object],
    *,
    binary: bool,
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
    # atomic_writeへ寄せない。権限・置換直前の処理・tag付きの案内・成否の戻り値を持たないため。
    # pyfltr: allow-comment(判断の理由)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb" if binary else "w",
            encoding=None if binary else "utf-8",
            dir=path.parent,
            delete=False,
            prefix=f"{path.name}.",
            suffix=".tmp",
        ) as tmp:
            tmp_path = Path(tmp.name)
            writer(tmp)
        if mode is not None and sys.platform != "win32":
            tmp_path.chmod(mode)
        if before_replace is not None:
            before_replace()
        tmp_path.replace(path)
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
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        return False


def atomic_write_text(path: Path, content: str, *, mode: int | None = None, tag: str | None = None) -> bool:
    return _atomic_write(path, lambda tmp: tmp.write(content), binary=False, mode=mode, tag=tag)


def atomic_write_bytes(path: Path, content: bytes, *, mode: int | None = None, tag: str | None = None) -> bool:
    return _atomic_write(path, lambda tmp: tmp.write(content), binary=True, mode=mode, tag=tag)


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
    line_endings = iter(re.findall(r"\r\n?|\n", text))
    edited = pytilpack.jsonc.edit(re.sub(r"\r\n?", "\n", text), updates)
    edited = re.sub("\n", lambda _: next(line_endings), edited)
    for name, value in appended.items():
        elements = [json.dumps(element, ensure_ascii=False) for element in (value.last, *value.values)]
        edited = re.sub(
            rf'(\s*)"{name}"',
            lambda matched, elements=elements: matched[1] + f",{matched[1]}".join(elements),
            edited,
        )
    return prefix + edited


def _insert_root_settings(source: str, additions: dict, *, has_members: bool) -> str:

    tokens = re.finditer(r"//[^\r\n]*|/\*.*?\*/|\{", source, re.DOTALL)
    start = next(token.end() for token in tokens if token[0] == "{")
    rest = source[start:]
    indent = rest[: len(rest) - len(rest.lstrip())]
    entries = [f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}" for key, value in additions.items()]
    return source[:start] + indent + ("," + indent).join(entries) + ("," if has_members else "") + rest


def write_settings_hybrid(
    path: Path,
    original: object,
    data: object,
    *,
    tag: str | None = None,
    source: str | None = None,
    preserve_bom: bool = False,
    check_source: bool = False,
    owned: tuple[str, ...] | None = None,
) -> bool:
    path, mode = _settings_destination(path)
    expected = source.encode("utf-8") if source is not None else None

    def verify_source() -> None:
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if current != expected:
            raise OSError("設定を読み取った後に別の処理が編集したため保存を中止しました")

    def save(content: str) -> bool:
        if not check_source:
            return atomic_write_bytes(path, content.encode("utf-8"), mode=mode, tag=tag)
        return _atomic_write(
            path,
            lambda tmp: tmp.write(content.encode("utf-8")),
            binary=True,
            mode=mode,
            tag=tag,
            before_replace=verify_source,
        )

    if source is not None and not source.removeprefix("\ufeff").strip():
        source = None
    unedited = source
    if source is not None and isinstance(original, dict) and isinstance(data, dict):
        additions = {key: value for key, value in data.items() if key not in original}
        if additions:
            source = _insert_root_settings(source, additions, has_members=bool(original))
            original = original | additions
    if source is not None or (not check_source and path.exists()):
        updates = _collect_value_only_updates(original, data, owned=owned)
        if updates is not None:
            with contextlib.suppress(KeyError, IndexError, TypeError, ValueError):
                if source is None:
                    source = unedited = path.read_text(encoding="utf-8", newline="")
                if updates:
                    source = _edit_jsonc_values(source, updates)
                return source == unedited or save(source)
    bom = "\ufeff" if preserve_bom and expected is not None and expected.startswith(codecs.BOM_UTF8) else ""
    return save(bom + json.dumps(data, ensure_ascii=False, indent=2) + "\n")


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


def windows_comparison_path(path: Path) -> PureWindowsPath:
    value = str(path)
    if value[:8].lower() == "\\\\?\\unc\\":
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return PureWindowsPath(ntpath.normpath(value))
