import datetime
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._atk.wi import public_post_alerts as posts


def test_patrol_all_pages_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    terms = ("架空", "qz")
    now = datetime.datetime.now(datetime.UTC)
    logs: list[str] = []
    saved: list[str] = []
    visited = set()
    fail = True
    text = "QZ"

    def api(endpoint: str, *, paginate: bool = False) -> Any:
        name = endpoint.split("/")[2]
        visited.add(name)
        if not paginate:
            return {"private": False}
        if fail and name == "gv" and "/reviews?" in endpoint:
            raise posts.alerts.AlertCollectError("一覧の取得失敗")
        return [
            [{"id": 1, "number": 1, "body": "ok"}],
            [{"id": 2, "number": 2, "body": text, "pull_request": {}, "updated_at": "same"}],
        ]

    def save(_root: Path, *, messages: list[str], **kwargs: Any) -> None:
        assert kwargs["question_type"] == "report"
        logs.extend(messages)
        saved.extend(messages)

    monkeypatch.setattr(posts.github_submission, "_github_api", api)
    monkeypatch.setattr(posts.config_settings, "saved_private_terms", lambda: terms)
    monkeypatch.setattr(
        posts.config_settings, "repository_settings", lambda **_kwargs: {posts.model_price_alerts.DOTFILES_REPO: {}}
    )
    monkeypatch.setattr(posts.state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(posts.entries, "iter_entries", lambda *_args: ((None, None, msg, None, None) for msg in saved))
    monkeypatch.setattr(posts.add, "add_entries", save)
    assert not posts.check(tmp_path, now)
    assert visited == {"dotfiles", "pyfltr", "pytilpack", "GLATasks", "lc", "gv", ".github"}
    assert not (tmp_path / "public-posts/gv.json").exists()
    fail = False
    logs.clear()
    assert posts.check(tmp_path, now)
    assert len(logs) == 4 and all("/gv/" in log and "Delete revision" in log and "QZ" not in log for log in logs)
    logs.clear()
    assert posts.check(tmp_path, now) and not logs
    text = "架空"
    assert posts.check(tmp_path, now)
    assert len(logs) == 35
    assert all("未変更" in log for log in logs)
    terms = ()
    visited.clear()
    assert posts.check(tmp_path, now) and not visited


def test_only_known_authors_are_repaired(monkeypatch: pytest.MonkeyPatch) -> None:
    authors = frozenset({"owner", "agent", "ci"})
    rows = [(name, {"user": {"login": name}, "body": "Qz架空", "title": "QZ"}) for name in [*authors, "other"]]
    monkeypatch.setattr(posts, "_posts", lambda _repo: iter(rows))
    repaired = set()
    logs: list[str] = []

    def edit(key: str, row: dict, updates: dict) -> dict:
        repaired.add(key)
        assert updates == {"body": "＊＊＊＊", "title": "＊＊"}
        return row | updates

    posts.scan("org/repo", ("qz", "架空"), {}, logs.append, authors=authors, repair=edit)
    assert repaired == authors
    assert len(logs) == 4 and all("Delete revision" in log and "場所:" in log for log in logs)
    with pytest.raises(ValueError, match="修正後"):
        posts.scan("org/repo", ("qz",), {}, logs.append, authors=authors, repair=lambda _key, row, _updates: row)


@pytest.mark.parametrize("failure", ["save", "notify"])
def test_resume_notifications(failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[str] = []
    now = datetime.datetime.now(datetime.UTC)
    fail = True

    def api(endpoint: str, *, paginate: bool = False) -> Any:
        if endpoint.endswith("/gv"):
            raise posts.alerts.AlertCollectError("公開判定失敗")
        if not paginate:
            return {"private": True}
        assert "/gv/" in endpoint
        return [[{"id": i, "body": "Qz"} for i in (1, 2)]] if "/releases?" in endpoint else [[]]

    def notify(_root: Path, *, messages: list[str], **kwargs: Any) -> None:
        if failure == "notify" and fail and saved:
            raise OSError
        saved.extend(messages)

    write = posts.atomic_write

    def save(path: Path, data: str) -> None:
        if failure == "save" and fail:
            raise OSError
        write(path, data)

    monkeypatch.setattr(posts, "atomic_write", save)
    monkeypatch.setattr(posts.entries, "iter_entries", lambda *_args: ((None, None, msg, None, None) for msg in saved))
    monkeypatch.setattr(posts.github_submission, "_github_api", api)
    monkeypatch.setattr(posts.config_settings, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(
        posts.config_settings, "repository_settings", lambda **_kw: {posts.model_price_alerts.DOTFILES_REPO: {}}
    )
    monkeypatch.setattr(posts.state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(posts.add, "add_entries", notify)
    assert not posts.check(tmp_path, now)
    assert len(saved) == (1 if failure == "notify" else 2)
    fail = False
    assert posts.check(tmp_path, now)
    assert len(saved) == len(set(saved)) == 2
