import functools
import json
import pathlib
from typing import TypedDict, cast

REVIEW_RECEIPT_STATE = "exec_review_receipt_sources"
REVIEW_RECEIPT_DOCUMENTS = {
    "agent-basics:review-standards/SKILL.md": "SKILL.md",
    "agent-basics:reviewee-standards/references/reviewee.md": "reviewee.md",
    "agent-toolkit:delegate/roles/reader-fit-review.parent.md#「受領」": "reader-fit-review.parent.md",
}


def has_read_review_guidance(state: dict, subject: str, documents: tuple[str, ...]) -> bool:
    subjects = state.get(REVIEW_RECEIPT_STATE)
    prior = subjects.get(subject, {}) if isinstance(subjects, dict) else {}
    seen = prior.get("read", {})
    return all(
        document in REVIEW_RECEIPT_DOCUMENTS and seen.get(REVIEW_RECEIPT_DOCUMENTS[document]) is True for document in documents
    )


class Acceptance(TypedDict):
    max_chars: int
    includes: list[str]
    excludes: list[str]


class Guidance(TypedDict):
    full: str
    short: str | None


class OutputPolicy(TypedDict):
    omit_defaults: bool
    guidance: dict[str, Guidance]
    acceptance: dict[str, Acceptance]


GUIDANCE_STATE = "output_guidance_presented"


@functools.cache
def rules() -> OutputPolicy:
    path = pathlib.Path(__file__).with_name("output-policy.ts")
    source = path.read_text(encoding="utf-8").strip()
    # Claude Function hooksはコードだけをimportできるため、定義はJSON互換のTSとして共有する。  # pyfltr: allow-comment
    data, _ = json.JSONDecoder().raw_decode(source.removeprefix("const outputPolicy = "))
    return cast(OutputPolicy, data)


def guidance_text(state: dict, subject: str, name: str) -> tuple[str, bool]:
    """案内の全文を主体ごとに初回だけ返し、以後は短縮文を返す。2つ目の値は全文かどうか。  pyfltr: allow-comment

    全文の既出は配送の成否に合わせて`GUIDANCE_STATE`の主体の一覧へ名前を加えて記録する
    （hookは`notice.stage_delivery`へ`GUIDANCE_STATE`・主体・名前を渡し、出力後に記録させる）。
    """
    presented = state.get(GUIDANCE_STATE)
    names = presented.get(subject, []) if isinstance(presented, dict) else []
    first = not (isinstance(names, list) and name in names)
    return guidance_variant(name, short=not first), first


def guidance_variant(name: str, *, short: bool = False) -> str:
    entry = rules()["guidance"][name]
    return (entry["short"] if short else None) or entry["full"]


def remember_guidance(state: dict, subject: str, names: set[str]) -> dict:
    subjects = state.get(GUIDANCE_STATE)
    subjects = dict(subjects) if isinstance(subjects, dict) else {}
    previous = subjects.get(subject, [])
    delivered = {item for item in previous if isinstance(item, str)} if isinstance(previous, list) else set()
    if merged := delivered | names:
        subjects[subject] = sorted(merged)
    return {**state, GUIDANCE_STATE: subjects}


def forget_guidance(state: dict, subject: str, names: set[str]) -> dict:
    subjects = state.get(GUIDANCE_STATE)
    if not isinstance(subjects, dict) or not isinstance(previous := subjects.get(subject), list):
        return state
    subjects = dict(subjects)
    if remaining := [name for name in previous if name not in names]:
        subjects[subject] = remaining
    else:
        subjects.pop(subject)
    return {**state, GUIDANCE_STATE: subjects}
