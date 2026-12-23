"""統合の入力をJSON（manifest）で受け取っていた版が途中まで進めた統合を、最後まで終えるための読み取り。

2026-12-23より前の版が書いた記録だけに使う。その記録を持つレーンが残っていなければ、このモジュールごと消せる。
pyfltr: allow-comment
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import typing

from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._common import atomic_file

if typing.TYPE_CHECKING:
    from agent_toolkit._atk.lane_treatments import Row, Treatment

_REFERENCE = re.compile(r"\{\{([^{}]*)\}\}")
_OPERATIONS: dict[str, Treatment] = {"adopt": "adopt", "reject": "reject", "return-to-inbox": "return", "hold": "return"}


def _treatment(row: dict[str, typing.Any], processed: typing.Container[str]) -> Treatment:
    operations = {argv[index + 1] for argv in row["commands"] for index, value in enumerate(argv[:-1]) if value == "wi"}
    for operation, treatment in _OPERATIONS.items():
        if operation in operations:
            return treatment
    if row.get("partial_continue") is True:
        return "continue"
    return "done" if row["name"] in processed else "untouched"


def convert(state: typing.Mapping[str, typing.Any] | None) -> None:
    """保存した入力のmanifestを、WIごとの扱いへ置き換える。argvは保存した通りに実行するために残す。  pyfltr: allow-comment"""
    saved = (state or {}).get("input")
    if not isinstance(saved, dict) or not isinstance(manifest := saved.get("manifest"), dict):
        return
    processed = manifest.get("processed_wis", [row["name"] for row in manifest["wis"]])
    rows: list[Row] = []
    for source in manifest["wis"]:
        row: Row = {"name": source["name"], "treatment": _treatment(source, processed), "chosen": True}
        if source["commands"]:
            row["commands"] = source["commands"]
        rows.append(row)
    del saved["manifest"]
    saved["wis"] = rows
    if "lane_started_at" in manifest:
        saved["lane_started_at"] = manifest["lane_started_at"]


def commands(record: dict[str, typing.Any], state: dict[str, typing.Any], row: Row) -> list[list[str]]:
    """保存したargvの参照を確定値へ置き換え、消えた版の起動部分を今の版へ置き換える。  pyfltr: allow-comment"""
    values = {
        "integrated_head_short": _lane_records.git(
            pathlib.Path(state["input"]["target"]), "rev-parse", "--short=7", state["integrated_head"]
        ),
        **state.get("finalization_values", {}),
    }

    def replace(text: str) -> str:
        return _REFERENCE.sub(lambda match: values.get(match.group(1), match.group(0)), text)

    def resolve(match: re.Match[str]) -> str:
        name, separator, file = match.group(1).partition(":")
        if not separator or name != "expand-file":
            return replace(match.group(0))
        template = pathlib.Path(file)
        digest = hashlib.sha256(file.encode("utf-8")).hexdigest()[:8]
        expanded = _lane_records.integration_directory(record) / "expanded" / f"{digest}-{template.name}"
        expanded.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.atomic_write(expanded, replace(template.read_text(encoding="utf-8")))
        return str(expanded)

    result = []
    for saved in row.get("commands", []):
        argv = [_REFERENCE.sub(resolve, value) for value in saved]
        program = pathlib.Path(argv[0])
        gone = program.is_absolute() and program.parts[-2:] == ("scripts", "atk") and not program.exists()
        result.append(atk_script(*argv[1:]) if gone else argv)
    return result
