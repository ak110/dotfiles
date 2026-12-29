import csv
import dataclasses
import datetime
import io
import json
import os
import pathlib
import re
import shlex
import stat
import subprocess

from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_tree import process_scope

from pytools._internal.common import format_cli_error

_FIELDS = ["time", "target", "conditions", "run_status", "path", "kind", "size", "status"]
_VIEW_FIELDS = ("path", "kind", "size", "status", "detail", "delta")
_DEFAULT_NAMES = ("Pictures", "Photos", "OneDrive", "Dropbox", "iCloudDrive")
_CLOUD_VARIABLES = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")


@dataclasses.dataclass
class _Node:
    path: str
    parent: str | None
    kind: str = "unknown"
    size: int | None = None
    status: str = "success"
    detail: str = ""
    delta: int | None = None


def write_report(target: pathlib.Path, output: pathlib.Path, excludes: list[pathlib.Path]) -> int:
    target = target.expanduser().absolute()

    for part in (target, *target.parents):
        if _is_link(part.lstat()):
            raise ValueError(f"targetにリンク・リパースポイントは指定できません: {part}")
    target = target.resolve(strict=True)
    if not target.is_dir():
        raise ValueError(f"targetはディレクトリを指定してください: {target}")
    output = output.expanduser().resolve()
    if target.is_relative_to(output):
        raise ValueError("出力先はtargetと別のディレクトリ、またはtargetの子ディレクトリにしてください")
    explicit = []
    for exclude in excludes:
        path = exclude.expanduser()
        explicit.append((path if path.is_absolute() else target / path).resolve(strict=True))
    defaults = [pathlib.Path.home() / name for name in _DEFAULT_NAMES]
    for name in _CLOUD_VARIABLES:
        if os.environ.get(name):
            path = pathlib.Path(os.environ[name]).expanduser()
            if not path.is_absolute():
                raise ValueError(f"環境変数{name}には絶対パスを指定してください")
            defaults.append(path)
    excluded = sorted({output, *explicit, *(p.resolve() for p in defaults if p.exists())}, key=str)
    conditions = json.dumps({"metadata": 1, "exclude": [str(p) for p in excluded]}, ensure_ascii=True, sort_keys=True)
    history = output / "history.csv"
    history_target = _history_path(str(target))
    previous = _read_history(history, history_target, conditions)
    nodes = _scan(target, excluded)
    failed = any(node.status in {"unavailable", "missing", "partial"} for node in nodes)
    for node in nodes:
        path = _history_path(node.path)
        if not failed and node.status == "success" and path in previous and node.size is not None:
            node.delta = node.size - previous[path]
    candidate, candidate_reason = _uv_candidate(target, nodes)
    data = {
        "time": datetime.datetime.now().astimezone().isoformat(),
        "target": str(target),
        "conditions": conditions,
        "excluded": [str(p) for p in excluded],
        "status": "partial" if failed else "success",
        "nodes": [{name: getattr(node, name) for name in _VIEW_FIELDS} for node in nodes],
        "previous": bool(previous),
        "candidate": candidate,
        "candidate_reason": candidate_reason,
    }
    payload = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    template = pathlib.Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    output.mkdir(parents=True, exist_ok=True)
    _save(output / "report.html", template.replace("__REPORT_DATA__", payload).encode("utf-8"))
    existing = history.read_text(encoding="utf-8-sig", newline="") if history.exists() else ""
    stream = io.StringIO(newline="")
    stream.write(existing)
    if existing and not existing.endswith(("\n", "\r")):
        stream.write("\r\n")
    writer = csv.writer(stream)
    if not existing:
        writer.writerow(_FIELDS)
    for node in nodes:
        writer.writerow(
            [
                data["time"],
                history_target,
                conditions,
                data["status"],
                _history_path(node.path),
                node.kind,
                node.size if node.size is not None else "",
                node.status,
            ]
        )
    _save(history, stream.getvalue().encode("utf-8-sig"))
    return int(failed)


def _history_path(path: str) -> str:
    # SAFETY: 旧履歴で区別できない両方の名前を、絶対パスと重ならない引用符始まりのJSON文字列にする。
    if re.search(r"[\ud800-\udfff]|\\ud[89a-f][0-9a-f]{2}", path):
        return json.dumps(path, ensure_ascii=True)
    return path


