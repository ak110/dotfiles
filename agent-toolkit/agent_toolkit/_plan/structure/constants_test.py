import pytest
from pyfltr.colloquial import check as _colloquial_check

from agent_toolkit._plan.structure import constants as plan_constants

pytestmark = pytest.mark.windows


def test_cause_record_labels_pass_colloquial_check() -> None:
    """許容語彙表から対象項目が失われた場合に失敗し、行頭語の改称を判断する契機とする。"""
    deny_patterns = _colloquial_check.load_patterns(_colloquial_check.DENY_PATH)
    allow_patterns = _colloquial_check.load_patterns(_colloquial_check.ALLOW_PATH)

    for label in (*plan_constants.CAUSE_RECORD_REQUIRED_LABELS, *plan_constants.CAUSE_RECORD_OPTIONAL_LABELS):
        diagnostics = _colloquial_check.scan_text(label, deny_patterns, allow_patterns)
        assert not diagnostics, (label, diagnostics)
