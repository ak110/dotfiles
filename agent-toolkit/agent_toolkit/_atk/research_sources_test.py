import argparse
import datetime
import http.client
import json
import typing
import urllib.parse
from typing import Any

import pytest

from agent_toolkit._atk import (
    research_sources,
    research_subscriptions,
    run_script,
    run_skill,
)
from agent_toolkit._common import display_time, private_notes, session_review
from agent_toolkit._testing import git_repository

_SLOT = "research@2026-11-22"
_NOW = datetime.datetime(2026, 11, 22, 6, tzinfo=datetime.UTC)
_TOKEN = "AAAAAAAAAAAAAAAAAAAAAsecret-bearer-token-value"
_FULL_TEXT = "合成の投稿本文。" + "この文は記録へ残してはならない長い本文の一部である。" * 20
_CHANGELOG = b"# Changelog\n\n## 2.3.0\n\n- New hooks event\n\n## 2.2.0\n\n- Faster startup\n\n## 2.1.0\n\n- Old entry\n"


def _releases(*items):
    return json.dumps(
        [
            {"tag_name": tag, "published_at": published, "html_url": f"https://github.com/r/{tag}", "body": f"notes {tag}"}
            for tag, published in items
        ]
    ).encode()


class _Recorded:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append((url, headers))
        for prefix, response in self.responses.items():
            if url.startswith(prefix):
                return typing.cast(tuple[int, bytes], response(url) if callable(response) else response)
        raise OSError(f"未記録のURL: {url}")

    def x_calls(self):
        return [url for url, _headers in self.calls if url.startswith(research_sources.X_API_BASE)]


def _timeline(count, *, newest=200):
    def respond(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        has_id_bound = "since_id" in query or "until_id" in query
        has_time_bound = "start_time" in query or "end_time" in query
        if "/tweets/search/" in url and has_id_bound and has_time_bound:
            return (
                400,
                json.dumps(
                    {
                        "title": "Invalid Request",
                        "errors": [
                            {
                                "message": "Invalid use of 'since_id' or 'until_id' in conjunction with 'start_time' or 'end_time'."
                            }
                        ],
                    }
                ).encode(),
            )
        since = int(query.get("since_id", ["0"])[0])
        until = int(query.get("until_id", [str(newest + 1)])[0])
        matched = [
            {"id": str(newest - index), "created_at": "2026-11-21T00:00:00.000Z", "text": f"{_FULL_TEXT}{index}"}
            for index in range(count)
            if since < newest - index < until
        ]
        offset = int(query.get("pagination_token", ["0"])[0])
        limit = int(query["max_results"][0])
        posts = matched[offset : offset + limit]
        meta: dict[str, object] = {"result_count": len(posts)}
        if posts:
            meta["newest_id"] = posts[0]["id"]
            meta["oldest_id"] = posts[-1]["id"]
        if offset + len(posts) < len(matched):
            meta["next_token"] = str(offset + len(posts))
        return 200, json.dumps({"data": posts, "meta": meta}).encode()

    return respond


_BASELINE_SHA = "a" * 40

_COMMITS = f"https://api.github.com/repos/{research_sources.CLAUDE_CODE_REPOSITORY}/commits"


def _base_responses():
    return {
        research_sources.CLAUDE_CODE_CHANGELOG: (200, _CHANGELOG),
        _COMMITS: (200, json.dumps([{"sha": _BASELINE_SHA}]).encode()),
        f"https://raw.githubusercontent.com/{research_sources.CLAUDE_CODE_REPOSITORY}/{_BASELINE_SHA}/CHANGELOG.md": (
            200,
            b"## 2.2.0\n\n- Faster startup\n\n## 2.1.0\n\n- Old entry\n",
        ),
        "https://api.github.com/repos/google-antigravity/antigravity-cli/releases": (
            200,
            _releases(("1.6.4", "2026-11-21T00:00:00Z"), ("1.5.30", "2026-11-01T00:00:00Z")),
        ),
        "https://api.github.com/repos/openai/codex/releases": (
            200,
            _releases(("rust-v0.9", "2026-11-20T00:00:00Z"), ("rust-v0.8", "2026-11-01T00:00:00Z")),
        ),
        "https://api.github.com/repos/anomalyco/opencode/releases": (500, b'{"message": "Server Error"}'),
    }


@pytest.fixture(autouse=True)
def _init_notes():
    git_repository.init_repository(private_notes.default_private_notes())


def _subscriptions(**changes):
    path = private_notes.default_private_notes() / research_subscriptions.FILENAME
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    path.write_text(json.dumps(saved | changes), encoding="utf-8")


@pytest.fixture(name="x_settings")
def _x_settings(monkeypatch, tmp_path):
    env_file = tmp_path / "x-api.env"
    env_file.write_text(f"{research_sources.X_TOKEN_VARIABLE}={_TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_X_API_ENV", f"{research_sources.X_TOKEN_VARIABLE}={_TOKEN}")
    _subscriptions(accounts=["poteto", "mattpocockuk"])
    _subscriptions(queries=["claude code hooks"])
    return env_file


def _by_source(result):
    return {source["source"]: source for source in result["sources"]}


def test_without_usage_start_x_api_is_not_called(x_settings):
    del x_settings
    fetch = _Recorded(_base_responses())
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    sources = _by_source(result)
    assert fetch.x_calls() == []
    assert result["x_api"] == {"enabled": False, "posts_read": 0, "users_looked_up": 0}
    assert sources["x:account:poteto"]["status"] == "skipped"
    assert "weekly_research_x_api" in sources["x:account:poteto"]["reason"]
    assert sources["changelog:claude-code"]["status"] == "read"
    assert sources["changelog:codex"]["count"] == 1


def test_missing_key_does_not_call_x_api(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=["poteto"])
    fetch = _Recorded(_base_responses())
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    assert fetch.x_calls() == []
    assert "X_BEARER_TOKEN" in _by_source(result)["x:account:poteto"]["reason"]


def test_weekly_comparison_targets_exclude_versions_without_content():
    releases = [
        {"tag_name": "v2.4.2", "published_at": "2026-11-22T00:00:00Z", "body": "## v2.4.2"},
        {"tag_name": "v2.4.1", "published_at": "2026-11-21T00:00:00Z", "body": ""},
        {"tag_name": "v2.4.0", "published_at": "2026-11-20T00:00:00Z", "body": "New flags"},
        {"tag_name": "v2.3.0", "published_at": "2026-11-01T00:00:00Z", "body": "Old flags"},
    ]
    fetch = _Recorded(
        {**_base_responses(), "https://api.github.com/repos/openai/codex/releases": (200, json.dumps(releases).encode())}
    )
    result = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))
    items = result["changelog:codex"]["items"]
    assert [item["comparison_required"] for item in items] == [False, False, True]


