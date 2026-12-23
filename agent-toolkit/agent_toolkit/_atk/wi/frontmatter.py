import pathlib
import typing

from agent_toolkit._atk.wi.constants import (
    OBSERVATION_KEY,
    WI_ACTIVE_STATES,
    WI_COOLDOWN_REASON_KEY,
    WI_COOLDOWN_RECHECK_KEY,
    WI_LEASE_KEY,
    WI_LEGACY_LOW_KEY,
    WI_NEXT_STEP_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_OBSERVES_KEY,
    WI_OWNER_KEY,
    WI_PRIORITY_KEY,
    WI_PROCESSABLE_STATES,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    normalized_wi_type,
)
from agent_toolkit._common import frontmatter
from agent_toolkit._common.frontmatter import normalize_newlines

__all__ = [
    "bundled_adoptions",
    "decode_entry_text",
    "has_merge_branch",
    "is_counted_adoption",
    "is_observation",
    "note_missing_next_step",
    "normalize_newlines",
    "parse_frontmatter",
    "serialize_frontmatter",
    "write_entry_text",
]

_TYPED_KEYS = frozenset({"queue_schedule", WI_LEGACY_LOW_KEY})
_RETIRED_KEYS = frozenset({"hold_record"})
"""撤去した付随の記録。保存のたびに除き、既存の項目からも消えるようにする。  pyfltr: allow-comment"""


def parse_frontmatter(text: str) -> tuple[dict[str, typing.Any], str] | None:
    parsed = frontmatter.parse_frontmatter(text, typed_keys=_TYPED_KEYS)
    if parsed is not None and (legacy := parsed[0].pop(WI_LEGACY_LOW_KEY, None)) is not None:
        parsed[0].setdefault(WI_PRIORITY_KEY, "low" if legacy is True else "normal")
    return parsed


def has_merge_branch(metadata: typing.Mapping[str, typing.Any]) -> bool:
    """マージ用AWIかを、起票経路（`source`）によらず空でない`merge_branch`の有無で判定する。

    implementで実装したAWIも`add-awi-by-user`など別の`source`を持つため、`source`を判定に使わない。
    pyfltr: allow-comment
    """
    value = metadata.get("merge_branch")
    return isinstance(value, str) and bool(value.strip())


def bundled_adoptions(adopted: typing.Mapping[str, typing.Mapping[str, typing.Any]]) -> set[str]:
    """採用済みAWI（名前と前付け）から、件数に数えないものを返す。束ねた元のAWIが別に数えられる代表である。

    `merge_branch`は、引き渡しや単発の実装をした通常のAWIにも付くため、それだけでは除かない。
    `implement`が先にあったAWIを代表へ束ねた時は、元のAWIが代表を`depends_on`に持つ。
    pyfltr: allow-comment
    """
    return {
        name
        for origin, metadata in adopted.items()
        if not has_merge_branch(metadata)
        for name in metadata.get("depends_on") or ()
        if origin < name and name in adopted and has_merge_branch(adopted[name]) and adopted[name].get("source") == "implement"
    }


def is_observation(metadata: typing.Mapping[str, typing.Any]) -> bool:
    """別のAWIの完成条件を公開後に確かめるだけのAWIかを返す。  pyfltr: allow-comment"""
    return bool(metadata.get(WI_OBSERVES_KEY))


def is_counted_adoption(metadata: typing.Mapping[str, typing.Any]) -> bool:
    """採用の件数に数えるAWIかを返す。マージ用と公開後の確認は、元の仕事と二重に数えるため外す。  pyfltr: allow-comment"""
    return not has_merge_branch(metadata) and not is_observation(metadata)


_CONTINUATION_KEYS = (WI_NEXT_STEP_KEY, OBSERVATION_KEY, "depends_on", "cooldown_until", WI_COOLDOWN_RECHECK_KEY)


def note_missing_next_step(data: dict[str, typing.Any]) -> None:
    if normalized_wi_type(data.get("type")) == WI_TYPE_AWI and not has_merge_branch(data):
        data[WI_NEXT_STEP_MISSING_KEY] = True


def serialize_frontmatter(data: typing.Mapping[str, typing.Any], body: str) -> str:
    """WIを保存する唯一の書き出しで、役目を終えた付随の記録を削除する。

    processing以外の項目から所有を、冷却期限のない項目から根拠を、冷却期限のないprocessing以外の項目から再確認の回数を、すべての項目から撤去した記録を除く。
    次の一手が未記録の印は、続きか待ちが書かれた時と、保留か採否を終えた時に、次の一手は採否を終えた時に除く。
    状態や期限を変える経路ごとに消すと、消し忘れた経路で役目を終えた記録が残る。
    pyfltr: allow-comment
    """
    stale = set(_RETIRED_KEYS)
    if data.get("state") != WI_STATE_PROCESSING:
        stale |= {WI_LEASE_KEY, WI_OWNER_KEY}
    if "cooldown_until" not in data:
        stale.add(WI_COOLDOWN_REASON_KEY)
        if data.get("state") != WI_STATE_PROCESSING:
            stale.add(WI_COOLDOWN_RECHECK_KEY)
    if data.get("state") not in WI_PROCESSABLE_STATES or any(data.get(key) for key in _CONTINUATION_KEYS):
        stale.add(WI_NEXT_STEP_MISSING_KEY)
    if data.get("state") not in WI_ACTIVE_STATES:
        stale.add(WI_NEXT_STEP_KEY)
    if stale & data.keys():
        data = {key: value for key, value in data.items() if key not in stale}
    return frontmatter.serialize_frontmatter(data, body)


def decode_entry_text(data: bytes) -> str:
    """キュー項目のbytesをUTF-8でデコードし、改行をLFへ正規化して返す。

    読み取り時にテキストIOのユニバーサル改行処理を経ないため、Windowsで保存したCRLFの本文が
    frontmatterの区切りの一致確認と読み直した本文との一致判定に失敗する。デコードの時点で正規化して両者をそろえる。
    追記で保存bytesをそのまま保つ場合は、保存する内容の組み立てへ本関数を使わない。
    """
    return normalize_newlines(data.decode("utf-8"))


def write_entry_text(path: pathlib.Path, content: str) -> None:
    """キュー項目の本文をLF改行のUTF-8で保存する。

    テキストモードは指定がなければプラットフォームの改行へ変換するため、Windowsで保存した本文がCRLFとなり、
    bytesで読み直す処理がfrontmatterを解析できなくなる。本文をLFへ正規化したうえでテキストモードを
    経ずに符号化して書き込み、保存形式を実行環境から独立させる。
    """
    path.write_bytes(normalize_newlines(content).encode("utf-8"))