def _is_link(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _scan(target: pathlib.Path, excluded: list[pathlib.Path]) -> list[_Node]:
    nodes: list[_Node] = []
    root_device = target.lstat().st_dev
    pending: list[tuple[pathlib.Path, str | None]] = [(target, None)]
    while pending:
        path, parent = pending.pop()
        node = _Node(str(path), parent)
        nodes.append(node)
        if any(path.is_relative_to(item) for item in excluded):
            node.status, node.detail = "excluded", "指定・既定の除外"
            continue
        try:
            metadata = path.lstat()
            if _is_link(metadata):
                node.status, node.detail = "excluded", "リンク・ジャンクション・リパースポイント"
            elif metadata.st_dev != root_device:
                node.status, node.detail = "excluded", "別ファイルシステム"
            elif stat.S_ISREG(metadata.st_mode):
                node.kind, node.size = "file", metadata.st_size
            elif stat.S_ISDIR(metadata.st_mode):
                node.kind, node.size = "directory", 0
                with os.scandir(path) as entries:
                    pending.extend((pathlib.Path(entry.path), str(path)) for entry in entries)
            else:
                node.status, node.detail = "excluded", "通常ファイル・ディレクトリ以外"
        except FileNotFoundError as exc:
            node.status, node.detail = "missing", str(exc)
            node.size = None
        except OSError as exc:
            node.status, node.detail = "unavailable", str(exc)
            node.size = None
    by_path = {node.path: node for node in nodes}
    for node in reversed(nodes):
        if node.parent is not None:
            parent = by_path[node.parent]
            parent.size = (parent.size or 0) + (node.size or 0)
            if node.status in {"missing", "unavailable", "partial"}:
                parent.status = "partial"
    return nodes


def _read_history(path: pathlib.Path, target: str, conditions: str) -> dict[str, int]:
    if not path.exists():
        return {}
    previous: dict[str, int] = {}
    last_time = ""
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if reader.fieldnames != _FIELDS:
                raise ValueError("列名が一致しません")
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("列数が一致しません")
                timestamp = datetime.datetime.fromisoformat(row["time"])
                if timestamp.tzinfo is None or row["run_status"] not in {"success", "partial"}:
                    raise ValueError("時刻・実行状態が不正です")
                if row["status"] not in {"success", "partial", "excluded", "missing", "unavailable"}:
                    raise ValueError("取得状態が不正です")
                json.loads(row["conditions"])
                size = int(row["size"]) if row["size"] else None
                if (size is not None and size < 0) or (row["status"] == "success" and size is None):
                    raise ValueError("サイズが不正です")
                if row["target"] == target and row["conditions"] == conditions and row["run_status"] == "success":
                    if last_time != row["time"]:
                        previous, last_time = {}, row["time"]
                    if size is not None and row["status"] == "success":
                        previous[row["path"]] = size
    except (ValueError, csv.Error, UnicodeError) as exc:
        raise ValueError(f"CSV履歴が不正です: {path}: {exc}。履歴を別名へ退避して再実行してください") from exc
    return previous


def _uv_candidate(target: pathlib.Path, nodes: list[_Node]) -> tuple[dict[str, str] | None, str]:
    command = ["uv", "cache", "dir", "--no-config"]
    try:
        with process_scope(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        ) as process:
            stdout, stderr = process.communicate(timeout=15)
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except OSError as exc:
        return None, f"uvキャッシュの場所を取得できません: {exc}"
    except subprocess.TimeoutExpired as exc:
        return None, f"uvキャッシュの場所の照会が時間内に完了しませんでした: {exc}"
    if result.returncode:
        return None, f"uvキャッシュの場所を取得できません: {format_cli_error(result)}"
    root = pathlib.Path(result.stdout.removesuffix("\n"))
    if not root.is_absolute():
        return None, "uvが絶対パスを返しませんでした"

    if not root.is_relative_to(target):
        return None, "uvキャッシュは走査対象外です"
    branch = [node for node in nodes if pathlib.Path(node.path).is_relative_to(root)]
    if not branch or branch[0].path != str(root) or branch[0].kind != "directory":
        if any(node.status == "excluded" and root.is_relative_to(pathlib.Path(node.path)) for node in nodes):
            return None, "uvキャッシュルートは走査から除外されています"
        return None, "uvキャッシュルートをディレクトリとして取得できませんでした"
    if any(node.status in {"missing", "unavailable", "partial"} for node in branch):
        return None, "uvキャッシュルートを完全取得できませんでした"
    if any(node.status != "success" for node in branch):
        return None, "uvキャッシュルートの配下に除外されたパスがあるため、ルート全体のスクリプトは生成できません"
    args = ["uv", "cache", "prune", "--no-config", "--offline", "--cache-dir", str(root)]
    shell = "#!/bin/sh\nset -eu\n" + shlex.join(args) + "\n"
    powershell = "$ErrorActionPreference = 'Stop'\r\n& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    powershell += "\r\nif ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\r\n"
    return {"path": str(root), "shell": shell, "powershell": powershell}, ""


def _save(path: pathlib.Path, content: bytes) -> None:
    atomic_write(path, content)