def test_reads_only_after_previous_position_and_commits_after_save(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    responses = {
        **_base_responses(),
        f"{research_sources.X_API_BASE}/users/by/username/poteto": (200, b'{"data": {"id": "11"}}'),
        f"{research_sources.X_API_BASE}/users/by/username/mattpocockuk": (200, b'{"data": {"id": "22"}}'),
        f"{research_sources.X_API_BASE}/users/11/tweets": _timeline(3, newest=105),
        f"{research_sources.X_API_BASE}/users/22/tweets": _timeline(2, newest=205),
        f"{research_sources.X_API_BASE}/tweets/search/recent": _timeline(1, newest=305),
    }
    fetch = _Recorded(responses)
    first = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))
    assert first["x:account:poteto"]["count"] == 3
    assert "start_time" in fetch.x_calls()[1]
    assert not research_sources.load_state()["positions"]
    research_sources.mark_read(_SLOT, ("changelog:claude-code",))
    assert research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert state["positions"]["x:account:poteto"] == "105"
    assert state["positions"]["changelog:claude-code"] == "2.3.0"
    assert state["user_ids"] == {"poteto": "11", "mattpocockuk": "22"}

    responses[f"{research_sources.X_API_BASE}/users/11/tweets"] = _timeline(5, newest=107)
    responses[research_sources.CLAUDE_CODE_CHANGELOG] = (200, b"## 2.4.0\n\n- Newer\n\n" + _CHANGELOG)
    fetch = _Recorded(responses)
    second = _by_source(research_sources.collect("research@2026-11-29", fetch=fetch, now=_NOW))
    assert [post["id"] for post in second["x:account:poteto"]["items"]] == ["107", "106"]
    assert [item["version"] for item in second["changelog:claude-code"]["items"]] == ["2.4.0"]
    assert not any("/users/by/username/" in url for url in fetch.x_calls())
    assert any("since_id=105" in url for url in fetch.x_calls())


def _max_results(fetch, path):
    return [
        int(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["max_results"][0]) for url in fetch.x_calls() if path in url
    ]


