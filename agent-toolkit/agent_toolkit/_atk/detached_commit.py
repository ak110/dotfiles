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


@dataclasses.dataclass(frozen=True)
class Blob:
    mode: str
    oid: str


def create(
    notes: pathlib.Path,
    parent: str,
    changes: Mapping[str, bytes | Blob | None],
    message: str,
    *,
    base: str | None = None,
    author: Mapping[str, str] | None = None,
    keep_empty: bool = False,
) -> str:
    with tempfile.TemporaryDirectory() as directory:
        env = git.repository_environment(GIT_INDEX_FILE=str(pathlib.Path(directory) / "index"), **(author or {}))

        def run(args: list[str], data: bytes | None = None) -> str:
            return git.run(args, notes, check=True, capture_output=True, input=data, env=env).stdout.decode().strip()

        run(["read-tree", base or parent])
        entries = []
        for path, content in changes.items():
            if content is None:
                mode, oid = "0", "0" * len(parent)
            elif isinstance(content, Blob):
                mode, oid = content.mode, content.oid
            else:
                mode, oid = "100644", run(["hash-object", "-w", "--stdin"], content)
            entries.append(f"{mode} {oid}\t{path}\0")
        # ファイルをディレクトリへ替える変更では、先に消す。 pyfltr: allow-comment(外部制約)
        entries.sort(key=lambda row: not row.startswith("0 "))
        run(["update-index", "-z", "--index-info"], "".join(entries).encode(errors="surrogateescape"))
        tree = run(["write-tree"])
        if not keep_empty and tree == run(["rev-parse", f"{parent}^{{tree}}"]):
            return parent
        return run(["commit-tree", tree, "-p", parent, "-F", "-"], message.encode())


def send(notes: pathlib.Path, commit: str, target: Upstream) -> None:
    try:
        git.run(["push", "--", target.remote, f"{commit}:{target.ref}"], notes, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        if isinstance(error.stderr, bytes):
            error.stderr = error.stderr.decode("utf-8", errors="replace")
        raise
