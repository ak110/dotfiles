from __future__ import annotations

import pathlib
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import agent_operations, review_breakage
from agent_toolkit._agents_server.launch_requests_continuation import continuation_prompt
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git
from agent_toolkit._testing.launch_requests_support import TaskManager
from agent_toolkit._testing.runner_support import Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_MARK = '<atk-auto source="agents-server" kind="review-breakage">'


def _section(repo: pathlib.Path, base: str, *, shown: str = "") -> str:
    params = {"開始時のHEAD": base, "対象HEAD": git_output(repo, "rev-parse", "HEAD")}
    return review_breakage.section("exec-review.subagent.md", params, str(repo), shown=shown)


def _write(repo: pathlib.Path, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8")
    return commit_all(repo, "変更")


@pytest.mark.parametrize(
    ("path", "before", "after", "expected"),
    [
        (
            "a.py",
            "class A:\n    def run(self): ...\n    def stop(self): ...\n",
            "class A:\n    def run(self): ...\n",
            "A.stop（3行）",
        ),
        ("a.py", "class A:\n    def run(self): ...\n", "", "A（1行）"),
        ("a.ts", "export async function load() {}\n", "async function load() {}\n", "load（1行）"),
        ("a.ts", "const a = 1;\nexport { a as b };\n", "const a = 1;\n", "b（2行）"),
        ("a.rs", "pub(crate) fn inner() {}\npub fn open() {}\n", "fn open() {}\n", "open（2行）"),
        ("A.cs", "public class A\n{\n    public static int Run(int x) => x;\n}\n", "public class A\n{\n}\n", "Run（3行）"),
        (
            "A.cs",
            "public class A\n{\n    public void 残す() {}\n    public void 消す() {}\n}\n",
            "public class A\n{\n    public void 残す() {}\n}\n",
            "消す（4行）",
        ),
        ("php.vim", "function PHPLint()\nendfunction\n", "function! s:Lint()\nendfunction\n", "PHPLint（1行）"),
    ],
)
def test_a_removed_public_definition_is_listed(
    tmp_path: pathlib.Path, path: str, before: str, after: str, expected: str
) -> None:
    repo = init_repository(tmp_path / "repo", files={path: before}, commit_message="初期")
    base = git_output(repo, "rev-parse", "HEAD")
    _write(repo, {path: after})
    [row] = [line for line in _section(repo, base).splitlines() if line.startswith("- ")]
    assert row == f"- 公開の定義 {path}: {expected}"


@pytest.mark.parametrize(
    ("path", "before", "after", "expected"),
    [
        (
            "a_test.py",
            "def test_a():\n    assert f() == 1\n",
            "def test_a():\n    assert f() == 2\n",
            "書き換えた確認 a_test.py: test_a（2行）",
        ),
        (
            "a_test.py",
            "@pytest.mark.parametrize(\n    'x',\n    [1, 2],\n)\ndef test_a(x):\n    f(x)\n",
            "@pytest.mark.parametrize(\n    'x',\n    [1],\n)\ndef test_a(x):\n    f(x)\n",
            "書き換えた確認 a_test.py: test_a（3行）",
        ),
        (
            "a_test.py",
            "def test_a():\n    assert f()\n",
            "def test_b():\n    assert f()\n",
            "消えた試験 a_test.py: test_a（1行）",
        ),
        (
            "a.test.ts",
            "test('開く', () => {\n  expect(f()).toBe(1);\n});\n",
            "test('開く', () => {\n  f();\n});\n",
            "書き換えた確認 a.test.ts: 開く（2行）",
        ),
        (
            "a.rs",
            "fn f() { assert!(true); }\n#[test]\nfn opens() {\n    assert_eq!(1, 1);\n}\n",
            "fn f() {}\n#[test]\nfn opens() {\n    assert_eq!(1, 2);\n}\n",
            "書き換えた確認 a.rs: opens（4行）",
        ),
    ],
)
def test_a_weakened_test_is_listed(tmp_path: pathlib.Path, path: str, before: str, after: str, expected: str) -> None:
    repo = init_repository(tmp_path / "repo", files={path: before}, commit_message="初期")
    base = git_output(repo, "rev-parse", "HEAD")
    _write(repo, {path: after})
    assert [line for line in _section(repo, base).splitlines() if line.startswith("- ")] == [f"- {expected}"]


def test_only_what_really_moved_is_treated_as_moved(tmp_path: pathlib.Path) -> None:
    files = {
        "a.py": "def run(): ...\ndef split(): ...\n",
        "a_test.py": "def test_main():\n    assert f()\n\n\ndef test_x():\n    assert f() == 1\n\n\ndef test_y():\n    assert g()\n",
        "b_test.py": "def test_main():\n    assert g()\n",
    }
    repo = init_repository(tmp_path / "repo", files=files, commit_message="初期")
    base = git_output(repo, "rev-parse", "HEAD")
    _write(
        repo,
        {
            "a.py": "def run(): ...\n",
            "new.py": "def split(): ...\n",
            "a_test.py": "",
            "b_test.py": "def test_main():\n    assert g()\n\n\ndef test_x():\n    assert f() == 2\n",
            "new_test.py": "def test_y():\n    assert g()\n",
        },
    )
    assert [line for line in _section(repo, base).splitlines() if line.startswith("- ")] == [
        "- 公開の定義 a.py: split（2行。new.pyに同じ名前がある）",
        "- 消えた試験 a_test.py: test_main（1行）",
        "- 書き換えた確認 a_test.py: test_x（5行。b_test.pyへ移動）",
    ]


def test_nothing_is_added_for_changes_that_keep_what_existed(tmp_path: pathlib.Path) -> None:
    files = {
        "a.py": "def run(): ...\ndef _inner(): ...\n",
        "a_test.py": "def test_a():\n    assert f() == 1\n",
        "b_test.py": "def test_b():\n    assert f()\n",
        "README.md": "説明\n",
    }
    repo = init_repository(tmp_path / "repo", files=files, commit_message="初期")
    run_git(repo, "branch", "-M", "develop")
    base = git_output(repo, "rev-parse", "HEAD")
    run_git(repo, "checkout", "--quiet", "-b", "lane")
    _write(
        repo,
        {
            "a.py": "def run(x=1): ...\ndef added(): ...\n",
            "a_test.py": "def test_a():\n    if x:\n        assert f() == 1\n\n\ndef test_c():\n    assert g()\n",
            "b_test.py": None,
            "c_test.py": "def test_b():\n    assert f()\n",
            "README.md": None,
        },
    )
    assert not _section(repo, base)
    run_git(repo, "checkout", "--quiet", "develop")
    _write(repo, {"upstream.py": "def gone(): ...\n"})
    _write(repo, {"upstream.py": ""})
    run_git(repo, "checkout", "--quiet", "lane")
    run_git(repo, "merge", "--quiet", "--no-edit", "develop")
    assert not _section(repo, base), "統合先から入った変更を、担当の変更として挙げる"


def test_changes_taken_over_from_a_returned_branch_are_listed(tmp_path: pathlib.Path) -> None:
    files = {"a.py": "def run(): ...\n", "upstream.py": "def gone(): ...\n"}
    repo = init_repository(tmp_path / "repo", files=files, commit_message="初期")
    run_git(repo, "branch", "-M", "develop")
    run_git(repo, "checkout", "--quiet", "-b", "returned")
    _write(repo, {"a.py": ""})
    run_git(repo, "checkout", "--quiet", "develop")
    base = _write(repo, {"b.py": ""})
    run_git(repo, "checkout", "--quiet", "-b", "lane")
    run_git(repo, "merge", "--quiet", "--no-edit", "returned")
    run_git(repo, "checkout", "--quiet", "develop")
    _write(repo, {"upstream.py": ""})
    run_git(repo, "checkout", "--quiet", "lane")
    run_git(repo, "merge", "--quiet", "--no-edit", "develop")
    expected = ["- 公開の定義 a.py: run（1行）"]
    assert [line for line in _section(repo, base).splitlines() if line.startswith("- ")] == expected
    run_git(repo, "checkout", "--quiet", "develop")
    run_git(repo, "merge", "--quiet", "--ff-only", "lane")
    assert expected[0] in _section(repo, base), "統合先に入った後のレビューで、一覧が黙って空になる"


@pytest.mark.asyncio
async def test_the_list_reaches_the_reviewer_at_launch_and_again_when_it_grows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repository(tmp_path / "repo", files={"a.py": "def run(): ...\ndef stop(): ...\n"}, commit_message="初期")
    base = git_output(repo, "rev-parse", "HEAD")
    harmless = _write(repo, {"a.py": "def run(x): ...\ndef stop(): ...\n"})

    async def launch(head: str) -> str:
        manager = TaskManager(start=AsyncMock(return_value={"session_id": "r", "status": "running", "label": "r"}))
        manager_conversation.use(monkeypatch, manager)
        params = {"レビュー基準": "WI", "WI記録": "記録なし", "開始時のHEAD": base, "対象HEAD": head}
        await agent_operations.start(str(repo), subagent_md_path="exec-review", extra_params=params)
        manager.start.assert_awaited_once()
        return manager.start.await_args.args[1]

    assert _MARK not in await launch(harmless)
    launched = await launch(_write(repo, {"a.py": "def run(x): ...\n"}))
    assert _MARK in launched and "- 公開の定義 a.py: stop（2行）" in launched

    def again(number: str) -> str:
        params = {"round": number, "対象HEAD": git_output(repo, "rev-parse", "HEAD")}
        return continuation_prompt(
            launched, instruction="再レビューせよ", extra_params=params, supplement="補足の文", cwd=str(repo)
        )

    same = again("2")
    assert "補足の文" in same and "起動時の一覧から増えていない" in same and "stop" not in same
    _write(repo, {"a.py": ""})
    assert "- 公開の定義 a.py: run（1行）、stop（2行）" in again("3")


def test_a_failure_to_read_the_change_is_told_to_the_reviewer(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path / "repo", commit_message="初期")
    assert "抽出できなかった" in _section(repo, "f" * 40)


@pytest.mark.asyncio
async def test_runner_delivers_each_review_list_once(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repository(caller / "repo", files={"a.py": "def run(): ...\ndef stop(): ...\n"}, commit_message="初期")
    base = git_output(repo, "rev-parse", "HEAD")
    first = _write(repo, {"a.py": "def run(): ...\n"})
    params = {"レビュー基準": "WI", "WI記録": "記録なし", "開始時のHEAD": base, "対象HEAD": first}
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(str(repo), subagent_md_path="exec-review", extra_params=params)
        agent = started["session_id"]
        await ended(agent)

        async def again(number: str, head: str, supplement: str | None = None) -> str:
            await agent_operations.send_message(
                agent, supplement, instruction="再レビューせよ", extra_params={"round": number, "対象HEAD": head}
            )
            await ended(agent)
            body = place.prompts[-1]
            assert f"round: {number}" in body and f"対象HEAD: {head}" in body
            assert body.count("補足の文") == int(supplement is not None)
            return body

        same = await again("2", first, "補足の文")
        assert same.count(_MARK) == same.count("起動時の一覧から増えていない") == 1
        changed = await again("3", _write(repo, {"a.py": ""}))
        assert changed.count(_MARK) == changed.count("- 公開の定義 a.py: run（1行）、stop（2行）") == 1
        assert _MARK not in await again("4", base, "補足の文")
