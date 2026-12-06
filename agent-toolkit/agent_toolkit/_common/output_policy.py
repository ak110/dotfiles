import functools
import json
import pathlib
from typing import TypedDict, cast

from agent_toolkit._common.session_layout import valid_session_id
from agent_toolkit._common.session_state import read_state

REVIEW_RECEIPT_STATE = "exec_review_receipt_sources"
REVIEW_RECEIPT_DOCUMENTS = {
    "agent-basics:review-standards/SKILL.md": "SKILL.md",
    "agent-basics:review-standards/references/reviewee.md": "reviewee.md",
    "agent-toolkit:delegate/roles/reader-fit-review.parent.md#「受領」": "reader-fit-review.parent.md",
}


def has_read_review_guidance(session_id: str, documents: tuple[str, ...]) -> bool:
    if not valid_session_id(session_id):
        return False
    subjects = read_state(session_id).get(REVIEW_RECEIPT_STATE)
    prior = subjects.get("main", {}) if isinstance(subjects, dict) else {}
    seen = prior.get("read", {})
    return all(
        document in REVIEW_RECEIPT_DOCUMENTS and seen.get(REVIEW_RECEIPT_DOCUMENTS[document]) is True for document in documents
    )


def was_review_guidance_presented(session_id: str, guidance: frozenset[str]) -> bool:
    if not valid_session_id(session_id):
        return False
    subjects = read_state(session_id).get(REVIEW_RECEIPT_STATE)
    prior = subjects.get("main", {}) if isinstance(subjects, dict) else {}
    presented = prior.get("presented", [])
    return bool(guidance) and isinstance(presented, list) and guidance.issubset(presented)


class Acceptance(TypedDict):
    max_chars: int
    includes: list[str]
    excludes: list[str]


class Guidance(TypedDict):
    full: str
    short: str


class OutputPolicy(TypedDict):
    omit_defaults: bool
    guidance: dict[str, Guidance]
    wait_improvement_guidance: str
    acceptance: dict[str, Acceptance]


GUIDANCE_STATE = "output_guidance_presented"


@functools.cache
def rules() -> OutputPolicy:
    path = pathlib.Path(__file__).with_name("output-policy.ts")
    source = path.read_text(encoding="utf-8").strip()
    # Claude Function hooksはコードだけをimportできるため、定義はJSON互換のTSとして共有する。  # pyfltr: allow-comment
    return cast(OutputPolicy, json.loads(source.removeprefix("export default ").removesuffix(";")))


def guidance_text(state: dict, subject: str, name: str) -> tuple[str, bool]:
    """案内の全文を主体ごとに初回だけ返し、以後は短縮文を返す。2つ目の値は全文かどうか。  pyfltr: allow-comment

    全文の既出は配送の成否に合わせて`GUIDANCE_STATE`の主体の一覧へ名前を加えて記録する
    （hookは`notice.stage_delivery`へ`GUIDANCE_STATE`・主体・名前を渡し、出力後に記録させる）。
    """
    entry = rules()["guidance"][name]
    presented = state.get(GUIDANCE_STATE)
    names = presented.get(subject, []) if isinstance(presented, dict) else []
    first = not (isinstance(names, list) and name in names)
    return (entry["full"] if first else entry["short"]), first
