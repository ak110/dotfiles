import json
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


@pytest.mark.parametrize(("tool", "post"), [("Bash", "gh"), ("PowerShell", "GH.EXE")])
@pytest.mark.parametrize("chain", ["", "; echo ok", " | cat"])
@pytest.mark.parametrize("output_file", ["", " > output"])
def test_private_term_recovery(
    tool: str, post: str, chain: str, output_file: str, public_post: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command = f"{post} issue create -t Qz -b ok{chain}{output_file}"
    payload = {"cwd": str(public_post), "tool_name": tool, "tool_input": {"command": command}}
    assert dispatch.main(json.dumps(payload)) == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    reason = output["permissionDecisionReason"]
    assert "-t" in reason and "'qz'" in reason and "一般的な表現" in reason
    assert "終了を待つ" not in reason and reason.count("全体が実行されていない") == 1
    assert ("前段" in reason) == ("連結" in reason) == bool(chain)
    assert ("ファイルの作成" in reason) == bool(output_file)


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
        ("issue create -t Qz --body --help", True),
        ("pr create -t Qz -b -h", True),
        ("pr edit 1 --add-label --help -b Qz", True),
        ("repo edit org/public -h https://example.org -d Qz", True),
        ("release create -n Qz -- --help", True),
        ("pr create --help; gh pr comment 1 -b Qz", True),
        ("issue comment https://github.com/org/hidden/issues/1 -b Qz", False),
        ("issue edit --type Bug --attach a.png https://github.com/org/hidden/issues/1 -b Qz", False),
        ("pr edit -m next --attach a.png https://github.com/org/hidden/pull/1 -b Qz", False),
        ("issue edit --add-blocking https://github.com/org/hidden/issues/2 https://github.com/org/public/issues/1 -b Qz", True),
        ("issue edit --add-label bug https://github.com/org/hidden/issues/1 --body Qz", False),
        ("pr edit --remove-project docs --add-reviewer alice https://github.com/org/hidden/pull/1 -b Qz", False),
        ("pr edit --remove-label bug https://github.com/org/public/pull/1 -b Qz", True),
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


@pytest.fixture(name="public_post")
def _public_post(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "ok.md").write_text("ok\n", encoding="utf8")
    (tmp_path / "bad.md").write_text("Qz\n", encoding="utf8")
    monkeypatch.setattr(gh_content, "saved_private_terms", lambda: ("qz",))
    monkeypatch.setattr(gh_content, "default_repo", lambda _cwd: "org/public")
    monkeypatch.setattr(gh_content, "private_repository", lambda repo, _cwd: repo == "org/hidden")
    return tmp_path


@pytest.mark.parametrize(
    "command",
    [
        'd=ROOT; gh pr create --title "$(head -1 $d/ok.md)" --body-file $d/NAME.md',
        'gh pr create -t t --body "$(cat NAME.md)"',
        'u=$(gh pr create -t t --body "$(cat NAME.md)")',
        "cat NAME.md | gh pr create -t t -F -",
        "gh pr create -t t -F - <<'E'\nNAME\nE",
        "gh pr create -t t --body \"$(cat <<'E'\nNAME\nE\n)\"",
        "cat > new.md <<'E'\nNAME\nE\ngh pr create -t t -F new.md",
        'B=NAME; gh issue comment 1 -b "$B"',
        "tail -n +1 NAME.md > part.md; gh pr create -t t -F part.md",
        "gh gist create NAME.md",
        "gh repo edit org/public --description NAME",
        "gh label create NAME",
        "gh gist edit 1 -a NAME.md",
        "gh gist edit 1 -f x NAME.md",
        "gh gist edit 1 -d NAME",
        "cat NAME.md >> ok.md; gh pr create -t t -F ok.md",
        "echo NAME >> new.md; gh pr create -t t -F new.md",
        "echo NAME > new.md; echo ok >> new.md; gh pr create -t t -F new.md",
        "{ cat NAME.md; echo ok; } > new.md; gh pr create -t t -F new.md",
        "{ cat NAME.md; echo ok; } | gh pr create -t t -F -",
        "tee ok.md <<'E'\nNAME\nE\ngh pr create -t t -F ok.md",
        'gh pr create -t t -b "$(cd . && cat ok.md; cat NAME.md | head -5)"',
        'gh pr create -t t -b "$(cat <<E\n$(cat NAME.md)\nE\n)"',
        "gh pr create -t t -F <(cat NAME.md)",
        "gh api graphql -f query='mutation{a}' -f body=NAME",
        "f() { gh pr create -t t -b NAME; }; f",
        "f() { gh pr create -t t -F -; }; f <<'E'\nNAME\nE",
        "f() { gh pr create -t t -b NAME; }; u=$(f)",
        "bash <<'E'\ngh pr comment 1 -b NAME\nE",
        "exec gh pr comment 1 -b NAME",
    ],
)
def test_common_post_forms_are_read(command: str, public_post: Path) -> None:
    command = command.replace("ROOT", str(public_post))
    refusal, _ = gh_content.check_posts(command.replace("NAME.md", "bad.md").replace("NAME", "Qz"), str(public_post))
    assert "'qz'" in refusal
    assert gh_content.check_posts(command.replace("NAME.md", "ok.md").replace("NAME", "ok"), str(public_post)) == ("", None)


@pytest.mark.parametrize(
    "command",
    [
        "cat ok.md >> bad.md; gh pr create -t t -F bad.md",
        "cat >> bad.md <<'E'\nok\nE\ngh pr create -t t -F bad.md",
        "cat ok.md | tee -a bad.md; gh pr create -t t -F bad.md",
        'gh api graphql -f query="$(cat bad.md)"',
        'gh api graphql -f query="$Q" -f body=Qz',
        "gh pr create -t t -F - <<E\nQz $B\nE",
        "cat ok.md | tee --append bad.md; gh pr create -t t -F bad.md",
        "cat ok.md | tee -ia bad.md; gh pr create -t t -F bad.md",
        "cat ok.md - <<'E' | gh pr create -t t -F -\nQz\nE",
        'gh() { command gh "$@"; }; gh pr create -t t -F bad.md',
        'gh() { command gh "$@"; }\ngh pr create -t t -b Qz',
        'cat bad.md | { gh() { command gh "$@"; }; gh pr create -t t -F bad.md; }',
        "f() { gh pr create -t t -b Qz; }; if x; then f() { :; }; fi; f",
        "$TOOL x; gh pr create -t t -F bad.md",
    ],
)
def test_term_next_to_other_content_is_refused(command: str, public_post: Path) -> None:
    (public_post / "bad.md").write_text('mutation{a(body:"Qz")}\n', encoding="utf8")
    assert "'qz'" in gh_content.check_posts(command, str(public_post))[0]


@pytest.mark.parametrize(
    "form",
    [
        "[ -s bad.md ] || WRITE; POST",
        "[ -s bad.md ] || WRITE && POST",
        "test -s bad.md && WRITE; POST",
        "if [ ! -f bad.md ]; then WRITE; fi; POST",
        "if x; then :; elif y && WRITE; then :; fi; POST",
        "case $x in a) WRITE;; esac; POST",
        "for i in $L; do WRITE; done; POST",
        "while x; do WRITE; done; POST",
        "( [ -s bad.md ] && exit; WRITE ); POST",
        "f() { [ -s bad.md ] && return; WRITE; }; f; POST",
        "WRITE & POST",
    ],
)
@pytest.mark.parametrize("write", ["cat ok.md > bad.md", "cat ok.md | tee bad.md"])
def test_write_that_may_not_run_keeps_the_original_content(form: str, write: str, public_post: Path) -> None:
    command = form.replace("WRITE", write).replace("POST", "gh pr create -t t -F bad.md")
    assert "'qz'" in gh_content.check_posts(command, str(public_post))[0]


def test_every_branch_that_writes_the_body_is_checked(public_post: Path) -> None:
    command = "if x; then echo Qz > new.md; else echo ok > new.md; fi; gh pr create -t t -F new.md"
    assert "'qz'" in gh_content.check_posts(command, str(public_post))[0]


@pytest.mark.parametrize(
    "command",
    [
        "cat ok.md > bad.md; POST",
        "cat ok.md >| bad.md; POST",
        "cat ok.md | tee bad.md; POST",
        "cd . && cat ok.md > bad.md && POST",
        "cat ok.md > bad.md && [ -s bad.md ] && POST",
        "if x; then cat ok.md > bad.md; POST; fi",
        "for i in $L; do echo ok; done > bad.md; POST",
        "f() { echo ok; }; f > bad.md; POST",
        "f() { cat ok.md > bad.md; POST; }; f",
    ],
)
def test_body_overwritten_before_the_post_is_checked_only_with_new_content(command: str, public_post: Path) -> None:
    command = command.replace("POST", "gh pr create -t t -F bad.md")
    assert gh_content.check_posts(command, str(public_post)) == ("", None)


@pytest.mark.parametrize(
    ("command", "location"),
    [
        *(
            (f'gh pr create -t t -b "$({source})"', "-b")
            for source in (
                "cat ok.md; git log -1",
                "cat ok.md && git diff --stat",
                "cat ok.md; make-body",
                "cat ok.md | make-body",
                "cat bad.md | sed s/Qz/x/",
                "<ok.md",
            )
        ),
        ('gh pr create -t "$(make-title)" -b "$(cat ok.md; cat ok.md)"', "-t"),
        ('gh pr create -t t -l "$(cat ok.md)" -b "$B"', "-b"),
        ('gh pr create -t t -F "$(cat ok.md)"', "-F"),
        ("gh pr create -t t -F - <<E\n$(cat ok.md)\n$B\nE", "-F -"),
        ('gh api graphql -f query="$Q" -f body=ok', "query"),
        ('f() { gh pr create -t t -b "$1"; }; f x', "-b"),
        ('gh pr create -t t --body "$B"', "--body"),
        ('gh pr create -t "$T" --body "$(cat ok.md)"', "-t"),
        ("make-body | gh pr create -t t --body-file -", "--body-file -"),
        ("gh pr create -t t --body-file $D/body.md", "--body-file"),
        ("make-body > ok.md; gh pr create -t t -F ok.md", "-F"),
        ("gh pr create -t t -F - <<E\n$B\nE", "-F -"),
        ("gh api repos/org/public/issues -F body=@$F", "-F body"),
        ('a=(-t t -b Qz); gh pr create "${a[@]}"', "まとめて渡した引数"),
        ('gh pr comment 1 -b ok "${a[@]}"', "まとめて渡した引数"),
        ('gh api -X POST repos/org/public/issues "${a[@]}"', "まとめて渡した引数"),
        ('gh api repos/org/public/issues "${a[@]}"', "まとめて渡した引数"),
        ('f() { gh issue create -t t "$@"; }; f -b Qz', "まとめて渡した引数"),
        ('gh pr create -b "${a[*]}" -t t', "-b"),
        ("gh pr create -t t $OPTIONS", "変数で渡した引数"),
        ("gh pr edit $OPTIONS", "変数で渡した引数"),
        ("gh pr create --fill", "本文"),
        ("gh issue create", "本文"),
        ("gh pr comment 1", "本文"),
        ("gh issue comment 1 --text Qz", "本文"),
        ("gh pr edit 1 --text Qz", "--text"),
        ("gh pr review 1 --request-changes", "--request-changes"),
    ],
)
def test_unread_post_is_reported_without_blocking(command: str, location: str, public_post: Path) -> None:
    decision = dispatch._decide_bash_tool({"cwd": str(public_post)}, {"command": command}, "", is_codex=True)
    assert decision.block is None
    assert any("照合していません" in notice and f"`{location}`" in notice for notice in decision.notices)


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 1 --merge",
        "gh issue create --help",
        "gh pr create -h",
        "gh release create --help",
        "gh pr comment --help",
        "gh pr edit --help",
        "gh issue create --title Qz -h",
        "gh pr create --body=Qz --help",
        "gh label create Qz -h",
        "gh repo create Qz --clone --help",
        "gh issue close $N",
        "gh pr close $N --delete-branch",
        'gh pr edit "$N" --add-label "$L" --add-assignee @me',
        "gh pr review $N --approve",
        "gh pr merge $N -sd --auto",
        'gh pr comment "$N" -b ok',
        "gh repo edit org/public --enable-issues=false",
        'gh pr list "${a[@]}"',
        'gh api -X GET repos/org/public/issues "${a[@]}"',
        'echo "gh pr create"; echo "$(date)"',
        "case $x in a) gh pr view 1;; esac",
        "gh pr view $N",
        "gh api repos/org/public/actions/runs/$ID/rerun -X POST -f ref=$R",
        "gh api graphql -f query='query{viewer{login}}'",
        'gh api graphql -f query="query{node(id:\\"$ID\\"){id}}"',
        "gh gist edit 1 -r bad.md",
        "f() { gh pr create -t Qz; }; echo f",
        'gh pr create -R org/hidden -t t -b "$B"',
    ],
)
def test_operation_without_unread_public_text_is_silent(command: str, public_post: Path) -> None:
    assert gh_content.check_posts(command, str(public_post)) == ("", None)


