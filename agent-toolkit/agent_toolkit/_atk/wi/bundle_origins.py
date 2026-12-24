"""期間内のAWIだけを読む集計のために、代表へ束ねた元のAWIを探す。  pyfltr: allow-comment"""

import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._common import wi_archive
from agent_toolkit._git import command as git


def read(notes: pathlib.Path, adopted: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """`adopted`にある代表を`depends_on`に持つ、採用済みのAWIの前付けを返す。

    元のAWIは期間の前に採用されていることもあるため、時期を問わずに探す。
    代表の候補がなければ何も読まない。ある時も全件は開かず、名前の検索に当たったAWIだけを読む。
    pyfltr: allow-comment
    """
    bundles = {name for name, metadata in adopted.items() if frontmatter.is_bundle(metadata)}
    if not bundles:
        return {}
    args = ["grep", "-lzF", *(part for name in sorted(bundles) for part in ("-e", name))]
    found = git.run(
        [*args, "--", ":(glob)[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"],
        cwd=notes,
        capture_output=True,
        timeout=30,
        env=git.repository_environment(GIT_NO_LAZY_FETCH="1"),
        recover_stale_lock=False,
    )
    # 終了コード1は、当たる項目がないことを示す。  pyfltr: allow-comment
    if found.returncode not in (0, 1):
        raise subprocess.CalledProcessError(found.returncode, found.args, stderr=found.stderr)
    metadata = {name: record.metadata for name, record in wi_archive.records(notes).items()}
    for name in found.stdout.decode("utf-8").split("\0"):
        if name and (parsed := frontmatter.parse_frontmatter((notes / name).read_text(encoding="utf-8"))) is not None:
            metadata[pathlib.PurePosixPath(name).name] = parsed[0]
    return {
        name: value
        for name, value in metadata.items()
        if value.get("type") == "awi"
        and value.get("state") == "adopted"
        and not bundles.isdisjoint(value.get("depends_on") or ())
    }