def test_account_reads_all_pages_beyond_100_and_clears_gap(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=["poteto"])
    _subscriptions(queries=[])
    gap_until = _post_id(_NOW - datetime.timedelta(days=2))
    pos_id = _post_id(_NOW - datetime.timedelta(days=1))
    newest_id = _post_id(_NOW)
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(
        research_sources.positions_path(),
        {
            "positions": {"x:account:poteto": str(pos_id)},
            "user_ids": {"poteto": "11"},
            "gaps": {"x:account:poteto": {"start_time": "2026-11-15T00:00:00Z", "until_id": str(gap_until)}},
        },
    )
    timeline = f"{research_sources.X_API_BASE}/users/11/tweets"

    def respond(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if "until_id" in query:
            return _timeline(120, newest=gap_until - 1)(url)
        return _timeline(230, newest=newest_id)(url)

    fetch = _Recorded({**_base_responses(), timeline: respond})
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    source = _by_source(result)["x:account:poteto"]
    assert source["status"] == "read"
    assert source["count"] == 350
    assert result["x_api"]["posts_read"] == 350
    assert len(fetch.x_calls()) == 5
    assert research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert state["positions"]["x:account:poteto"] == str(newest_id)
    assert not state["gaps"]


@pytest.mark.parametrize("phase", ["new", "gap", "gap_then_new"])
def test_mid_pagination_failure_preserves_read_posts_and_resumes_without_duplicates(x_settings, monkeypatch, phase):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=["poteto"])
    _subscriptions(queries=[])
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    if phase == "new":
        initial_state: dict[str, Any] = {"positions": {"x:account:poteto": "100"}, "user_ids": {"poteto": "11"}}
    elif phase == "gap":
        initial_state = {
            "positions": {"x:account:poteto": "400"},
            "user_ids": {"poteto": "11"},
            "gaps": {"x:account:poteto": {"since_id": "100", "until_id": "351"}},
        }
    else:
        initial_state = {
            "positions": {"x:account:poteto": "200"},
            "user_ids": {"poteto": "11"},
            "gaps": {"x:account:poteto": {"since_id": "100", "until_id": "151"}},
        }
    session_review.write(research_sources.positions_path(), initial_state)
    timeline = f"{research_sources.X_API_BASE}/users/11/tweets"

    fail_third = True

    def respond(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        is_gap = "until_id" in query
        if (
            fail_third
            and query.get("pagination_token") == ["200"]
            and ((phase == "gap" and is_gap) or (phase in {"new", "gap_then_new"} and not is_gap))
        ):
            return 403, json.dumps({"title": "Forbidden", "detail": f"limit {_TOKEN}"}).encode()
        if phase == "new":
            return _timeline(250, newest=350)(url)
        if phase == "gap":
            return _timeline(250, newest=350)(url) if is_gap else _timeline(20, newest=420)(url)
        return _timeline(350, newest=450)(url)

    first_fetch = _Recorded({**_base_responses(), timeline: respond})
    first_result = research_sources.collect(_SLOT, fetch=first_fetch, now=_NOW)
    first_source = _by_source(first_result)["x:account:poteto"]
    assert first_source["status"] == "read"
    expected_first = 200 if phase in {"new", "gap"} else 250
    assert first_source["count"] == expected_first
    assert first_result["x_api"]["posts_read"] == expected_first
    assert "HTTP 403" in first_source["reason"]
    assert _TOKEN not in first_source["reason"]
    assert research_sources.commit_positions(_SLOT)

    fail_third = False
    second_slot = "research@2026-11-29"
    second_fetch = _Recorded({**_base_responses(), timeline: respond})
    second_result = research_sources.collect(second_slot, fetch=second_fetch, now=_NOW)
    second_source = _by_source(second_result)["x:account:poteto"]
    assert second_source["status"] == "read"
    assert research_sources.commit_positions(second_slot)

    all_ids = [item["id"] for item in first_source["items"]] + [item["id"] for item in second_source["items"]]
    assert len(all_ids) == len(set(all_ids))
    if phase == "new":
        assert sorted(all_ids, key=int) == [str(i) for i in range(101, 351)]
        expected_pos = "350"
    elif phase == "gap":
        assert sorted(all_ids, key=int) == [str(i) for i in range(101, 351)] + [str(i) for i in range(401, 421)]
        expected_pos = "420"
    else:
        assert sorted(all_ids, key=int) == [str(i) for i in range(101, 151)] + [str(i) for i in range(201, 451)]
        expected_pos = "450"
    state = research_sources.load_state()
    assert state["positions"]["x:account:poteto"] == expected_pos
    assert not state["gaps"]


def _post_id(when):
    return (int(when.timestamp() * 1000) - research_sources._X_EPOCH_MS) << 22  # noqa: SLF001


def test_search_reads_top_relevancy_without_carrying_over_gap(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=[])
    source = "x:search:claude code hooks"
    endpoint = f"{research_sources.X_API_BASE}/tweets/search/recent"
    until = _post_id(_NOW - datetime.timedelta(days=1))
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(
        research_sources.positions_path(),
        {
            "positions": {source: str(until + 10)},
            "gaps": {source: {"start_time": "2026-11-10T00:00:00Z", "until_id": str(until)}},
        },
    )
    newest = _post_id(_NOW)
    fetch = _Recorded({**_base_responses(), endpoint: _timeline(50, newest=newest)})
    result = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))[source]
    assert len(fetch.x_calls()) == 1
    query = urllib.parse.parse_qs(urllib.parse.urlparse(fetch.x_calls()[0]).query)
    assert query["sort_order"] == ["relevancy"]
    assert query["max_results"] == [str(research_sources.X_SEARCH_MAX_RESULTS)]
    assert result["count"] == research_sources.X_SEARCH_MAX_RESULTS
    assert "上位だけ" in result["reason"]
    assert research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert source not in state["gaps"]
    assert state["positions"][source] == str(newest)