@pytest.mark.parametrize("powershell", [False, True])
def test_repo_template_takes_a_value_only_on_creation(public_post: Path, powershell: bool) -> None:
    for command in ("gh repo edit --template --help", "gh repo edit -d Qz --template --help"):
        assert gh_content.check_posts(command, str(public_post), powershell=powershell) == ("", None)
    blocked, _ = gh_content.check_posts("gh repo create --template --help -d Qz", str(public_post), powershell=powershell)
    assert blocked


@pytest.mark.parametrize(
    ("command", "blocked", "warned"),
    [
        ("gh issue create -t Qz -b x", True, False),
        ("GH issue create -t Qz -b x", True, False),
        ("Gh.exe pr comment 1 -b Qz", True, False),
        ("GH.EXE pr comment 1 -b 'missing", False, True),
        ("gh issue create -t Qz --help", False, False),
        ("gh pr create -t t --body-file .\\bad.md", True, False),
        ("gh pr create -t t --body-file .\\ok.md", False, False),
        ("gh pr create -t t --body $body", False, True),
        ("gh issue create -t t -b (Get-Content bad.md -Raw)", False, True),
        ("gh issue create `\n  -t t `\n  -b Qz", True, False),
        ("if ($true) {\n  Write-Host x\n  gh issue create -t t -b Qz\n}", True, False),
        ("$u = gh issue create -t t -b Qz", True, False),
        ("gh issue create -t t -b @'\nit's Qz\n'@", True, False),
        ("gh issue create -t t -b 'costs $5 (a); {b}'", False, False),
        ("Set-Content ok.md $x; gh issue create -t t -F ok.md", False, True),
        ('"x" > ok.md; gh issue create -t t -F ok.md', False, True),
        ("Add-Content bad.md 'x'; gh issue create -t t -F bad.md", True, False),
        ("Write-Output 'gh issue create -t t -b Qz'", False, False),
        ("$params = '-t', 't', '-b', 'Qz'\ngh pr create @params", False, True),
        ("gh pr create -t t $more", False, True),
        ("$params = @('pr','create','-t','t','-b','Qz'); gh @params", False, True),
        ("$params = @(\n  'create'\n  '-b', 'Qz'\n)\ngh pr @params", False, True),
        ("$params = 'pr','view','1'; gh @params", False, False),
        ("gh pr new -t t -b Qz", True, False),
        ("gh pr edit 1 --add-assignee @me", False, False),
        ("bash -c 'x=$(case $y in a) echo a;; esac); gh pr create -t t -b Qz'", False, True),
        ("bash -c 'x=$(case $y in a) echo a;; esac); gh pr view 1'", False, False),
        ("gh pr create -t t -b 'ok", False, True),
    ],
)
def test_powershell_posts_are_checked(command: str, blocked: bool, warned: bool, public_post: Path) -> None:
    payload = {"cwd": str(public_post)}
    decision = dispatch._decide(payload, "PowerShell", {"command": command}, "", is_codex=False)
    assert bool(decision.block) == blocked
    assert any("照合していません" in notice or "確かめていません" in notice for notice in decision.notices) == warned
    assert "Qz" not in "".join(decision.notices)


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("CASE; gh pr create -t t -b Qz", True),
        ("CASE; gh -R org/public issue \\\n  comment 1 -b Qz", True),
        ("CASE; gh api repos/org/public/issues -f body=Qz", True),
        ("bash -c 'CASE; gh pr create -t t -b Qz'", True),
        ("CASE; echo 'gh pr create'", True),
        ("CASE; gh pr view 1", False),
        ("CASE; echo pr create", False),
        ('a=(pr create -t t -b Qz); gh "${a[@]}"', True),
        ('a=(create -t t -b Qz); echo gh pr create; gh pr "${a[@]}"', True),
        ('a=(pr view 1); gh "${a[@]}"', False),
        ('a=("pr" "create" -t t -b Qz); gh "${a[@]}"', True),
        ('a=("api" "repos/o/r/issues" -f body=Qz); gh "${a[@]}"', True),
        ('a=(gh pr create -t t -b Qz); "${a[@]}"', True),
        ('a=(gh pr view 1); "${a[@]}"', False),
        ('a=(ls -l); "${a[@]}"', False),
        ('gh() { command gh "$@"; }; gh pr create -t t -b ok', False),
    ],
)
def test_command_that_cannot_be_read_is_reported_only_when_a_post_is_written(
    command: str, warned: bool, public_post: Path
) -> None:
    command = command.replace("CASE", "x=$(case $y in a) echo a;; esac)")
    decision = dispatch._decide_bash_tool({"cwd": str(public_post)}, {"command": command}, "", is_codex=True)
    assert decision.block is None
    assert any("確かめていません" in notice for notice in decision.notices) == warned
    assert "qz" not in "".join(decision.notices).lower()


