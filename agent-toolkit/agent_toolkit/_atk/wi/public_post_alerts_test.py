import datetime
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._atk.wi import public_post_alerts as posts


def _review_page(*pulls: tuple[int, bool, list[dict[str, Any]]]) -> dict[str, Any]:
    nodes = [{"number": n, "reviews": {"pageInfo": {"hasNextPage": more}, "nodes": rows}} for n, more, rows in pulls]
    return {"data": {"repository": {"pullRequests": {"nodes": nodes}}}}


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
        return [
            [{"id": 1, "number": 1, "body": "ok"}],
            [{"id": 2, "number": 2, "body": text, "pull_request": {}, "updated_at": "same"}],
        ]

    def review_pages(repo: str) -> list[Any]:
        if fail and repo.endswith("/gv"):
            raise posts.alerts.AlertCollectError("一覧の取得失敗")
        rows = [{"fullDatabaseId": str(i), "body": body, "author": None} for i, body in ((1, "ok"), (2, text))]
        return [_review_page((2, False, rows))]

    def save(_root: Path, *, messages: list[str], **kwargs: Any) -> None:
        assert kwargs["question_type"] == "report"
        logs.extend(messages)
        saved.extend(messages)

    monkeypatch.setattr(posts.github_submission, "_github_api", api)
    monkeypatch.setattr(posts, "_review_pages", review_pages)
    monkeypatch.setattr(posts.config_settings, "load_private_terms", lambda: terms)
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
    monkeypatch.setattr(posts.config_settings, "load_private_terms", lambda: ("qz",))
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


def test_reviews_are_fetched_in_pages_not_per_pull(monkeypatch: pytest.MonkeyPatch) -> None:
    queries: list[list[str]] = []
    endpoints: list[str] = []

    def query(command: list[str], **_kwargs: Any) -> list[Any]:
        queries.append(command)
        first = [(n, False, [{"fullDatabaseId": str(10 + n), "body": "本文", "author": {"login": "a"}}]) for n in range(1, 101)]
        return [_review_page(*first), _review_page((101, True, []), (102, False, []))]

    def api(endpoint: str, **_kwargs: Any) -> list[Any]:
        endpoints.append(endpoint)
        if "/reviews?" in endpoint:
            return [[{"id": 900, "body": "x"}], [{"id": 901, "body": "y"}]]
        return [[{"number": 1, "pull_request": {}}]] if "/issues?" in endpoint else [[]]

    monkeypatch.setattr(posts.alerts, "run_alert_json_command", query)
    monkeypatch.setattr(posts.github_submission, "_github_api", api)
    found = dict(posts._posts("org/repo"))
    assert len(queries) == 1
    assert {"owner=org", "name=repo"} <= set(queries[0])
    # 1つのPRのレビューが100件を超える時だけ、そのPRを全ページ取得する。  pyfltr: allow-comment
    assert [e for e in endpoints if "/reviews?" in e] == ["repos/org/repo/pulls/101/reviews?per_page=100"]
    assert found["pulls/100/reviews/110"] == {"id": "110", "body": "本文", "user": {"login": "a"}}
    assert {"pulls/101/reviews/900", "pulls/101/reviews/901"} <= set(found)


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (posts.alerts.AlertCollectError("失敗（exit=1）: gh: HTTP 503\nToken ghp_" + "a" * 36), "HTTP 503"),
        (KeyError("QZ計画"), "KeyError"),
        (AttributeError("応答 " + "x" * 5000 + " qz"), "AttributeError"),
    ],
)
def test_failure_names_the_fetch_and_hides_private_terms(
    error: Exception, shown: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    visited: list[str] = []

    def api(endpoint: str, *, paginate: bool = False) -> Any:
        visited.append(endpoint)
        if paginate and "/gv/pulls/comments" in endpoint:
            raise error
        return [[]] if paginate else {"private": False}

    monkeypatch.setattr(posts.github_submission, "_github_api", api)
    monkeypatch.setattr(posts.config_settings, "load_private_terms", lambda: ("qz",))
    monkeypatch.setattr(
        posts.config_settings, "repository_settings", lambda **_kw: {posts.model_price_alerts.DOTFILES_REPO: {}}
    )
    monkeypatch.setattr(posts.state_paths, "state_dir", lambda: tmp_path)
    assert not posts.check(tmp_path, datetime.datetime.now(datetime.UTC))
    failure = capsys.readouterr().err
    assert "ak110/gvの公開投稿を照合できません" in failure and shown in failure
    assert "qz" not in failure.casefold() and "ghp_a" not in failure
    assert len(failure) < 2000
    assert any("/.github/releases" in endpoint for endpoint in visited)
    assert "取得先: repos/ak110/gv/pulls/comments?per_page=100" in failure


@pytest.mark.parametrize(
    ("content", "succeeds"), [('{"private_terms": "[]"}', True), ("{", False)], ids=["empty", "unreadable"]
)
def test_unreadable_terms_are_not_reported_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], content: str, succeeds: bool
) -> None:
    shared = tmp_path / "shared.json"
    shared.write_text(content, encoding="utf-8")
    monkeypatch.setattr(posts.config_settings, "shared_settings_path", lambda **_kwargs: shared)
    assert posts.check(tmp_path, datetime.datetime.now(datetime.UTC)) is succeeds
    output = capsys.readouterr()
    assert output.out.startswith("成功: ") is succeeds
    assert ("読めない" in output.err) is not succeeds
