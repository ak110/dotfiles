import pathlib
import re

from agent_toolkit._common import startup_documents, task_documents
from agent_toolkit._testing.normative_contract import read_trigger_rows

_ROOT = pathlib.Path(__file__).resolve().parent
_UNCONDITIONAL = re.compile(r"(?:起動時|着手時|起動直後|開始時|受領時)")
"""起動するたびに必ず成立する、読込表の「時点または条件」の値と読む時機の箇条の条件。"""


def test_role_documents_have_no_unconditional_read_rows() -> None:
    found = [
        f"{document.name}: {condition}"
        for document in task_documents.role_documents(_ROOT)
        for condition, _documents in read_trigger_rows(document.read_text(encoding="utf-8"))
        if _UNCONDITIONAL.fullmatch(condition)
    ]
    assert not found, "起動直後に読ませる資料はstartup_documentsへ置く:\n" + "\n".join(found)


def test_startup_documents_exist() -> None:
    missing = []
    for document, references in startup_documents.role_startup_reading(_ROOT):
        for reference in references:
            try:
                startup_documents.resolve(reference, _ROOT)
            except ValueError as error:
                missing.append(f"{document.name}: {error}")
    assert not missing, "\n".join(missing)


def test_unconditional_row_detection_reports_startup_rows() -> None:
    text = (
        "| 時点または条件 | 全文読む資料 |\n| --- | --- |\n"
        "| 着手時 | `a.md` |\n| 判定する前 | `b.md` |\n\n| 条件 | 行動 |\n| --- | --- |\n| 起動時 | 手順 |\n\n"
        "- 起動時は、`c.md`を読む。\n- 起動時の入力が欠けた時は、`d.md`を読む。\n- 起動時に手順を確かめる。\n"
    )
    assert [condition for condition, _ in read_trigger_rows(text) if _UNCONDITIONAL.fullmatch(condition)] == [
        "着手時",
        "起動時",
    ]
