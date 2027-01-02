import html
import pathlib
import re
import typing

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi as wi_uwi
from agent_toolkit._testing.serve_support import _write_detail_entry, _write_repo_entry


def test_operations_reads_local_entries_and_detail_without_pull(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir(parents=True)
    entry = inbox / "entry.md"
    entry.write_text(
        "---\ntype: awi\ntarget_repo: example/repo\nsource: test\n---\n\n要約本文\n",
        encoding="utf-8",
    )

    def unexpected(*_args: object, **_kwargs: object) -> typing.NoReturn:
        raise AssertionError("読取り処理がGit同期を開始しました")

    monkeypatch.setattr(_wi_sync, "repo_lock", unexpected)
    monkeypatch.setattr(_wi_sync, "pull", unexpected)
    operations = wi_operations.Operations(tmp_path)
    result, warnings = operations.entries_with_warnings({})
    assert not warnings
    assert result[0] | {
        "updated_at": result[0]["updated_at"],
    } == {
        "kind": "awi",
        "state": "inbox",
        "filename": "entry.md",
        "answered": None,
        "report": False,
        "awaiting_observation": False,
        "blocked": False,
        "blocked_reason": None,
        "ready": True,
        "division": None,
        "waiting_for_answer": False,
        "startable_together": False,
        "cooldown_until": None,
        "plan": False,
        "merge_branch": None,
        "merge_pending": False,
        "target_repo": "example/repo",
        "source": "test",
        "summary": "要約本文",
        "owner": None,
        "updated_at": result[0]["updated_at"],
    }
    detail = operations.detail("inbox", "entry.md")
    content = detail["content"]
    assert isinstance(content, str)
    assert content.endswith("要約本文\n")


def test_detail_renders_frontmatter_as_table(tmp_path: pathlib.Path) -> None:
    _write_detail_entry(
        tmp_path,
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\n"
        "plan_file: /tmp/plan.md\ndepends_on:\n  - predecessor.md\n---\n\n本文です。\n",
    )
    rendered = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")["content_html"]
    assert "<table" in rendered
    assert "target_repo" in rendered
    assert "plan_file" in rendered
    assert "predecessor.md" in rendered
    assert "<hr" not in rendered
    assert "<h2" not in rendered
    assert "<p>本文です。</p>" in rendered


def test_saved_question_shows_grounds_after_choices_and_hides_its_review(tmp_path: pathlib.Path) -> None:
    marker = (
        '<!-- atk-uwi-post {"id":"%s","author":"agent","kind":"question","at":"2026-12-20T10:00:00+09:00","question":"%s",'
        '"choices":[{"label":"更新済み","description":"移行へ進みます。"},{"label":"未更新","description":"手順を案内します。"}],'
        '"reason":"[出所: なし] 接続できるのはユーザーだけです。","verification":"%s"} -->'
    )
    answer = '<!-- atk-uwi-post {"id":"u1","author":"user","kind":"answer","at":"2026-12-20T11:00:00+09:00"} -->'
    content = (
        "---\ntype: uwi\nstate: inbox\nnote: 残す値\nquestion_review: 点検の記録\n"
        "permission_request: 操作の記録\noperation_approval: 照合値\n"
        "operation_approval_last_use: 利用記録\nlegacy_operation_approval: 旧承認\n---\n\n# 更新済みですか？\n\n"
        + marker % ("a1", "更新済みですか？", "`atk --version`を実行します。")
        + f"\n\n背景の説明。\n\n{answer}\n\n未更新\n\n"
        + marker % ("a2", "今は更新済みですか？", "不要（選好のため）")
        + "\n\n案内の後の説明。\n\n<!-- atk-uwi-thread-end -->\n"
    )
    _write_detail_entry(tmp_path, content)
    detail = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")
    rendered = detail["content_html"]
    before, past, latest = rendered.split("今は更新済みですか？")
    assert before.endswith("<h1>")
    order = ["背景の説明。", "手順を案内します。", "尋ねる理由: </span>接続できるのは", "確かめ方:", "atk --version"]
    assert [past.count(text) for text in order] == [1] * len(order)
    assert sorted(order, key=past.index) == order
    assert latest.index("案内の後の説明。") < latest.index("手順を案内します。") < latest.index("尋ねる理由: ")
    assert "確かめ方" not in latest
    assert "残す値" in rendered and not any(value in rendered for value in ("点検の記録", "操作の記録", "照合値"))
    assert [entry["key"]["value"] for entry in detail["frontmatter_entries"]] == ["type", "state", "note"]
    assert detail["content"] == content


def test_detail_escapes_frontmatter_values(tmp_path: pathlib.Path) -> None:
    _write_detail_entry(tmp_path, '---\ntype: awi\nnote: "<script>alert(1)</script>"\n---\n\n本文\n')
    rendered = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")["content_html"]
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


@pytest.mark.parametrize("question_type", ["post-approval", "free-form", "choice"])
@pytest.mark.parametrize("answer", ["", "問題がある\n是正内容を確認してください。"])
def test_uwi_preview_hides_answer_separator_and_preserves_raw_content(
    tmp_path: pathlib.Path, question_type: str, answer: str
) -> None:
    content = (
        f"---\ntype: uwi\nquestion_type: {question_type}\nchoices: [選択肢]\n---\n\n"
        "## 質問\n\n質問本文\n\n<!-- 一般のコメント -->\n\n<script>alert(1)</script>\n\n"
        f"## 回答\n\n{wi_uwi.ANSWER_MARKER}\n{answer}\n"
    )
    _write_detail_entry(tmp_path, content)
    detail = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")
    assert detail["content"] == content
    assert detail["answer"] == (answer or None)
    for key in ("content_html", "body_html"):
        rendered = detail[key]
        assert "ユーザーはこの行以降に回答を追記する" not in rendered
        assert "質問本文" in rendered
        assert html.escape("<!-- 一般のコメント -->") in rendered
        assert "<script>" not in rendered
        assert "&lt;script&gt;" in rendered
        if answer:
            assert re.sub(r"<br ?/?>", "", rendered).count(answer) == 1
            assert len(re.findall(r"<br ?/?>", rendered)) == answer.count("\n")


@pytest.mark.parametrize("kind", ["uwi", "awi"])
def test_preview_preserves_marker_examples_before_answer_separator(tmp_path: pathlib.Path, kind: str) -> None:
    marker = wi_uwi.ANSWER_MARKER
    content = f"---\ntype: {kind}\n---\n\n`{marker}`\n\n```markdown\n{marker}\n```\n\n## 回答\n\n{marker}\n"
    _write_detail_entry(tmp_path, content)
    detail = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")
    assert detail["content"] == content
    for key in ("content_html", "body_html"):
        rendered = detail[key]
        assert rendered.count(html.escape(marker)) == (2 if kind == "uwi" else 3)
        assert "<code>" in rendered
        assert '<code class="language-markdown">' in rendered


def test_detail_with_empty_frontmatter_renders_body_only(tmp_path: pathlib.Path) -> None:
    _write_detail_entry(tmp_path, "---\n---\n\n本文\n")
    rendered = wi_operations.Operations(tmp_path).detail("inbox", "entry.md")["content_html"]
    assert '<table class="frontmatter">' not in rendered

    assert "<hr" not in rendered
    assert "<p>本文</p>" in rendered


def test_operations_sort_entries_by_filename_across_states_and_render_markdown(tmp_path: pathlib.Path) -> None:
    inbox = tmp_path / "inbox"
    processing = tmp_path / "processing"
    inbox.mkdir()
    processing.mkdir()
    (inbox / "z-last.md").write_text(
        "---\ntype: awi\ntarget_repo: example/repo\n---\n\n本文\n",
        encoding="utf-8",
    )
    (processing / "a-first.md").write_text(
        "---\ntype: awi\ntarget_repo: example/repo\n---\n\n"
        "# 見出し\n\n- 項目\n\n```python\nprint('x')\n```\n\n<script>alert(1)</script>\n",
        encoding="utf-8",
    )

    operations = wi_operations.Operations(tmp_path)
    entries, warnings = operations.entries_with_warnings({"status": "active"})
    assert not warnings
    assert [item["filename"] for item in entries] == ["z-last.md", "a-first.md"]
    detail = operations.detail("processing", "a-first.md")
    rendered = detail["content_html"]
    assert "<h1>見出し</h1>" in rendered
    assert "<li>項目</li>" in rendered
    assert '<code class="language-python">' in rendered
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


def test_operations_parses_each_scanned_entry_once_before_query_filter(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir(parents=True)
    for filename, body in (("match.md", "検索対象"), ("other.md", "別の本文")):
        (inbox / filename).write_text(
            f"---\ntype: awi\ntarget_repo: example/repo\n---\n\n{body}\n",
            encoding="utf-8",
        )
    original_parse = wi_frontmatter.parse_frontmatter
    parse_calls = 0

    def counting_parse(text: str) -> tuple[dict[str, typing.Any], str] | None:
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(text)

    monkeypatch.setattr(wi_frontmatter, "parse_frontmatter", counting_parse)

    result, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"q": "検索対象"})

    assert not warnings
    assert [item["filename"] for item in result] == ["match.md"]
    assert parse_calls == 2


