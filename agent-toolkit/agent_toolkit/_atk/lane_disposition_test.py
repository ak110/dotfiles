"""統合と公開前の照合が使う、WI 1件の処置の区分を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pytest

from agent_toolkit._atk import lane_settlement
from agent_toolkit._atk.wi import partial_record

_OID = "a" * 40
_PARTIAL = "# 件名\n\n" + partial_record.body(_OID)


@pytest.mark.parametrize(
    ("state", "text", "planned", "covered", "expected"),
    [
        ("adopted", _PARTIAL, "partial", False, "adopted"),
        ("rejected", _PARTIAL, None, False, "rejected"),
        ("processing", "# 件名\n", "partial", False, "partial"),
        ("processing", "# 件名\n", "adopted", False, "adopted"),
        ("inbox", _PARTIAL, None, True, "partial"),
        ("inbox", _PARTIAL, None, False, None),
        ("processing", "# 件名\n", None, True, None),
    ],
)
def test_disposition_is_decided_in_one_place(
    state: str, text: str, planned: lane_settlement.Disposition | None, covered: bool, expected: str | None
) -> None:
    assert lane_settlement.disposition(state, text, planned=planned, recorded=lambda _heads: covered) == expected