def test_search_lower_bound_is_kept_within_seven_days_as_since_id(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=[])
    old = _NOW - datetime.timedelta(days=7, minutes=1)
    old_id = str(_post_id(old))
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(research_sources.positions_path(), {"positions": {"x:search:claude code hooks": old_id}})
    fetch = _Recorded({**_base_responses(), f"{research_sources.X_API_BASE}/tweets/search/recent": _timeline(0)})
    sources = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))
    (url,) = fetch.x_calls()
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert "start_time" not in query
    assert "since_id" in query
    assert research_sources._x_time(query["since_id"][0]) > _NOW - datetime.timedelta(days=7)  # noqa: SLF001
    assert "直近7日" in sources["x:search:claude code hooks"]["reason"]


def test_x_api_error_includes_errors_messages(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=[])
    error_body = json.dumps(
        {
            "title": "Invalid Request",
            "errors": [{"message": "Invalid use of 'since_id' or 'until_id' in conjunction with 'start_time' or 'end_time'."}],
        }
    ).encode()
    fetch = _Recorded({**_base_responses(), f"{research_sources.X_API_BASE}/tweets/search/recent": (400, error_body)})
    source = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))["x:search:claude code hooks"]
    assert source["status"] == "failed"
    assert "HTTP 400" in source["reason"]
    assert "Invalid use of 'since_id' or 'until_id'" in source["reason"]


def test_fake_timeline_rejects_id_and_time_bounds_together():
    fake = _timeline(5, newest=200)
    status, body = fake("https://api.x.com/2/tweets/search/recent?start_time=2026-11-15T00:00:00Z&until_id=199&max_results=10")
    assert status == 400
    assert "Invalid use of 'since_id' or 'until_id'" in body.decode()


def test_unreadable_sources_keep_position_and_hide_key(x_settings, monkeypatch, caplog):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(
        research_sources.positions_path(),
        {
            "positions": {"x:account:poteto": "90", "changelog:opencode": "2026-11-01T00:00:00+00:00"},
            "user_ids": {"poteto": "11"},
        },
    )
    responses = {
        **_base_responses(),
        f"{research_sources.X_API_BASE}/users/11/tweets": (
            402,
            json.dumps({"title": "CreditsDepleted", "detail": f"token {_TOKEN} has no credits"}).encode(),
        ),
        f"{research_sources.X_API_BASE}/users/by/username/mattpocockuk": (401, b'{"title": "Unauthorized"}'),
        f"{research_sources.X_API_BASE}/tweets/search/recent": (429, b'{"title": "Too Many Requests"}'),
    }
    fetch = _Recorded(responses)
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    sources = _by_source(result)
    assert sources["x:account:poteto"]["status"] == "failed"
    assert "HTTP 402" in sources["x:account:poteto"]["reason"]
    assert sources["changelog:opencode"]["status"] == "failed"
    assert all(headers.get("Authorization") == f"Bearer {_TOKEN}" for url, headers in fetch.calls if "api.x.com" in url)
    research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert state["positions"]["x:account:poteto"] == "90"
    assert state["positions"]["changelog:opencode"] == "2026-11-01T00:00:00+00:00"
    written = json.dumps(result, ensure_ascii=False) + caplog.text
    written += "".join(path.read_text(encoding="utf-8") for path in session_review.directory().rglob("*.json"))
    assert _TOKEN not in written