@pytest.mark.asyncio
async def test_api_repos_returns_target_repos(tmp_path: pathlib.Path) -> None:
    _write_repo_entry(tmp_path, "inbox", "a.md", "github.com/x/alpha")
    _write_repo_entry(tmp_path, "adopted", "b.md", "github.com/x/adopted")
    current_state = state.ServeState(tmp_path)
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), current_state)
    response = await app.test_client().get("/api/repos")
    assert response.status_code == 200
    assert await response.get_json() == {"repos": ["github.com/x/alpha"]}
    adopted_response = await app.test_client().get("/api/repos?status=adopted")
    assert adopted_response.status_code == 200
    assert await adopted_response.get_json() == {"repos": ["github.com/x/adopted"]}
    invalid_response = await app.test_client().get("/api/repos?status=unknown")
    assert invalid_response.status_code == 400


@pytest.mark.asyncio
async def test_api_entries_exposes_only_changed_awi_priorities(tmp_path: pathlib.Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    examples = {
        "plain.md": "type: awi",
        "false.md": "type: awi\nwhen_idle: false",
        "retired.md": "type: awi\npriority: urgent",
        "legacy.md": "type: awi\nwhen_idle: true",
        "high.md": "type: awi\npriority: high",
        "question.md": "type: uwi\npriority: high",
    }
    for filename, metadata in examples.items():
        (inbox / filename).write_text(
            f"---\nstate: inbox\ntarget_repo: github.com/example/repo\n{metadata}\n---\n\n本文\n",
            encoding="utf-8",
        )
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    response = await client.get("/api/entries?type=all&status=active&answered=all")
    assert response.status_code == 200
    listing = await response.get_json()
    assert {row["filename"] for row in listing["entries"]} == set(examples)
    expected = {"legacy.md": "low", "high.md": "high"}
    assert {row["filename"]: row["priority"] for row in listing["entries"] if "priority" in row} == expected
    for filename in examples:
        response = await client.get(f"/api/entries/inbox/{filename}")
        assert response.status_code == 200
        detail = (await response.get_json())["entry"]
        assert detail.get("priority") == expected.get(filename)
