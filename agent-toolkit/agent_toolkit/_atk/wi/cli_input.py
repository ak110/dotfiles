import argparse
import contextlib
import contextvars
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Generator

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check

_DRAFTS: contextvars.ContextVar[dict[pathlib.Path, bytes]] = contextvars.ContextVar("wi-editor-drafts")


@contextlib.contextmanager
def editor_drafts() -> Generator[None]:
    drafts: dict[pathlib.Path, bytes] = {}
    token = _DRAFTS.set(drafts)
    try:
        yield
    finally:
        _DRAFTS.reset(token)
        for path, original in drafts.items():
            content = path.read_bytes() if path.exists() else b""
            if not content.strip() or content == original:
                path.unlink(missing_ok=True)
                continue
            _outcome.report_warning(
                f"編集内容の控えを{path}に残した",
                next_action="失敗の案内に従う。書き直しが要る時はこの控えを使い、要らなくなったら消す",
            )


def unsynced_next_action(private_notes: pathlib.Path) -> str:
    return (
        f"`git -C {private_notes} status`と既存の項目を確認する。"
        "重複登録を防ぐため保存先に項目が残っていれば再投入せず`atk wi commit`等で同期する"
    )


def discard_draft(path: pathlib.Path | None = None) -> None:
    drafts = _DRAFTS.get({})
    for target in [path] if path is not None else list(drafts):
        drafts.pop(target, None)
        target.unlink(missing_ok=True)


def is_existing_dir(path: pathlib.Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def legacy_repo_path(value: str) -> str | None:
    """旧形式の`atk wi add <対象の作業ツリー>`の値なら、そのパスを返す。
    空文字列はカレントディレクトリへ解決されるため、対象の指定とみなさない。 pyfltr: allow-comment(判断の理由)
    """
    path = pathlib.Path(value).expanduser()
    return str(path) if value and is_existing_dir(path) else None


def copy_to_tempfile(content: bytes) -> pathlib.Path:
    path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".md", delete=False) as f:
            path = pathlib.Path(f.name)
            f.write(content)
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise
    _DRAFTS.get({})[path] = content
    return path


def reject_bare_repo_path_override(
    repo_path_override: str | None,
    messages: list[str],
    subparser: argparse.ArgumentParser,
) -> None:
    if repo_path_override is None or messages:
        return
    subparser.error(
        f"投入する本文の代わりにディレクトリパス（{repo_path_override}）が渡されました。"
        "対象リポジトリはカレントディレクトリから自動判定されるため、パスの指定は不要です。"
    )


def run_editor(editor: str, path: pathlib.Path, *, next_action: str) -> bool:
    try:
        if executable := shutil.which(editor):
            command = [executable]
        elif pathlib.Path(editor).is_file():
            command = [editor]
        else:
            lexer = shlex.shlex(editor, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            if os.name == "nt":
                lexer.escape = ""
            command = list(lexer)
            if not command or not command[0]:
                raise ValueError("コマンド名が空です")
            command[0] = shutil.which(command[0]) or command[0]
        result = subprocess.run([*command, str(path)], check=False)
    except (OSError, ValueError) as error:
        _outcome.report_failure(
            f"$EDITORのエディターを起動できない: {error}",
            next_action=for_error(error, known="$EDITORのコマンド名・パスと引数の引用符を確認して再実行する"),
        )
        return False
    if result.returncode:
        _outcome.report_failure(f"エディターが終了コード{result.returncode}で終了した", next_action=next_action)
        return False
    return True


def collect_message_via_editor(*, strip: bool = True) -> str | None:
    editor = os.environ.get("EDITOR")
    if not editor:
        _outcome.report_failure(
            "$EDITORが未設定のためエディターで本文を入力できない",
            next_action="$EDITORを設定するか--body-fileを指定して再実行する",
        )
        return None
    tmp_path = copy_to_tempfile(b"")
    if not run_editor(
        editor, tmp_path, next_action="本文は保存していない。本文をファイルへ書き、--body-fileで指定して再実行する"
    ):
        return None
    saved = tmp_path.read_text(encoding="utf-8-sig")
    if not saved.strip():
        _outcome.report_failure("本文が空のため投入を中止した", next_action="本文を書いてから再実行する", check=Check.MISTAKE)
        return None
    return saved.strip() if strip else saved
