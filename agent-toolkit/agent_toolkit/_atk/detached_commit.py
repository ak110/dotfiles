"""作業ツリー・index・HEADを動かさずに、private-notesのcommitを1つ作って上流へ送る。  pyfltr: allow-comment

送れなかったcommitは手元の履歴に残らない。送れたcommitは、次の取り込みで手元へ入る。
"""

import dataclasses
import pathlib
import subprocess
import tempfile
from collections.abc import Mapping

from agent_toolkit._git import command as git


@dataclasses.dataclass(frozen=True)
class Upstream:
    remote: str
    ref: str
    tracking: str


def upstream(notes: pathlib.Path) -> Upstream:
    """現在のbranchの送受信先を返す。  pyfltr: allow-comment"""
    fields = git.output(
        [
            "for-each-ref",
            "--format=%(upstream:remotename)%09%(upstream:remoteref)%09%(upstream)",
            git.output(["symbolic-ref", "HEAD"], notes),
        ],
        notes,
    ).split("\t")
    if (
        len(fields) != 3
        or not fields[0]
        or not fields[1].startswith("refs/heads/")
        or not fields[2].startswith("refs/remotes/")
    ):
        raise RuntimeError("private-notesの送受信先を解決できない")
    return Upstream(*fields)


def create(notes: pathlib.Path, parent: str, changes: Mapping[str, bytes | None], message: str) -> str:
    """`parent`へ`changes`（相対パスと内容。Noneは削除）を加えたcommitを作り、OIDを返す。  pyfltr: allow-comment"""
    with tempfile.TemporaryDirectory() as directory:
        env = git.repository_environment(GIT_INDEX_FILE=str(pathlib.Path(directory) / "index"))

        def run(args: list[str], data: bytes | None = None) -> str:
            return git.run(args, notes, check=True, capture_output=True, input=data, env=env).stdout.decode().strip()

        run(["read-tree", parent])
        entries = []
        for path, content in changes.items():
            if content is None:
                entries.append(f"0 {'0' * len(parent)}\t{path}\n")
            else:
                entries.append(f"100644 {run(['hash-object', '-w', '--stdin'], content)}\t{path}\n")
        run(["update-index", "--index-info"], "".join(entries).encode())
        return run(["commit-tree", run(["write-tree"]), "-p", parent, "-m", message])


def send(notes: pathlib.Path, commit: str, target: Upstream) -> None:
    """指定したcommitだけを上流のbranchへ送る。  pyfltr: allow-comment"""
    try:
        git.run(["push", "--", target.remote, f"{commit}:{target.ref}"], notes, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        if isinstance(error.stderr, bytes):
            error.stderr = error.stderr.decode("utf-8", errors="replace")
        raise
