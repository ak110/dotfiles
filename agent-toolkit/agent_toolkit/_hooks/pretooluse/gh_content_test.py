from pathlib import Path

import pytest

from agent_toolkit._hooks.pretooluse import dispatch, gh_content


@pytest.mark.parametrize(
    ("args", "refused"),
    [
        ('pr create -t QZ --body "$msg"', True),
        ("pr review --body=架空", True),
        ("issue comment 1 --body-file=例.md", True),
        ("release create v1 --notes-file 例.md", True),
        ("api repos/org/repo/issues -f body=Qz", True),
        ("api repos/org/repo/issues -F body=@例.md", True),
        ("api -X GET search/issues -f q=Qz", False),
        ("issue list --search Qz", False),
        ("issue edit --body-file -", False),
        ('issue edit --body "$msg"', False),
        ("issue edit -t x;gh pr review -b架空", True),
        ("-R org/repo release edit v1 --notes Qz", True),
        ("pr create --repo org/hidden -t Qz", False),
        ("api repos/org/hidden/issues -f body=Qz", False),
        ("issue create -t ok", False),
    ],
)
def test_gh_posts(args: str, refused: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "例.md").write_text("first\nQz\n", encoding="utf8")
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("架空", "qz"))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "")
    monkeypatch.setattr(gh_content, "private_repository", lambda repo, _cwd: repo == "org/hidden")
    decision = dispatch._decide_bash_tool({"cwd": str(tmp_path)}, {"command": f"gh {args}"}, "", is_codex=True)
    assert bool(decision.block) == refused
    if refused:
        assert decision.block and ("qz" in decision.block or "架空" in decision.block)


@pytest.mark.parametrize("encoding", ["cp932", "utf-16"])
def test_body_file_in_other_encodings_is_checked(encoding: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "body.md").write_bytes("概要\nホストはQz\n".encode(encoding))
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "")
    reason, _ = gh_content.check_posts("gh issue create -t ok --body-file body.md", str(tmp_path))
    assert reason.startswith("body.md:2:")


def test_missing_terms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh_content, "saved_private_terms", tuple)
    decision = dispatch._decide_bash_tool({"cwd": str(tmp_path)}, {"command": "gh issue create -t abc"}, "", is_codex=True)
    assert not decision.block
    assert any("照合していません" in warning for warning in decision.notices)


@pytest.mark.parametrize(
    ("args", "refused"),
    [
        ("pr create -t Qz -b https://github.com/org/hidden/issues/1", True),
        ("issue comment https://github.com/org/hidden/issues/1 -b Qz", False),
        ("issue -R org/public create -t Qz -b https://github.com/org/hidden/issues/1", True),
        ("issue close 1 --comment Qz", True),
        ("pr reopen 1 -c Qz", True),
        ("pr close 1 -R org/hidden -c Qz", False),
        ("api --input payload.json repos/org/public/issues", True),
        ("api --input payload.json repos/org/hidden/issues", False),
        ("api -XGET --input payload.json repos/org/public/issues", False),
    ],
)
def test_post_argument_roles(args: str, refused: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "payload.json").write_text(r'{"body":"Q\u007a"}', encoding="utf8")
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "")
    monkeypatch.setattr(gh_content, "private_repository", lambda repo, _cwd: repo == "org/hidden")
    assert bool(gh_content.check_posts(f"gh {args}", str(tmp_path))[0]) == refused


@pytest.mark.parametrize(
    "args",
    [
        "pr create -f -R DEST -t Qz",
        "pr create --repo DEST -f -t Qz",
        "pr review -c -R DEST -b Qz",
        "pr review -a -R DEST -b Qz",
        "pr review -r -R DEST -b Qz",
        "pr merge -r -R DEST -b Qz",
        "pr close -c Qz --repo DEST",
        "api -f body=Qz repos/DEST/issues",
    ],
)
@pytest.mark.parametrize(
    ("default", "dest"), [("org/hidden", "org/public"), ("org/public", "org/hidden"), ("", "org/public"), ("", "org/hidden")]
)
def test_option_arity(args: str, default: str, dest: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: default)
    monkeypatch.setattr(gh_content, "private_repository", lambda repo, _cwd: repo == "org/hidden")
    reason, _ = gh_content.check_posts("gh " + args.replace("DEST", dest), str(tmp_path))
    assert bool(reason) == (dest == "org/public")
