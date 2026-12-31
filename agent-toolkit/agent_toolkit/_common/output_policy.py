import functools
import json
import pathlib
from typing import TypedDict, cast

REVIEW_RECEIPT_STATE = "exec_review_receipt_sources"
REVIEW_RECEIPT_DOCUMENTS = {
    "agent-basics:review-standards/SKILL.md": "SKILL.md",
    "agent-basics:reviewee-standards/SKILL.md": "reviewee-standards",
    "agent-toolkit:delegate/roles/reader-fit-review.parent.md#「受領」": "reader-fit-review.parent.md",
}

CODEX_BATCH_READING = (
    "1セルの目安は短い資料・コマンド出力を計2〜3件、長い資料は1区間。複数をまとめる時は、"
    '1行目の`// @exec: {"max_output_tokens":20000}`と各`exec_command`の`max_output_tokens`の両方に20000を指定'
)

CODEX_RUN_TO_END = (
    "async cmd=>{let r=await tools.exec_command({cmd,yield_time_ms:30000,max_output_tokens:20000});text(r);"
    'while(r.session_id){r=await tools.write_stdin({session_id:r.session_id,chars:"",yield_time_ms:300000,'
    "max_output_tokens:20000});text(r)}}"
)

CODEX_LONG_CELL = '// @exec: {"yield_time_ms":4510000,"max_output_tokens":20000}'

CODEX_WAITING = (
    "並行して進める仕事がなく、いずれ終わるコマンドは、別の応答で`write_stdin`を呼ばず、起動したセルの中で終了まで待つ。"
    "`exec_command`は約10秒（指定しても最長30秒）で`session_id`だけを返すので、"
    f"`store`に置く補助関数も次の形にする: `{CODEX_RUN_TO_END}`。"
    f"30秒を超えうるコマンドのセルは、1行目に`{CODEX_LONG_CELL}`を置く（ないと約30秒で戻る）。"
    "`// @exec`と`functions.wait`の`yield_time_ms`（ミリ秒）は、完了の見込みより長くする"
    "（`1`〜`1000`のような短い値と、`functions.wait`での省略は、結果のない応答を増やす）。"
)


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
    # Claude Function hooksはコードだけをインポートできるため、定義はJSON互換のTSとして共有する。
    # pyfltr: allow-comment(外部制約)
    data, _ = json.JSONDecoder().raw_decode(source.removeprefix("const outputPolicy = "))
    return cast(OutputPolicy, data)


def guidance_text(state: dict, subject: str, name: str) -> tuple[str, bool]:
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
