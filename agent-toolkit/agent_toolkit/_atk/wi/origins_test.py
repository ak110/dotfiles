from pathlib import Path

import pytest

from agent_toolkit._atk.wi import batch, entries, frontmatter, origins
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
