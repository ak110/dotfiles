import pytest

from agent_toolkit._hooks import work_contract


@pytest.fixture(autouse=True)
def _existing_work_contract(tmp_path, monkeypatch):
    path = tmp_path / "work-contract.md"
    path.write_text("目的: 個別チェックの検証\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args, **_kwargs: path)
