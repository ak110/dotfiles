"""本文が`attachment:<ファイル名>`で参照するファイルを、原稿と同じディレクトリから添付として読む。  pyfltr: allow-comment

参照だけが保存されて画像のないWIができないよう、見つからない参照があれば保存しない。
"""

import pathlib
import re
import tempfile

import markdown_it

from agent_toolkit._atk.wi import attachments, uwi_thread
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

REFERENCE = re.compile(r"(?<![A-Za-z0-9_.-])attachment:([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?)")
"""画面が添付として表示する参照の書式。`wi_attachments.js`の`REFERENCE`と同じにする。  pyfltr: allow-comment"""

_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})

_MISSING_NEXT_ACTION = (
    "添付するファイルを{directory}へ置いて再実行する。"
    "書式の説明など、添付を指さない文字列は`attachment:名前`のようにバッククォートで囲む"
)


def _names(text: str) -> dict[str, bool]:
    """参照する添付の名前を出てくる順に返す。値は、見つからなければ保存しない参照かどうかを示す。  pyfltr: allow-comment

    画面が添付に置き換える所と同じく、コードブロックとリンクの中は数えない。
    1行のコードの中は画面では置き換わるが、書式の説明でもあるため、ファイルがある時だけ添付にする。
    Markdownの画像の書き方は、画面で壊れた画像になるため拒む。
    """
    found: dict[str, bool] = {}
    images: list[str] = []
    for block in _MARKDOWN.parse(text):
        depth = 0
        for token in block.children or []:
            if token.type in ("link_open", "link_close"):
                depth += token.nesting
            if token.type == "image" and (source := str(token.attrGet("src"))).startswith("attachment:"):
                images.append(source)
            if depth or token.type not in ("text", "code_inline"):
                continue
            for name in REFERENCE.findall(token.content):
                found[name] = found.get(name, False) or token.type == "text"
    if images:
        raise WebInputError(
            Check.MISTAKE.explain(f"添付を画像の書き方で参照しているため、画面に表示されない: {'、'.join(images)}"),
            next_action="`![説明](attachment:名前)`をやめ、文中に`attachment:名前`とそのまま書いて再実行する",
        )
    return found


def post_text(post: uwi_thread.Post) -> str:
    fields = [post.body, post.question, post.reason, post.verification, *(choice.description for choice in post.choices)]
    return "\n\n".join(field for field in fields if field)


def entry_text(body: str) -> str:
    """WIの本文のうち、参照を探す文章を返す。スレッドの問いは標識のJSONから値に戻す。  pyfltr: allow-comment"""
    if not uwi_thread.is_thread(body):
        return body
    return "\n\n".join(post_text(post) for post in uwi_thread.parse(body).posts)


def changes(text: str, directory: pathlib.Path, *, saved: list[pathlib.Path] | None = None) -> attachments.Changes | None:
    """`text`が参照するファイルを`directory`から読み、本文と一緒に保存する添付を返す。加える添付がなければ`None`を返す。

    `saved`はそのWIに保存済みの添付で、手元に別の内容の同名のファイルがなければ、保存済みの添付への参照として扱う。
    保存の前に、名前・大きさ・秘匿値も確かめる。
    pyfltr: allow-comment
    """
    kept = {path.name: path for path in saved or []}
    added: list[tuple[str, bytes]] = []
    missing: list[str] = []
    for name, required in _names(text).items():
        source = directory / name
        if not source.is_file():
            if required and name not in kept:
                missing.append(name)
            continue
        data = _read(source)
        if name not in kept or kept[name].read_bytes() != data:
            added.append((name, data))
    if missing:
        raise WebInputError(
            Check.MISTAKE.explain(f"本文が参照する添付が見つからない: {'、'.join(missing)}（探した場所: {directory}）"),
            next_action=_MISSING_NEXT_ACTION.format(directory=directory),
        )
    if not added:
        return None
    with tempfile.TemporaryDirectory() as scratch, attachments.Changes(added=added).applied(pathlib.Path(scratch), "check.md"):
        pass
    return attachments.Changes(added=added)


def _read(source: pathlib.Path) -> bytes:
    try:
        with source.open("rb") as file:
            # pyfltr: allow-comment 上限を超えたことが分かる分だけ読み、拒否は保存と同じ検査に任せる。
            return file.read(attachments.SCREEN_LIMITS["file"] + 1)
    except OSError as error:
        raise WebInputError(
            f"添付を読めない: {source}（{error}）", next_action="ファイルの読み取り権限を確認して再実行する"
        ) from error