def test_records_keep_no_full_post_text(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    responses = {
        **_base_responses(),
        f"{research_sources.X_API_BASE}/users/by/username/": (200, b'{"data": {"id": "11"}}'),
        f"{research_sources.X_API_BASE}/users/11/tweets": _timeline(2, newest=105),
        f"{research_sources.X_API_BASE}/tweets/search/recent": _timeline(1, newest=305),
    }
    result = research_sources.collect(_SLOT, fetch=_Recorded(responses), now=_NOW)
    output = json.dumps(result, ensure_ascii=False)
    assert _FULL_TEXT in output
    research_sources.commit_positions(_SLOT)
    stored = b"".join(path.read_bytes() for path in session_review.directory().rglob("*") if path.is_file())
    assert _FULL_TEXT[:40].encode() not in stored
    assert _TOKEN.encode() not in stored
    event = {"type": "user", "message": {"content": [{"type": "tool_result", "content": output}]}}
    summarized = run_skill.summarize_event_line(json.dumps(event, ensure_ascii=False))
    assert _FULL_TEXT[:40] not in summarized
    assert json.loads(summarized)["type"] == "user"
    assert run_skill.summarize_event_line(_FULL_TEXT) == json.dumps({"omitted_chars": len(_FULL_TEXT)})


def test_script_prints_result_for_launched_slot(monkeypatch, capsys):
    monkeypatch.setenv(session_review.WEEKLY_SLOT_ENV, _SLOT)
    seen = []

    def collect(slot, **_kwargs):
        seen.append(slot)
        return {"slot": slot, "sources": []}

    monkeypatch.setattr(research_sources, "collect", collect)
    assert run_script.dispatch(argparse.Namespace(script_name="research-sources", script_args=[])) == 0
    assert json.loads(capsys.readouterr().out)["slot"] == _SLOT
    assert seen == [_SLOT]


def test_claude_code_first_run_reads_versions_since_seven_days_ago():
    fetch = _Recorded(_base_responses())
    sources = _by_source(research_sources.collect(_SLOT, fetch=fetch, now=_NOW))
    assert [item["version"] for item in sources["changelog:claude-code"]["items"]] == ["2.3.0"]
    (commits,) = [url for url, _headers in fetch.calls if url.startswith(_COMMITS)]
    assert "until=2026-11-15T06%3A00%3A00Z" in commits


@pytest.mark.parametrize(
    ("position", "baseline", "status", "versions"),
    [
        ("2.2.0", None, "read", ["2.3.0"]),
        ("1.0.0", b"## 2.1.0\n", "read", ["2.3.0", "2.2.0"]),
        ("1.0.0", b"## 0.9.0\n", "failed", []),
    ],
)
def test_claude_code_position_is_not_skipped(position, baseline, status, versions):
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(research_sources.positions_path(), {"positions": {"changelog:claude-code": position}})
    responses = _base_responses()
    if baseline is not None:
        responses[
            f"https://raw.githubusercontent.com/{research_sources.CLAUDE_CODE_REPOSITORY}/{_BASELINE_SHA}/CHANGELOG.md"
        ] = (
            200,
            baseline,
        )
    sources = _by_source(research_sources.collect(_SLOT, fetch=_Recorded(responses), now=_NOW))
    assert sources["changelog:claude-code"]["status"] == status
    assert [item["version"] for item in sources["changelog:claude-code"]["items"]] == versions
    if status == "read":
        research_sources.mark_read(_SLOT, ("changelog:claude-code",))
    else:
        with pytest.raises(ValueError, match="changelog:claude-code"):
            research_sources.mark_read(_SLOT, ("changelog:claude-code",))
    research_sources.commit_positions(_SLOT)
    expected = "2.3.0" if status == "read" else position
    assert research_sources.load_state()["positions"]["changelog:claude-code"] == expected


def _release_pages(pages):
    def respond(url):
        page = int(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["page"][0])
        return 200, _releases(*pages[page - 1]) if page <= len(pages) else b"[]"

    return respond


@pytest.mark.parametrize("reach_previous", [True, False])
def test_github_releases_follow_pages_until_previous_position(monkeypatch, reach_previous):
    monkeypatch.setattr(research_sources, "GITHUB_PAGES", 2)
    newer = [(f"v{index}", f"2026-11-21T{index // 60:02d}:{index % 60:02d}:00Z") for index in range(100)]
    older = (
        [("v-old", "2026-11-01T00:00:00Z")]
        if reach_previous
        else [(f"w{index}", "2026-11-20T00:00:00Z") for index in range(100)]
    )
    responses = {**_base_responses(), "https://api.github.com/repos/openai/codex/releases": _release_pages([newer, older])}
    sources = _by_source(research_sources.collect(_SLOT, fetch=_Recorded(responses), now=_NOW))
    codex = sources["changelog:codex"]
    if reach_previous:
        research_sources.mark_read(_SLOT, ("changelog:codex",))
    research_sources.commit_positions(_SLOT)
    position = research_sources.load_state()["positions"].get("changelog:codex")
    if reach_previous:
        assert codex["count"] == 100
        assert position == display_time.local_iso("2026-11-21T01:39:00+00:00")
    else:
        assert codex["status"] == "failed"
        assert position == (_NOW - datetime.timedelta(days=7)).astimezone().isoformat()


@pytest.mark.parametrize(
    ("repositories", "expected"),
    [
        ('{"github.com/ak110/dotfiles":{"edit":"allow"}}', True),
        ('{"github.com/ak110/dotfiles":{"edit":"awi"}}', True),
        ('{"github.com/ak110/dotfiles":{"edit":"deny"}}', False),
        ('{"github.com/test/package":{"edit":"allow"}}', False),
    ],
)
def test_model_reputation_must_be_read_only_where_guide_is_updatable(monkeypatch, repositories, expected):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", repositories)
    research_sources.collect(_SLOT, fetch=_Recorded(_base_responses()), now=_NOW)
    assert ("web:model-reputation" in research_sources.unread_sources(_SLOT)) is expected


def test_model_sources_advance_only_when_marked_read(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"github.com/test/package":{"edit":"deny"}}')
    first = research_sources.collect(_SLOT, fetch=_Recorded(_base_responses()), now=_NOW)
    since = {source["source"]: source["since"] for source in first["model_sources"]}
    assert set(since) == {*research_sources.MODEL_SOURCES, "web:tools:github.com/test/package"}
    assert set(since.values()) == {(_NOW - datetime.timedelta(days=7)).astimezone().isoformat()}
    with pytest.raises(ValueError, match="x:account:poteto"):
        research_sources.mark_read(_SLOT, ("x:account:poteto",))
    assert research_sources.mark_read(_SLOT, ("web:topics",)) == ["web:topics"]
    assert research_sources.commit_positions(_SLOT)
    later = _NOW + datetime.timedelta(days=8)
    second = research_sources.collect("research@2026-11-29", fetch=_Recorded(_base_responses()), now=later)
    since = {source["source"]: source["since"] for source in second["model_sources"]}
    assert since["web:topics"] == _NOW.astimezone().isoformat()
    assert since["web:hacker-news"] == (later - datetime.timedelta(days=7)).astimezone().isoformat()


@pytest.mark.parametrize("source", ["web:hacker-news", "web:model-reputation"])
def test_script_marks_model_sources_read(monkeypatch, capsys, source):
    monkeypatch.setenv(session_review.WEEKLY_SLOT_ENV, _SLOT)
    result = research_sources.collect(_SLOT, fetch=_Recorded(_base_responses()), now=_NOW)
    assert source in {item["source"] for item in result["model_sources"]}
    args = argparse.Namespace(script_name="research-sources", script_args=["--mark-read", source])
    assert run_script.dispatch(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "slot": _SLOT,
        "marked": [source],
        "unreadable": [],
        "unread": [other for other in research_sources.unread_sources(_SLOT) if other != source],
    }
    research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()["positions"]
    assert state[source] == _NOW.astimezone().isoformat()
    assert state["changelog:claude-code"] == "2.2.0"
    assert state["changelog:codex"] == (_NOW - datetime.timedelta(days=7)).astimezone().isoformat()


@pytest.mark.parametrize(
    ("gap_status", "newer_status", "status", "ids", "position", "gap"),
    [
        (200, 200, "read", ["105", "104", "112", "111"], "112", None),
        (503, 200, "failed", [], "110", {"since_id": "103", "until_id": "106"}),
        (200, 503, "read", ["105", "104"], "110", None),
    ],
)
def test_unread_range_result_is_kept_when_newer_range_fails(
    x_settings, monkeypatch, gap_status, newer_status, status, ids, position, gap
):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=["poteto"])
    _subscriptions(queries=[])
    session_review.directory().joinpath("weekly").mkdir(parents=True, exist_ok=True)
    session_review.write(
        research_sources.positions_path(),
        {
            "positions": {"x:account:poteto": "110"},
            "user_ids": {"poteto": "11"},
            "gaps": {"x:account:poteto": {"since_id": "103", "until_id": "106"}},
        },
    )
    timeline = _timeline(12, newest=112)

    def respond(url):
        gap_request = "until_id=" in url
        code = gap_status if gap_request else newer_status
        return timeline(url) if code == 200 else (code, json.dumps({"title": f"Unavailable {_TOKEN}"}).encode())

    fetch = _Recorded({**_base_responses(), f"{research_sources.X_API_BASE}/users/11/tweets": respond})
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    source = _by_source(result)["x:account:poteto"]
    assert source["status"] == status
    assert [item["id"] for item in source["items"]] == ids
    assert result["x_api"]["posts_read"] == len(ids)
    assert _TOKEN not in json.dumps(result, ensure_ascii=False)
    research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert state["positions"]["x:account:poteto"] == position
    assert state["gaps"].get("x:account:poteto") == gap


