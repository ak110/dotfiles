import dataclasses
import pathlib
import re
import shlex
import tempfile

import markdown_it

from agent_toolkit._atk.wi import attachments, uwi_thread
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

REFERENCE = re.compile(r"(?<![A-Za-z0-9_.-])attachment:([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?)")
"""画面が添付として表示する参照の書式。`wi_attachments.js`の`REFERENCE`と同じにする。 pyfltr: allow-comment(連動先)"""

_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})

_MISSING_NEXT_ACTION = (
    "添付するファイルを{directory}へ置いて再実行する。"
    "書式の説明など、添付を指さない文字列は`attachment:名前`のようにバッククォートで囲む"
)


def _names(text: str) -> dict[str, bool]:
    """1行のコードの中は画面では置き換わるが、書式の説明でもあるため、ファイルがある時だけ添付にする。
    pyfltr: allow-comment(判断の理由)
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
    thread = uwi_thread.parse_or_none(body)
    return body if thread is None else "\n\n".join(post_text(post) for post in thread.posts)


def changes(
    text: str,
    directory: pathlib.Path,
    *,
    saved: list[pathlib.Path] | None = None,
    inherited: list[pathlib.Path] | None = None,
) -> attachments.Changes | None:
    kept = {path.name: path for path in saved or []}
    originals = {path.name: path for path in inherited or []}
    added: list[tuple[str, bytes]] = []
    missing: list[str] = []
    for name, required in _names(text).items():
        source = originals.get(name, directory / name)
        if not source.is_file():
            if required and name not in kept:
                missing.append(name)
            continue
        data = attachments.read_source(source)
        if name not in kept or not attachments.saved_as(kept[name].read_bytes(), data):
            added.append((name, data))
    if missing:
        raise WebInputError(
            Check.MISTAKE.explain(f"本文が参照する添付が見つからない: {'、'.join(missing)}（探した場所: {directory}）"),
            next_action=_MISSING_NEXT_ACTION.format(directory=directory),
        )
    if not added:
        return None
    checked = attachments.Changes(added=added, reports=False)
    with tempfile.TemporaryDirectory() as scratch, checked.applied(pathlib.Path(scratch), "check.md"):
        pass
    return attachments.Changes(added=added)


@dataclasses.dataclass(frozen=True)
class Draft:
    text: str
    directory: pathlib.Path

    def changes(self, private_notes: pathlib.Path, filename: str) -> attachments.Changes | None:
        saved = attachments.paths(private_notes, filename)
        found = changes(entry_text(self.text), self.directory, saved=saved)
        replaceable = {path.name for path in saved if path.name.casefold() != attachments.HISTORY_NAME}
        if found and (names := [name for name, _ in found.added if name in replaceable]):
            sources = " ".join(shlex.quote(str(self.directory / name)) for name in names)
            raise WebInputError(
                Check.MISTAKE.explain(f"中身の違う同名の添付がある: {'、'.join(names)}"),
                next_action=(
                    f"新しい中身に差し替える時は`atk wi attach --replace {filename} {sources}`の後に同じ操作を再実行する。"
                    "両方を残す時は、ファイルと本文の参照を別の名前にする"
                ),
            )
        return found
