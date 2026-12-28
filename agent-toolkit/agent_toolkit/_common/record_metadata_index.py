"""全記録（Codexの履歴で約1万件・20GB超）を照会のたびに解析し直すと、仕事量が記録の総量に比例する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from agent_toolkit._common import derived_index, record_metadata_scan
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.record_metadata_scan import RecordSummary


def summaries(root: Path, runtime: str, paths: Iterable[Path], *, existing: Iterable[Path] = ()) -> dict[Path, RecordSummary]:
    """`existing`は、今回は読まないが、索引に残す記録。 pyfltr: allow-comment(判断の理由)"""
    paths = list(paths)
    name = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:32]
    index = _state_paths.state_dir() / "session-review" / "record-index" / f"{runtime}-{name}.json"
    listed = []
    unindexed = {}

    def derive(_key: str, path: Path) -> RecordSummary | None:
        value = record_metadata_scan.summary(path)
        # 読取自体の失敗はstatが同じまま復旧し得るので、その回の欠測にだけ使う。 pyfltr: allow-comment(判断の理由)
        if value.failure is not None and value.failure.line is None:
            unindexed[path] = value
            return None
        return value

    for path in paths:
        try:
            listed.append((str(path), path, derived_index.identity(path.stat())))
        except OSError:
            unindexed[path] = record_metadata_scan.summary(path)
    code = "-".join(
        derived_index.code_version(module, executable_only=True)
        for module in (record_metadata_scan.__name__, derived_index.__name__)
    )
    values = derived_index.refreshed(
        index,
        code,
        listed,
        derive,
        record_metadata_scan.encode,
        record_metadata_scan.decode,
        retained={str(path) for path in existing},
    )
    return {path: unindexed[path] if path in unindexed else values[str(path)] for path in paths}
