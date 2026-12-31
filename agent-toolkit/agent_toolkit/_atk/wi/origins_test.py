from pathlib import Path

import pytest

from agent_toolkit._atk.wi import batch, entries, frontmatter, origin_list, origins
from agent_toolkit._atk.wi.web_input import WebInputError

_FIRST = "20261228-123456-001.md"
_OTHER = "20261228-123456-002.md"
_CHILD = "20261228-123456-003.md"


def _write(notes: Path, name: str, **fields: object) -> None:
    path = entries.entry_path(notes, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"type": "awi", "state": "inbox", "target_repo": "example.org/team/project", **fields}
    path.write_text(frontmatter.serialize_frontmatter(data, "\n# 依頼\n"), encoding="utf-8")


def test_original_requests_are_not_dependencies(tmp_path):
    _write(tmp_path, _FIRST)
    _write(tmp_path, _OTHER, depends_on=[_FIRST])
    _write(tmp_path, _CHILD, type="uwi", origin_awi=[_FIRST, _OTHER])
    assert origins.resolve(tmp_path, [_CHILD]) == [_FIRST, _OTHER]
    _write(tmp_path, _OTHER, origin_awi=[_CHILD])
    assert origins.resolve(tmp_path, [_OTHER]) == [_FIRST]
    _write(tmp_path, _CHILD, type="uwi", origin_awi=[_OTHER])
    with pytest.raises(WebInputError):
        origins.resolve(tmp_path, [_CHILD])


def test_batch_renames_the_origin_without_changing_the_request():
    data = {"origin_awi": [_FIRST], "depends_on": [_CHILD]}
    body = f"\n# {_FIRST}\n"
    entry = batch.BatchEntry(_OTHER, frontmatter.serialize_frontmatter(data, body), data, body)
    text = batch._rewrite_depends_on(entry, {_FIRST: _OTHER}, case_sensitive=True)  # noqa: SLF001
    assert frontmatter.parse_frontmatter(text) == ({**data, "origin_awi": [_OTHER]}, body)


def test_missing_source_can_be_retried_after_sync(tmp_path):
    with pytest.raises(WebInputError) as error:
        origins.resolve(tmp_path, [_FIRST])
    assert "同期" in error.value.next_action
    _write(tmp_path, _FIRST)
    assert origins.resolve(tmp_path, [_FIRST]) == [_FIRST]


def test_numbered_answers_and_standalone_questions(tmp_path, monkeypatch):
    from agent_toolkit._atk.wi import request_thread, sync

    def records(notes, *names):
        if not names:
            sync.assert_repo_lock_held(notes)
        return {}

    monkeypatch.setattr(request_thread.wi_archive, "records", records)
    monkeypatch.setattr(request_thread, "_originals", lambda *_: ["最初\n# 依頼"])
    _write(tmp_path, _OTHER, type="uwi")
    _write(tmp_path, _CHILD, proposal_id=f"answer/{_OTHER}/1")
    with pytest.raises(WebInputError) as error:
        origins.resolve(tmp_path, [_OTHER])
    assert "--from-wi none" in error.value.next_action
    assert request_thread.read(tmp_path, _OTHER) == request_thread.read(tmp_path, _CHILD)
    assert len(request_thread.read(tmp_path, _OTHER)) == 2
    _write(tmp_path, _FIRST)
    _write(tmp_path, _OTHER, type="uwi", origin_awi=[_FIRST])
    assert origins.resolve(tmp_path, [_CHILD]) == [_FIRST]
    history = request_thread.read(tmp_path, _FIRST)
    assert history == request_thread.read(tmp_path, _CHILD)
    assert len(history) == 3
    assert "エージェントの番" in history[0][0]


def test_request_made_from_a_reply_to_a_daily_notice_is_its_own_origin(tmp_path):
    _write(tmp_path, _OTHER, type="uwi", question_type="report", source="daily-notice")
    _write(tmp_path, _CHILD, proposal_id=f"answer/{_OTHER}/1")
    assert origins.resolve(tmp_path, [_CHILD]) == [_CHILD]
    assert origin_list.read(tmp_path, [_CHILD]) == [{"filename": _CHILD, "title": "依頼"}]
    with pytest.raises(WebInputError, match="元のAWIがない"):
        origins.resolve(tmp_path, [_CHILD, _OTHER])


def test_shared_origin_is_listed_once(tmp_path):
    middle = "20261228-123456-004.md"
    _write(tmp_path, _FIRST)
    _write(tmp_path, _OTHER, origin_awi=[_FIRST])
    _write(tmp_path, middle, origin_awi=[_FIRST])
    _write(tmp_path, _CHILD, type="uwi", origin_awi=[_OTHER, middle])
    assert origins.resolve(tmp_path, [_CHILD]) == [_FIRST]
