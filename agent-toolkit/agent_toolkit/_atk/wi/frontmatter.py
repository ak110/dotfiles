import pathlib
import typing

from agent_toolkit._atk.wi.constants import (
    CONFIRM_PLAN_KEY,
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
    WI_REWORK_KEY,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    WI_UPSTREAM_RELEASES_KEY,
)
from agent_toolkit._common import frontmatter
from agent_toolkit._common.frontmatter import normalize_newlines

__all__ = [
    "awaiting_observation",
    "counted_adoptions",
    "decode_entry_text",
    "has_merge_branch",
    "is_bundle",
    "is_observation",
    "normalize_newlines",
    "parse_frontmatter",
    "serialize_frontmatter",
    "write_entry_text",
]

_TYPED_KEYS = frozenset({"queue_schedule", WI_LEGACY_LOW_KEY, CONFIRM_PLAN_KEY})
_RETIRED_KEYS = frozenset({"hold_record"})


def parse_frontmatter(text: str) -> tuple[dict[str, typing.Any], str] | None:
    parsed = frontmatter.parse_frontmatter(text, typed_keys=_TYPED_KEYS)
    if parsed is not None and (legacy := parsed[0].pop(WI_LEGACY_LOW_KEY, None)) is not None:
        parsed[0].setdefault(WI_PRIORITY_KEY, "low" if legacy is True else "normal")
    return parsed


def has_merge_branch(metadata: typing.Mapping[str, typing.Any]) -> bool:
    value = metadata.get("merge_branch")
    return isinstance(value, str) and bool(value.strip())


def is_observation(metadata: typing.Mapping[str, typing.Any]) -> bool:
    return bool(metadata.get(WI_OBSERVES_KEY))


def is_bundle(metadata: typing.Mapping[str, typing.Any]) -> bool:
    return metadata.get("source") == "implement" and has_merge_branch(metadata)


def counted_adoptions(
    adopted: typing.Mapping[str, typing.Mapping[str, typing.Any]],
    origins: typing.Mapping[str, typing.Mapping[str, typing.Any]],
) -> set[str]:
    """除くのは、公開後の確認だけのAWIと、束ねた元のAWIが別に数えられる代表である。
    元のAWIは代表を`depends_on`に持ち、代表より先に登録されている。
    `merge_branch`は、引き渡しや単発の実装をした通常のAWIにも付くため、それだけでは除かない。
    pyfltr: allow-comment(判断の理由)
    """
    bundled = {
        name
        for origin, metadata in origins.items()
        if not has_merge_branch(metadata) and not is_observation(metadata)
        for name in metadata.get("depends_on") or ()
        if origin < name and name in adopted and is_bundle(adopted[name])
    }
    return {name for name, metadata in adopted.items() if name not in bundled and not is_observation(metadata)}


def serialize_frontmatter(data: typing.Mapping[str, typing.Any], body: str) -> str:
    """状態や期限を変える経路ごとに消すと、消し忘れた経路で役目を終えた記録が残る。 pyfltr: allow-comment(判断の理由)"""
    stale = set(_RETIRED_KEYS)
    if data.get("state") != WI_STATE_PROCESSING:
        stale |= {WI_LEASE_KEY, WI_OWNER_KEY}
    if "cooldown_until" not in data:
        stale |= {WI_COOLDOWN_REASON_KEY, WI_UPSTREAM_RELEASES_KEY}
        if data.get("state") != WI_STATE_PROCESSING:
            stale.add(WI_COOLDOWN_RECHECK_KEY)
    if data.get("state") != WI_STATE_INBOX:
        stale.add(WI_REWORK_KEY)
    if data.get("state") not in WI_PROCESSABLE_STATES:
        stale.add(WI_NEXT_STEP_MISSING_KEY)
    if data.get("state") not in WI_ACTIVE_STATES:
        stale.add(WI_NEXT_STEP_KEY)
        if data.get("type") == WI_TYPE_AWI:
            stale.add("target_commit")
    if stale & data.keys():
        data = {key: value for key, value in data.items() if key not in stale}
    return frontmatter.serialize_frontmatter(data, body)


def decode_entry_text(data: bytes) -> str:
    """読み取り時にテキストIOのユニバーサル改行処理を経ないため、Windowsで保存したCRLFの本文がfrontmatterの区切りの一致
    確認と読み直した本文との一致判定に失敗する。 pyfltr: allow-comment(外部制約)
    """
    return normalize_newlines(data.decode("utf-8"))


def write_entry_text(path: pathlib.Path, content: str) -> None:
    """テキストモードは指定がなければプラットフォームの改行へ変換するため、Windowsで保存した本文がCRLFとなり、bytesで読
    み直す処理がfrontmatterを解析できなくなる。 pyfltr: allow-comment(外部制約)
    """
    from agent_toolkit._atk import wi_save  # noqa: PLC0415

    wi_save.write(path, normalize_newlines(content))


def awaiting_observation(kind: str | None, state: str, metadata: dict[str, typing.Any]) -> bool:
    if kind != WI_TYPE_AWI or state not in WI_PROCESSABLE_STATES:
        return False
    return is_observation(metadata)
