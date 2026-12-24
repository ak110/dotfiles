import argparse
import contextlib
import contextvars
import os
import pathlib
import subprocess
import tempfile
from collections.abc import Generator

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common.rejection import Check

_DRAFTS: contextvars.ContextVar[dict[pathlib.Path, bytes]] = contextvars.ContextVar("wi-editor-drafts")
"""エディターで開いた一時ファイルと、開く前の内容。  pyfltr: allow-comment"""


@contextlib.contextmanager
def editor_drafts() -> Generator[None]:
    """`discard_draft`で消さずに終わった編集内容を残し、その場所を知らせる。

    どの理由で保存できなくても、ユーザーが書いた文章を失わないようにする。  pyfltr: allow-comment
    """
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
    """保存先に書いた後の同期の失敗で、同じ本文を重ねて登録させない案内を返す。  pyfltr: allow-comment"""
    return (
        f"`git -C {private_notes} status`と既存の項目を確認する。"
        "重複登録を防ぐため保存先に項目が残っていれば再投入せず`atk wi commit`等で同期する"
    )


def discard_draft(path: pathlib.Path | None = None) -> None:
    """保存を終えた編集内容を消す。パスを省くと、開いた全部を消す。  pyfltr: allow-comment"""
    drafts = _DRAFTS.get({})
    for target in [path] if path is not None else list(drafts):
        drafts.pop(target, None)
        target.unlink(missing_ok=True)


def is_existing_dir(path: pathlib.Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def copy_to_tempfile(content: bytes) -> pathlib.Path:
    """バイト列を`.md`拡張子の一時ファイルへ書き込み、そのパスを返す。

    エディターをロック外で起動する処理（`cmd_edit`など）が、ロック保持下で取得した
    対象ファイルのスナップショットを一時ファイルへ複製する用途に用いる。
    """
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


def collect_message_via_editor(*, strip: bool = True) -> str | None:
    editor = os.environ.get("EDITOR")
    if not editor:
        _outcome.report_failure(
            "$EDITORが未設定のためエディターで本文を入力できない",
            next_action="$EDITORを設定するか--body-fileを指定して再実行する",
        )
        return None
    tmp_path = copy_to_tempfile(b"")
    # 時間上限なし: 対話型のエディターであり、ユーザーが終了させる。共有ロックは保持していない。
    result = subprocess.run([editor, str(tmp_path)], check=False)
    if result.returncode != 0:
        _outcome.report_failure(
            f"エディターが終了コード{result.returncode}で終了した",
            next_action="本文は保存していない。本文をファイルへ書き、--body-fileで指定して再実行する",
        )
        return None
    saved = tmp_path.read_text(encoding="utf-8-sig")
    if not saved.strip():
        _outcome.report_failure("本文が空のため投入を中止した", next_action="本文を書いてから再実行する", check=Check.MISTAKE)
        return None
    return saved.strip() if strip else saved
