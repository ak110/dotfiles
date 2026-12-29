import json
from pathlib import Path

import pytest

from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError


def test_ledger_accepts_extensions_and_checks_required_fields(tmp_path: Path) -> None:
    name = "20260101-120000-001.md"
    item = wi_archive.Record(
        f"2026/01/{name}",
        "a" * 40,
        "b" * 40,
        {"type": "awi", "state": "adopted", "target_repo": "github.com/example/repo"},
        False,
        None,
        "完了",
    )
    ledger = wi_archive.ledger_path(tmp_path, "202601")
    ledger.parent.mkdir()
    data = json.loads(wi_archive.encode({name: item}))
    data[name]["future"] = {"nested": True}
    ledger.write_text(json.dumps(data), encoding="utf-8")
    assert wi_archive.decode(ledger.read_bytes(), "202601") == {name: item}
    records = wi_archive.records(tmp_path)
    assert records == {name: item}
    assert json.loads(wi_archive.encode(records)) == data
    del data[name]["answered"]
    ledger.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ActionableError, match="answered"):
        wi_archive.records(tmp_path)
    data[name]["answered"] = 1
    ledger.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ActionableError, match="退避記録の項目が不正"):
        wi_archive.records(tmp_path)