def test_weekly_releases_require_review_of_truncated_versions_before_advancing():
    release_url = "https://github.com/anomalyco/opencode/releases/tag/v2.4.0"
    releases = [
        {
            "tag_name": "v2.4.0",
            "published_at": "2026-11-20T00:00:00Z",
            "html_url": release_url,
            "body": "x" * 4001 + "\nMCP Events",
        },
        {"tag_name": "v2.3.2", "published_at": "2026-11-01T00:00:00Z"},
    ]
    responses = _base_responses()
    responses.update(
        {
            "https://api.github.com/repos/anomalyco/opencode/releases": (200, json.dumps(releases).encode()),
            "https://api.github.com/repos/modelcontextprotocol/modelcontextprotocol/releases": (200, b"[]"),
            "https://api.github.com/repos/modelcontextprotocol/python-sdk/releases": (200, b"[]"),
        }
    )
    fetch = _Recorded(responses)
    result = research_sources.collect(_SLOT, fetch=fetch, now=_NOW)
    sources = _by_source(result)
    (item,) = sources["changelog:opencode"]["items"]
    assert item["version"] == "v2.4.0"
    assert item["url"] == release_url
    assert item["truncated"] is True
    assert sources["changelog:mcp-spec"]["status"] == "read"
    assert sources["changelog:mcp-python-sdk"]["status"] == "read"
    assert [item["version"] for item in sources["changelog:antigravity"]["items"]] == ["1.6.4"]
    assert sources["changelog:antigravity"]["items"][0]["text"] == "notes 1.6.4"
    assert "web:antigravity" not in {source["source"] for source in result["model_sources"]}

    assert research_sources.commit_positions(_SLOT)
    assert (
        research_sources.load_state()["positions"]["changelog:opencode"]
        == (_NOW - datetime.timedelta(days=7)).astimezone().isoformat()
    )
    next_slot = "research@2026-11-29"
    later = _by_source(research_sources.collect(next_slot, fetch=fetch, now=_NOW + datetime.timedelta(days=7)))
    assert [item["version"] for item in later["changelog:opencode"]["items"]] == ["v2.4.0"]
    assert research_sources.mark_read(next_slot, ("changelog:opencode",)) == ["changelog:opencode"]
    assert research_sources.commit_positions(next_slot)
    assert research_sources.load_state()["positions"]["changelog:opencode"] == display_time.local_iso(
        "2026-11-20T00:00:00+00:00"
    )