@pytest.mark.parametrize(
    ("tool", "command", "blocked"),
    [
        ("Bash", "gh run watch 123 --exit-status", True),
        ("PowerShell", "GH.EXE -R owner/repo run watch 123 --interval=3", True),
        ("Bash", "echo ok && gh run watch 123 -i 14", True),
        ("Bash", "gh run watch 123 --interval 30 -i3", True),
        ("Bash", "gh run watch 123 --interval=15 --exit-status", False),
        ("PowerShell", "gh run watch 123 -i 20", False),
        ("Bash", "gh run watch --help", False),
        ("Bash", "rg 'gh run watch' docs", False),
        ("Bash", "atk run-script wait-ci -- --wait-sha " + "a" * 40, False),
        ("Bash", "uv run --frozen python pytools/releaser.py", False),
    ],
)
def test_watch_interval(tool: str, command: str, blocked: bool, capsys: pytest.CaptureFixture[str]) -> None:
    payload = {"tool_name": tool, "tool_input": {"command": command}}
    assert dispatch.main(json.dumps(payload)) == 0
    output = json.loads(capsys.readouterr().out or "{}").get("hookSpecificOutput", {})
    assert (output.get("permissionDecision") == "deny") is blocked
    if blocked:
        reason = output["permissionDecisionReason"]
        assert "atk run-script wait-ci" in reason and "--interval" in reason
        assert "迂回" in reason and "対象を変える" not in reason
