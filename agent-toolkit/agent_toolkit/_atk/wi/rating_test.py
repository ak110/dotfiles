from pathlib import Path

import pytest

from agent_toolkit._atk.wi import frontmatter, layout, rating, sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository

_NAME = "20260101-120000-001.md"
_PATH = f"2026/01/{_NAME}"
_TEXT = (
    "---\ntype: awi\nstate: processing\ntarget_repo: github.com/owner/repo\nsource: session-review\npriority: low\n---\n"
    "\n元の本文\n\n## ユーザーコメント\n\n要望\n"
)
_LOCAL = sync.Storage(local_only=True)


def _saved(root: Path) -> tuple[dict[str, object], str]:
    parsed = frontmatter.parse_frontmatter(layout.entry_path(root, _NAME).read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed


def _notes(tmp_path: Path, text: str) -> Path:
    return init_repository(tmp_path / "notes", files={_PATH: text}, commit_message="準備")


def test_rate_replaces_and_cancels_without_touching_the_rest(tmp_path: Path) -> None:
    root = _notes(tmp_path, _TEXT)
    metadata, body = _saved(root)
    for chosen in ("good", "bad"):
        assert rating.rate(root, _NAME, chosen, storage=_LOCAL)
        rated, rated_body = _saved(root)
        assert rating.rating_of(rated) == chosen
        assert ({key: value for key, value in rated.items() if key != rating.KEY}, rated_body) == (metadata, body)
        assert not git_output(root, "status", "--porcelain")
    head = git_output(root, "rev-parse", "HEAD")
    assert not rating.rate(root, _NAME, "bad", storage=_LOCAL)
    assert git_output(root, "rev-parse", "HEAD") == head
    assert rating.rate(root, _NAME, None, storage=_LOCAL)
    assert _saved(root) == (metadata, body)


def test_rate_refuses_what_the_user_wrote(tmp_path: Path) -> None:
    text = _TEXT.replace("source: session-review\n", "")
    root = _notes(tmp_path, text)
    with pytest.raises(WebInputError, match="エージェントが書いたWIだけ"):
        rating.rate(root, _NAME, "good", storage=_LOCAL)
    assert (root / _PATH).read_text(encoding="utf-8") == text


def test_rate_reaches_an_entry_moved_to_history(tmp_path: Path) -> None:
    root = _notes(tmp_path, _TEXT.replace("processing", "adopted"))
    record = wi_archive.Record(
        _PATH,
        git_output(root, "rev-parse", "HEAD"),
        git_output(root, "rev-parse", f"HEAD:{_PATH}"),
        {"type": "awi", "state": "adopted", "target_repo": "github.com/owner/repo", "source": "session-review"},
        False,
        None,
        "採否",
    )
    (root / _PATH).unlink()
    ledger = wi_archive.ledger_path(root, "202601")
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode({_NAME: record}))
    commit_all(root, "退避")

    assert rating.rate(root, _NAME, "bad", storage=_LOCAL)
    text = git_output(root, "show", f"HEAD:{_PATH}")
    assert "user_rating: bad " in text and "state: adopted" in text and "元の本文" in text
    assert not wi_archive.records(root)
    assert not git_output(root, "status", "--porcelain")
