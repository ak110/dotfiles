import datetime
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk.wi import filenames, filters, frontmatter, restore, sync, uwi
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

KEY = "user_rating"
RATINGS = ("good", "bad")


def ratable(metadata: Mapping[str, Any]) -> bool:
    return filters.normalized_source(metadata.get("source")) is not None


def rating_of(metadata: Mapping[str, Any]) -> str | None:
    value = str(metadata.get(KEY, "")).partition(" ")[0]
    return value if value in RATINGS else None


def rate(
    private_notes: pathlib.Path,
    filename: str,
    rating: str | None,
    *,
    storage: sync.Storage,
    saved: uwi.SavedAnswer | None = None,
) -> bool:
    """処理中のWIはエージェントが書き換え続けるため、画面が読んだ内容との一致は求めず、最新の内容の評価だけを替える。
    pyfltr: allow-comment(判断の理由)
    """
    name = filenames.validate_filename(filename, private_notes).name
    with storage.mutation(private_notes) as mutation, restore.restored(private_notes, [name]) as restoration:
        path = unique_dated_entry_path(private_notes, name) or next(
            (candidate for candidate in iter_entry_paths(private_notes) if candidate.name == name), None
        )
        if path is None:
            raise FileNotFoundError(name)
        text = frontmatter.decode_entry_text(path.read_bytes())
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is None or not ratable(parsed[0]):
            raise WebInputError(
                Check.MISTAKE.explain(f"goodとbadを付けられるのは、エージェントが書いたWIだけです: {name}"),
                next_action="sourceのあるWIを開く",
            )
        metadata, body = parsed
        changed = rating_of(metadata) != rating
        if changed:
            text = _rated(metadata, body, rating)
            frontmatter.write_entry_text(path, text)
        if saved is not None:
            saved.path, saved.text = path, text
        if changed:
            mutation.commit("chore: rate wi item", restoration.changes([path]))
    return changed


def _rated(metadata: dict[str, Any], body: str, rating: str | None) -> str:
    metadata.pop(KEY, None)
    if rating is not None:
        # 週次の振り返りが1行の検索で対象の週を選べるように、付けた日時も同じ値に入れる。 pyfltr: allow-comment(判断の理由)
        rated_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        metadata[KEY] = f"{rating} {rated_at}"
    return frontmatter.serialize_frontmatter(metadata, body)