def test_all_accounts_and_queries_are_read_without_rotation():
    accounts = tuple(f"account{index}" for index in range(22))
    queries = tuple(f"query {index}" for index in range(12))
    ids = {account: str(index) for index, account in enumerate(accounts, 1)}
    responses = {f"{research_sources.X_API_BASE}/users/{user_id}/tweets": _timeline(5, newest=200) for user_id in ids.values()}
    responses[f"{research_sources.X_API_BASE}/tweets/search/recent"] = _timeline(30, newest=_post_id(_NOW))
    fetch = _Recorded(responses)
    budget = research_sources.XBudget()

    results, _ = research_sources.read_x(
        fetch, {"user_ids": ids}, accounts=accounts, queries=queries, budget=budget, now=_NOW, enabled=True, token=_TOKEN
    )

    assert len(results) == 34
    assert all(result.status == "read" for result in results)
    assert _max_results(fetch, "/users/") == [research_sources.X_TIMELINE_PAGE_SIZE] * 22
    assert _max_results(fetch, "/tweets/search/recent") == [research_sources.X_SEARCH_MAX_RESULTS] * 12
    assert budget.posts == 22 * 5 + 12 * research_sources.X_SEARCH_MAX_RESULTS


def test_subscription_candidates_use_distinct_posts_and_articles(tmp_path):
    notes = private_notes.default_private_notes()
    wi = notes / "2026" / "11"
    wi.mkdir(parents=True)
    one = "https://x.com/Example/status/1"
    two = "https://twitter.com/example/status/2"
    (wi / "20261121-000000-001.md").write_text(f"{one} {one} {two} https://x.com/subscribed/status/10", encoding="utf-8")
    (wi / "20261121-000000-002.md").write_text(f"{one} https://zenn.dev/example/articles/distinct", encoding="utf-8")
    (wi / "20261121-000000-003.md").write_text(
        "---\nweekly_slot: research@2026-11-22\n---\nhttps://x.com/self_quote/status/10", encoding="utf-8"
    )
    root = git_repository.init_repository(
        tmp_path / "work",
        files={
            "AGENTS.md": "https://zenn.dev/example/articles/distinct https://zenn.dev/example/articles/another",
            "README.md": "https://x.com/ignored/status/3",
        },
        commit_message="規範を登録",
    )
    _subscriptions(accounts=["@Subscribed"])

    _, candidates = research_sources.subscription_evidence({"work": {"path": str(root)}})

    assert candidates == [
        {"source": "x", "author": "example", "references": 2, "documents": 2},
        {"source": "zenn", "author": "example", "references": 2, "documents": 2},
    ]


