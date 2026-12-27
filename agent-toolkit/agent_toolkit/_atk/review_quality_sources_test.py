import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit._atk import review_quality_sources as sources
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._common import review_quality
from agent_toolkit._testing import git_repository as git

leaf_git_commands = git.leaf_git_commands
_COMMENT = "20261210-100000-001.md"
_ANSWER = "20261210-100001-001.md"
_REPORT = "20261210-100002-001"


@pytest.mark.usefixtures("leaf_git_commands")
def test_first_candidates_skip_commits_before_since(tmp_path: pathlib.Path) -> None:
    old = "2026-11-30T23:59:59+00:00"
    notes = git.init_repository(
        tmp_path / "notes",
        files={
            f"2026/12/{_COMMENT}": "# Fix\n\n## ユーザーコメント\n\n古い指摘。\n",
            f"2026/12/{_ANSWER}": "# Question\n",
        },
        commit_message="WI",
        env={**os.environ, "GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old},
    )
    (notes / "2026" / "12" / _ANSWER).write_text("# Question\n\n## 回答\n\n新しい回答。\n", encoding="utf-8")
    boundary = "2026-12-01T00:00:00+00:00"
    git.commit_all(notes, "answered", env={**os.environ, "GIT_AUTHOR_DATE": boundary, "GIT_COMMITTER_DATE": boundary})
    output = sources.candidates(notes, [], [], "2026-12-01T00:00:00.500000+00:00")
    assert output["gaps"] == []
    (row,) = output["candidates"]
    assert row["kind"] == "uwi-answer"
    assert row["text"] == "新しい回答。"


@pytest.mark.usefixtures("leaf_git_commands")
def test_candidates_include_removed_comment_late_answer_and_new_conversation(tmp_path: pathlib.Path) -> None:
    notes = git.init_repository(
        tmp_path / "notes",
        files={f"2026/12/{_COMMENT}": "# Fix\n", f"2026/12/{_ANSWER}": "# Question\n"},
        commit_message="WI",
    )
    previous = git.git_output(notes, "rev-parse", "HEAD")
    comment = notes / "2026" / "12" / _COMMENT
    comment.write_text("# Fix\n\n## ユーザーコメント\n\n動かない。\n", encoding="utf-8")
    git.commit_all(notes, "comment received")
    comment.write_text("# Fix\n\n## ユーザーコメント\n\n動かない。\n\nさらに別の指摘。\n", encoding="utf-8")
    git.commit_all(notes, "second comment received")
    comment.write_text("# Fix\n\n## ユーザー発言の逐語引用\n\n> 動かない。\n", encoding="utf-8")
    git.commit_all(notes, "comment moved")
    (notes / "2026" / "12" / _ANSWER).write_text("# Question\n\n## 回答\n\n別の不良がある。\n", encoding="utf-8")
    git.commit_all(notes, "answered")
    scope = tmp_path / "prepared"
    bundle = scope / "bundle"
    bundle.mkdir(parents=True)
    event = {
        "candidate_kind": "user-intervention",
        "locators": [{"record": "codex:source", "line": 54}],
        "text": "指摘\u2028本文",
    }
    (bundle / "review-index.jsonl").write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    for name, rows in (
        (
            "timeline",
            [
                {"kind": "assistant", "phase": "commentary", "line": 55, "text": "処置は残っている。"},
                {"kind": "assistant", "phase": "final", "line": 56, "text": "途中結果\u2029まだ解消していない。"},
                {"kind": "assistant", "phase": "final", "line": 58, "text": "すべて完了しました。経過…[省略]"},
            ],
        ),
        (
            "conversation",
            [
                {
                    "kind": "utterance",
                    "role": "assistant",
                    "line": 58,
                    "text": "すべて完了しました。" + "経過" * 3000 + "末尾の結論",
                },
                {
                    "kind": "tool-call",
                    "line": 57,
                    "tool": "AskUserQuestion",
                    "call_id": "unanswered",
                    "text": json.dumps(
                        {"questions": [{"question": "続けるか"}, {"question": "公開するか"}]}, ensure_ascii=False
                    ),
                },
                {
                    "kind": "tool-call",
                    "line": 60,
                    "tool": "ask_question",
                    "call_id": "unknown-shape",
                    "text": '{"prompt": "形の違う問い"}',
                },
                {"kind": "utterance", "role": "assistant", "line": 59, "text": "入力\u0085ブランチを指定してください。"},
            ],
        ),
    ):
        (bundle / f"{name}.jsonl").write_text(
            "".join(json.dumps({**row, "record": "codex:source"}, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
        )
    target = {"session_id": "source", "candidates_path": str(scope / "candidates.md")}
    old = review_quality.QualityBatch(id="old", notes_revision=previous, observations=(), decisions=())
    output = sources.candidates(notes, [target], [old], "2026-12-01T00:00:00+00:00")
    assert {row["kind"] for row in output["candidates"]} == {
        "user-intervention",
        "awi-comment",
        "uwi-answer",
        "completion-review",
        "question-sent",
    }
    completions = [row for row in output["candidates"] if row["kind"] == "completion-review"]
    assert {(row["location"]["line"], row["mentions_unfinished"]) for row in completions} == {(56, True), (58, False)}
    completion_texts = {row["location"]["line"]: row["text"] for row in completions}
    assert completion_texts[56] == "途中結果\u2029まだ解消していない。"
    assert completion_texts[58].startswith("すべて完了しました。") and completion_texts[58].endswith("末尾の結論")
    assert "中略" in completion_texts[58] and len(completion_texts[58]) < 4100
    questions = {row["location"]["line"]: row["text"] for row in output["candidates"] if row["kind"] == "question-sent"}
    assert questions == {
        57: "続けるか\n\n公開するか",
        59: "入力\u0085ブランチを指定してください。",
        60: '{"prompt": "形の違う問い"}',
    }
    assert {row["text"] for row in output["candidates"] if row["kind"] == "awi-comment"} == {
        "動かない。",
        "さらに別の指摘。",
    }
    assert output["gaps"] == []
    first = sources.candidates(notes, [target], [], "2026-12-01T00:00:00+00:00")
    assert first["previous_notes_revision"] is None
    assert first["gaps"] == [], "初回の観測開始より前の未観測は、現在の観測期間内の欠測にしない"
    when = datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)
    assessment = review_quality.Decision(
        id="one",
        at=when,
        observed_at=when,
        status="confirmed",
        axes=("user-defect",),
        evidence=tuple(row["id"] for row in output["candidates"]),
        references=("codex:source:54",),
    )
    observation = review_quality.Observation(
        id="window",
        since=when,
        until=when + datetime.timedelta(days=1),
        channels=dict.fromkeys(review_quality.CHANNELS, False),
        checkpoints={},
    )
    report = review_quality.QualityBatch(
        id="report", notes_revision=output["notes_revision"], observations=(observation,), decisions=(assessment,)
    )
    (notes / "2026" / "12" / f"{_REPORT}.md").write_text(
        "---\nsource: run-skill\nrun_skill_report: true\nrun_skill_run_id: report\n"
        "scope: agent-toolkit:review-session batch\n---\n\n# report\n",
        encoding="utf-8",
    )
    path = notes / "attachments" / _REPORT / sources.ATTACHMENT
    path.parent.mkdir(parents=True)
    path.write_text(report.model_dump_json(), encoding="utf-8")
    git.commit_all(notes, "saved quality report")
    saved = sources.reports(notes)
    assert saved == [report]
    assert sources.committed_report(notes, report.id, report.notes_revision)
    assert not sources.committed_report(notes, report.id, previous)
    repeated = sources.candidates(notes, [target], saved, "2026-12-01T00:00:00+00:00")
    assert repeated["candidates"] == []
    comment.unlink()
    (notes / "2026" / "12" / _ANSWER).unlink()
    (bundle / "review-index.jsonl").unlink()
    git.commit_all(notes, "source files no longer available")
    assert sources.reports(notes) == [report]
    assert (
        review_quality.summarize(sources.reports(notes), when, when + datetime.timedelta(days=1))["observed"]["user-defect"]
        == 1
    )


@pytest.mark.usefixtures("leaf_git_commands")
def test_thread_answers_are_identified_by_post_not_body(tmp_path: pathlib.Path) -> None:
    thread = uwi_thread.new_report_thread("# 報告: 試験\n\n## 回答\n\n担当の発言")
    thread = thread.with_posts((*thread.posts, uwi_thread.user_post("前回")))
    path = f"2026/12/{_ANSWER}"
    notes = git.init_repository(tmp_path / "notes", files={path: thread.render()}, commit_message="thread")
    previous = git.git_output(notes, "rev-parse", "HEAD")
    old = review_quality.QualityBatch(id="old", notes_revision=previous, observations=(), decisions=())
    draft = thread.with_posts((*thread.posts, uwi_thread.user_post("訂正前")))
    (notes / path).write_text(draft.render(), encoding="utf-8")
    git.commit_all(notes, "first reply")
    answers = (uwi_thread.user_post("同じ"), uwi_thread.user_post("同じ"))
    final = thread.with_posts((*thread.posts, *answers))
    (notes / path).write_text(final.render(), encoding="utf-8")
    git.commit_all(notes, "replace and reply")
    output = sources.candidates(notes, [], [old], "2026-12-01T00:00:00+00:00")
    assert output["gaps"] == []
    assert [(row["kind"], row["text"]) for row in output["candidates"] if row["kind"] == "uwi-answer"] == [
        ("uwi-answer", "同じ")
    ] * 2
    assert {row["evidence"].split("#")[-1] for row in output["candidates"] if row["kind"] == "uwi-answer"} == {
        post.id for post in answers
    }


@pytest.mark.usefixtures("leaf_git_commands")
def test_adoption_window_ignores_checks_and_other_types(tmp_path: pathlib.Path) -> None:
    start = datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)
    end = start + datetime.timedelta(days=1)
    files = {}
    for number, (kind, at, extra) in enumerate(
        (
            ("awi", start, "kind: bug"),
            ("awi", end, ""),
            ("awi", start, "observes: x.md"),
            ("uwi", start, ""),
        ),
        1,
    ):
        files[f"2026/12/20261210-100000-{number:03}.md"] = (
            f"---\ntarget_repo: github.com/example/repo\ntype: {kind}\nstate: adopted\n"
            f"adopted_at: '{at.isoformat()}'\n{extra}\n---\n# 修正\n"
        )
    notes = git.init_repository(tmp_path / "notes", files=files, commit_message="adoptions")
    assert sources.adoptions(notes, start, end) == {_COMMENT}
    output = sources.candidates(notes, [], [], "2000-01-01T00:00:00+00:00")
    assert [(row["kind"], row["wi"]) for row in output["candidates"] if row["kind"] == "corrective-awi"] == [
        ("corrective-awi", _COMMENT)
    ]


@pytest.mark.usefixtures("leaf_git_commands")
def test_malformed_thread_does_not_hide_other_candidates(tmp_path: pathlib.Path) -> None:
    notes = git.init_repository(
        tmp_path / "notes",
        files={
            f"2026/12/{_ANSWER}": "# Broken\n\n<!-- atk-uwi-post invalid -->\n",
            f"2026/12/{_COMMENT}": "# Fix\n\n## ユーザーコメント\n\n指摘\n",
        },
        commit_message="broken thread",
    )
    output = sources.candidates(notes, [], [], "2000-01-01T00:00:00+00:00")
    assert _ANSWER in output["gaps"][0]
    assert [row["kind"] for row in output["candidates"]] == ["awi-comment"]


@pytest.mark.usefixtures("leaf_git_commands")
def test_merge_compares_replies_with_all_parents(tmp_path: pathlib.Path) -> None:
    thread = uwi_thread.new_report_thread("# 報告: 試験")
    path = f"2026/12/{_ANSWER}"
    notes = git.init_repository(tmp_path / "notes", files={path: thread.render()}, commit_message="thread")
    base = git.git_output(notes, "rev-parse", "HEAD")
    posts = [uwi_thread.user_post("同じ") for _ in range(3)]
    trees = []
    for group in (posts[:1], posts[1:2], posts):
        (notes / path).write_text(thread.with_posts((*thread.posts, *group)).render(), encoding="utf-8")
        git.commit_all(notes, "replies")
        trees.append(git.git_output(notes, "rev-parse", "HEAD^{tree}"))
    parents = [git.git_output(notes, "commit-tree", tree, "-p", base, "-m", "branch") for tree in trees[:2]]
    head = git.git_output(notes, "commit-tree", trees[2], "-p", parents[0], "-p", parents[1], "-m", "merge")
    for parent, post in zip(parents, posts[:2], strict=True):
        gaps: list[str] = []
        items = list(sources._wi_entries(notes, head, parent, "", gaps))
        assert not gaps
        assert sorted(item["evidence"].split("#")[-1] for item in items) == sorted(p.id for p in posts if p.id != post.id)


@pytest.mark.usefixtures("leaf_git_commands")
def test_wi_entries_git_invocations_do_not_scale_with_commit_count(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = git.init_repository(tmp_path / "notes", files={"README.md": "init\n"}, commit_message="init")
    previous = git.git_output(notes, "rev-parse", "HEAD")

    def count_calls(commit_count: int) -> int:
        for idx in range(commit_count):
            wi_name = f"20261227-1000{idx:02d}-001.md"
            path = notes / "2026" / "12" / wi_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f"---\ntype: awi\nkind: bug\nsource: process-loop\n---\n# Bug {idx}\n",
                encoding="utf-8",
            )
            git.commit_all(notes, f"add {wi_name}")
        head = git.git_output(notes, "rev-parse", "HEAD")
        real_run = sources.git.run
        calls = 0

        def counting_run(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_run(*args, **kwargs)

        monkeypatch.setattr(sources.git, "run", counting_run)
        try:
            gaps: list[str] = []
            items = list(sources._wi_entries(notes, head, previous, "", gaps))
            assert not gaps
            assert len(items) == commit_count
            return calls
        finally:
            monkeypatch.setattr(sources.git, "run", real_run)

    small_calls = count_calls(3)
    large_calls = count_calls(20)
    assert small_calls <= 2
    assert large_calls == small_calls


@pytest.mark.usefixtures("leaf_git_commands")
def test_corrective_awi_filters_non_corrective_sources_and_saved_unknowns(tmp_path: pathlib.Path) -> None:
    files = {
        "2026/12/20261227-100001-001.md": "---\ntype: awi\nkind: bug\nsource: process-loop\n---\n# Real bug\n",
        "2026/12/20261227-100002-001.md": "---\ntype: awi\nkind: bug\nsource: surplus-improvement\n---\n# Surplus\n",
        "2026/12/20261227-100003-001.md": "---\ntype: awi\nkind: bug\nsource: session-review\n---\n# Review\n",
        "2026/12/20261227-100004-001.md": "---\ntype: awi\nkind: bug\nobserves: 20261227-100001-001.md\n---\n# Obs\n",
        "2026/12/20261227-100005-001.md": "---\ntype: awi\nkind: bug\nsource: implement\nmerge_branch: feat/x\n---\n# Bundle\n",
    }
    notes = git.init_repository(tmp_path / "notes", files=files, commit_message="add bug awis")
    output = sources.candidates(notes, [], [], "2026-12-26T00:00:00+00:00")
    assert [(row["kind"], row["wi"]) for row in output["candidates"] if row["kind"] == "corrective-awi"] == [
        ("corrective-awi", "20261227-100001-001.md")
    ]
    assert len(output["candidates"]) == 1
    assert output["filtered_out"] == {
        "corrective-awi:source:session-review": 1,
        "corrective-awi:source:surplus-improvement": 1,
    }

    now = datetime.datetime(2026, 12, 27, 12, 0, tzinfo=datetime.UTC)
    old_time = datetime.datetime(2026, 12, 20, 12, 0, tzinfo=datetime.UTC)
    saved_batch = review_quality.QualityBatch(
        id="prev",
        notes_revision=output["notes_revision"],
        observations=(),
        decisions=(
            review_quality.Decision(
                id="unk-surplus",
                at=now,
                observed_at=now,
                status="unknown",
                evidence=("e1",),
                references=("private-notes:rev:2026/12/20261227-100002-001.md",),
            ),
            review_quality.Decision(
                id="unk-real",
                at=now,
                observed_at=now,
                status="unknown",
                evidence=("e2",),
                references=("private-notes:rev:2026/12/20261227-100001-001.md",),
            ),
            review_quality.Decision(
                id="unk-old",
                at=old_time,
                observed_at=old_time,
                status="unknown",
                evidence=("e3",),
                references=("private-notes:rev:2026/12/20261227-100001-001.md",),
            ),
        ),
    )
    filtered_batches, filtered_unknowns = sources.filter_saved_batches(
        notes, [saved_batch], since=datetime.datetime(2026, 12, 26, tzinfo=datetime.UTC), until=now
    )
    assert filtered_unknowns == {"corrective-awi:source:surplus-improvement": 1}
    summary = review_quality.summarize(
        filtered_batches,
        datetime.datetime(2026, 12, 26, tzinfo=datetime.UTC),
        now,
        cohort={"20261227-100001-001.md"},
        filtered_unknowns=filtered_unknowns,
    )
    assert summary["incomplete_rate_unknown"] == 1
    next_cand = sources.candidates(notes, [], [saved_batch], "2026-12-26T00:00:00+00:00")
    assert [row["id"] for row in next_cand["pending"]] == ["unk-real"]
    assert next_cand["carried_over_unknown"] == 1
