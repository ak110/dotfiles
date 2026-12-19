import argparse
import os
import pathlib
import subprocess
import tempfile

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common.rejection import Check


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
    with tempfile.NamedTemporaryFile(mode="wb", suffix=".md", delete=False) as f:
        f.write(content)
        return pathlib.Path(f.name)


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
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8", delete=False) as f:
        tmp_path = pathlib.Path(f.name)
    try:
        # 時間上限なし: 対話型のエディターであり、ユーザーが終了させる。共有ロックは保持していない。
        result = subprocess.run([editor, str(tmp_path)], check=False)
        if result.returncode != 0:
            _outcome.report_failure(
                f"エディターが終了コード{result.returncode}で終了した",
                next_action="本文は保存していない。本文をファイルへ書き、--body-fileで指定して再実行する",
            )
            return None
        saved = tmp_path.read_text(encoding="utf-8")
        if not saved.strip():
            _outcome.report_failure(
                "本文が空のため投入を中止した", next_action="本文を書いてから再実行する", check=Check.MISTAKE
            )
            return None
        return saved.strip() if strip else saved
    finally:
        tmp_path.unlink(missing_ok=True)
