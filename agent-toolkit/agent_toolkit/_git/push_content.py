import ast
import pathlib
from collections.abc import Iterable, Iterator

from agent_toolkit._common.public_terms import Content
from agent_toolkit._git import command


def _added_lines(patches: str) -> Iterator[Content]:
    commit = path = ""
    number = 0
    for line in patches.split("\n"):
        if line.startswith("commit "):
            commit = line.removeprefix("commit ")
        elif line.startswith("diff --git "):
            number = 0
        elif not number and line.startswith("+++ "):
            name = line[4:].removesuffix("\t")
            path = ast.literal_eval("b" + name).decode("utf-8", "replace") if name.startswith('"') else name
        elif line.startswith("@@ "):
            number = int(line.split(" ")[2].split(",")[0])
        elif number and line.startswith("+"):
            yield Content(f"{commit} {path}:{number}", line[1:].removesuffix("\r"))
            number += 1


def _history(repo: pathlib.Path, revisions: list[str]) -> Iterator[Content]:
    log = ["-c", "core.quotePath=true", "log", "--root", "--diff-merges=first-parent", "--find-renames", "--no-color"]
    paths = command.run(
        [*log, "--format=%x00%H", "--name-only", "-z", "--diff-filter=AR", *revisions, "--"],
        repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for record in paths.split("\0\0"):
        if record:
            commit, _, names = record.removeprefix("\0").partition("\0")
            for name in names.removeprefix("\n").split("\0"):
                if name:
                    yield Content(f"{commit} パス {name}", name)

    messages = command.run(
        ["log", "-z", "--no-patch", "--no-color", "--format=%H%n%B", *revisions, "--"],
        repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for record in messages.split("\0"):
        if record:
            commit, _, message = record.partition("\n")
            yield Content(f"{commit} メッセージ", message)

    # 差分の本文にはNULも単独のCRも現れるため、本文の行に付かない見出しでコミットを分け、改行を変えずに読む。
    # pyfltr: allow-comment(外部制約)
    patches = command.run(
        [*log, "--format=commit %H", "--no-ext-diff", "--no-textconv", "-p", "--no-prefix", "-U0", *revisions, "--"],
        repo,
        check=True,
        capture_output=True,
    ).stdout
    yield from _added_lines(patches.decode("utf-8", "replace"))


def push_content(repo: pathlib.Path, updates: Iterable[str], *, remote_tips: Iterable[str]) -> Iterator[Content]:
    tips: set[str] = set()
    known = set(remote_tips)
    for line in updates:
        _, oid, destination, old = line.rstrip("\r\n").split(" ")
        if old.strip("0"):
            known.add(old)
        if not oid.strip("0"):
            continue
        yield Content(f"送信先ref {destination}", destination)
        while command.output(["cat-file", "-t", oid], repo) == "tag":
            tag = command.output(["cat-file", "tag", oid], repo)
            header, _, message = tag.partition("\n\n")
            yield Content(f"{oid} タグ", message)
            oid = header.splitlines()[0].removeprefix("object ")
        tips.add(oid)
    if tips:
        objects = command.run(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            repo,
            input="".join(f"{oid}^{{commit}}\n" for oid in sorted(known)),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        excluded = [line.removesuffix(" commit") for line in objects.splitlines() if line.endswith(" commit")]
        yield from _history(repo, [*sorted(tips), "--not", *excluded])
