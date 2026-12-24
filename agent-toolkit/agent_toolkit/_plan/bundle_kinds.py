from __future__ import annotations

import dataclasses
import enum


class Role(enum.Enum):
    MAIN = "main"
    ATTACHMENT = "attachment"
    STANDALONE = "standalone"


@dataclasses.dataclass(frozen=True)
class BundleKind:
    key: str
    suffix: str
    role: Role
    current: bool
    display_name: str = ""
    stored: bool = True
    review_table: bool = False

    def matches(self, name: str) -> bool:
        return name.endswith(self.suffix)

    def name_for(self, stem: str) -> str:
        return f"{stem}{self.suffix}"


MAIN = BundleKind("main", ".md", Role.MAIN, current=True, display_name="メイン")
DETAIL = BundleKind("detail", ".detail.md", Role.ATTACHMENT, current=False, display_name="詳細")

BUGS = BundleKind("bugs", ".bugs.md", Role.ATTACHMENT, current=True, display_name="バグ")
PLAN_REVIEW = BundleKind(
    "plan-review", ".plan-review.tsv", Role.ATTACHMENT, current=False, display_name="計画レビュー指摘管理表", review_table=True
)
EXEC_REVIEW = BundleKind(
    "exec-review", ".exec-review.tsv", Role.ATTACHMENT, current=True, display_name="実行レビュー指摘管理表", review_table=True
)
SIMILAR_REVIEW = BundleKind(
    "similar-review", ".similar-review.md", Role.ATTACHMENT, current=True, display_name="類似見直しの記録"
)
OWNER_RECORD = BundleKind("owner", ".owner.json", Role.ATTACHMENT, current=True, stored=False)
CREATED_RECORD = BundleKind("created", ".created.json", Role.ATTACHMENT, current=True, stored=False)
HANDOFF = BundleKind("handoff", ".handoff.md", Role.STANDALONE, current=True)
LEGACY_REVIEW = BundleKind("review", ".review.md", Role.ATTACHMENT, current=False)
WORKAROUND_CHECK = BundleKind("workaround-check", "-workaround-check.md", Role.ATTACHMENT, current=False)
CODEX_LOG = BundleKind("codex-log", ".codex.log", Role.ATTACHMENT, current=False)

ALL_KINDS: tuple[BundleKind, ...] = (
    MAIN,
    DETAIL,
    BUGS,
    PLAN_REVIEW,
    EXEC_REVIEW,
    SIMILAR_REVIEW,
    OWNER_RECORD,
    CREATED_RECORD,
    HANDOFF,
    LEGACY_REVIEW,
    WORKAROUND_CHECK,
    CODEX_LOG,
)

LINKED_ATTACHMENTS: tuple[BundleKind, ...] = tuple(
    kind for kind in ALL_KINDS if kind.role is Role.ATTACHMENT and kind.display_name
)

STORED_ATTACHMENTS: tuple[BundleKind, ...] = tuple(
    kind for kind in ALL_KINDS if kind.role is Role.ATTACHMENT and kind.current and kind.stored
)

_VIEWABLE_EXTENSIONS = (".md", ".tsv")


_MATCH_ORDER: tuple[BundleKind, ...] = tuple(
    sorted((kind for kind in ALL_KINDS if kind is not MAIN), key=lambda kind: len(kind.suffix), reverse=True)
)


def kind_of_name(name: str) -> BundleKind | None:
    for kind in _MATCH_ORDER:
        if kind.matches(name):
            return kind
    return MAIN if MAIN.matches(name) else None


def main_name_of(name: str) -> str | None:
    kind = kind_of_name(name)
    if kind is None or kind.role is Role.STANDALONE:
        return None
    return MAIN.name_for(name.removesuffix(kind.suffix))


def sibling_name(name: str, kind: BundleKind) -> str:
    own = kind_of_name(name)
    stem = name.removesuffix(own.suffix) if own is not None else name.rsplit(".", 1)[0]
    return kind.name_for(stem)


def is_viewable_name(name: str, *, current_only: bool = False) -> bool:
    kind = kind_of_name(name)
    if kind is None or not kind.suffix.endswith(_VIEWABLE_EXTENSIONS):
        return False
    return kind.current or not current_only


def is_listed_name(name: str, *, main_exists: bool) -> bool:
    kind = kind_of_name(name)
    if kind is None:
        return False
    if kind.review_table:
        return not main_exists
    return kind.role is not Role.ATTACHMENT


def is_review_table_name(name: str) -> bool:
    kind = kind_of_name(name)
    return kind is not None and kind.review_table