def test_unread_sources_remain_until_read_or_explained(x_settings, monkeypatch):
    del x_settings
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_API", "true")
    _subscriptions(accounts=["poteto"], queries=["claude code hooks"])
    search_id = _post_id(_NOW)
    responses = {
        **_base_responses(),
        f"{research_sources.X_API_BASE}/users/by/username/": (200, b'{"data": {"id": "11"}}'),
        f"{research_sources.X_API_BASE}/users/11/tweets": _timeline(2, newest=105),
        f"{research_sources.X_API_BASE}/tweets/search/recent": _timeline(1, newest=search_id),
    }
    result = research_sources.collect(_SLOT, fetch=_Recorded(responses), now=_NOW)
    unread = research_sources.unread_sources(_SLOT)
    with_items = {source["source"] for source in result["sources"] if source["items"]}
    models = {source["source"] for source in result["model_sources"]} - {"web:model-reputation"}
    assert set(unread) == with_items | models
    assert {"x:account:poteto", "x:search:claude code hooks", "changelog:codex"} <= with_items

    with pytest.raises(ValueError, match="空の情報源"):
        research_sources.mark_unreadable(_SLOT, {"web:topics": " "})
    with pytest.raises(ValueError, match="changelog:opencode"):
        research_sources.mark_unreadable(_SLOT, {"changelog:opencode": "HTTP 500"})
    failed = {"x:account:poteto": "要約の途中で会話が止まった", "changelog:codex": "詳細のリンクがHTTP 404"}
    research_sources.mark_read(_SLOT, tuple(unread))
    research_sources.mark_unreadable(_SLOT, failed)
    assert research_sources.unread_sources(_SLOT) == []
    assert research_sources.commit_positions(_SLOT)
    state = research_sources.load_state()
    assert "x:account:poteto" not in state["positions"]
    assert state["positions"]["x:search:claude code hooks"] == str(search_id)
    assert state["positions"]["changelog:codex"] == (_NOW - datetime.timedelta(days=7)).astimezone().isoformat()
    assert state["positions"]["changelog:claude-code"] == "2.3.0"


class _Response:
    def __init__(self, body: bytes | Exception) -> None:
        self.status = 200
        self.body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def _truncated() -> http.client.IncompleteRead:
    return http.client.IncompleteRead(b"[{", 100)


@pytest.mark.parametrize("truncations", [1, 99])
def test_public_read_retries_truncated_body_and_never_returns_partial_body(monkeypatch, truncations):
    opened: list[str] = []

    def urlopen(request, timeout):
        del timeout
        opened.append(request.full_url)
        return _Response(_truncated() if len(opened) <= truncations else b"[]")

    monkeypatch.setattr(research_sources.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("pytilpack.functools.time.sleep", lambda _seconds: None)
    url = "https://api.github.com/repos/openai/codex/releases"
    if truncations == 1:
        assert research_sources.default_fetch(url, {}) == (200, b"[]")
        assert len(opened) == 2
    else:
        with pytest.raises(http.client.IncompleteRead):
            research_sources.default_fetch(url, {})
        assert 1 < len(opened) < truncations


def test_unrecovered_truncation_fails_only_that_source():
    def truncated(_url):
        raise _truncated()

    responses = {**_base_responses(), "https://api.github.com/repos/anomalyco/opencode/releases": truncated}
    sources = _by_source(research_sources.collect(_SLOT, fetch=_Recorded(responses), now=_NOW))
    assert sources["changelog:opencode"]["status"] == "failed"
    assert "IncompleteRead" in sources["changelog:opencode"]["reason"]
    assert sources["changelog:codex"]["status"] != "failed"
    assert sources["changelog:claude-code"]["status"] != "failed"


def test_paid_x_read_is_not_retried_on_truncation(monkeypatch):
    opened: list[str] = []

    class Opener:
        def open(self, request, timeout):
            del timeout
            opened.append(request.full_url)
            return _Response(_truncated())

    monkeypatch.setattr(research_sources.urllib.request, "build_opener", lambda *_handlers: Opener())
    with pytest.raises(http.client.IncompleteRead):
        research_sources._paid_x_fetch(f"{research_sources.X_API_BASE}/tweets/search/recent", {})
    assert len(opened) == 1
