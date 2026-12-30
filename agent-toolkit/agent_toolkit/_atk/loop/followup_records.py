import argparse
import datetime
import json
import pathlib
import re
import subprocess
from typing import Any

from agent_toolkit._atk import git_sync, git_sync_diagnostics, outcome
from agent_toolkit._atk.wi import sync
from agent_toolkit._common import storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._git import remote

FOLLOWUP_RECORDS = "process-loop/followup-records"


def record_path(notes: pathlib.Path, project: str) -> pathlib.Path:
    path = notes / FOLLOWUP_RECORDS / (re.sub(r"[/:\\]", "_", project) + ".json")
    if path.resolve() != notes.resolve() / FOLLOWUP_RECORDS / path.name:
        raise ValueError("確認記録の保存先がリンクを経由している")
    return path


def read_record(path: pathlib.Path, project: str) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"items": {}}
    if not isinstance(data, dict) or data.get("project", project) != project or not isinstance(data.get("items"), dict):
        raise ValueError("確認記録のprojectまたはitemsが一致しない")
    return {**data, "project": project}


def _updates(source: pathlib.Path, project: str) -> dict[str, Any]:
    data = json.loads(source.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(data, dict)
        or data.get("project") != project
        or not data.get("items")
        or not isinstance(data["items"], dict)
    ):
        raise ValueError("対象のprojectと今回確認したitemsを指定する")
    for ident, item in data["items"].items():
        if (
            not ident.strip()
            or not isinstance(item, dict)
            or item.get("result") not in ("採用", "不採用", "非該当", "適用済み", "保留")
        ):
            raise ValueError(f"項目IDかresultが不正: {ident}")
        for field in ("checked_on", "note", *(("reason",) if item["result"] == "保留" else ())):
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise ValueError(f"{ident}に{field}が必要")
        datetime.date.fromisoformat(item["checked_on"])
        if "recheck_after" in item:
            if not isinstance(item["recheck_after"], str):
                raise ValueError(f"{ident}のrecheck_afterに日付が必要")
            datetime.date.fromisoformat(item["recheck_after"])
    return data["items"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script followup-record", description="追従一覧の確認結果を対象プロジェクトごとにprivate-notesで共有する。"
    )
    parser.add_argument("--project-dir", type=pathlib.Path, metavar="DIR", required=True, help="確認したプロジェクトのルート")
    parser.add_argument(
        "--save", type=pathlib.Path, metavar="PATH", help="今回の確認結果のJSONを指定して保存・同期する。省略時は照会だけ行う"
    )
    args = parser.parse_args(argv)
    saved = False
    try:
        root = args.project_dir.resolve()
        if not root.is_dir():
            raise ValueError("対象のプロジェクトが存在しない")
        origin = remote.origin_url(root)
        project = remote.normalize_remote_url(origin) if origin else root.as_posix()
        updates = _updates(args.save, project) if args.save else None
        notes = sync.ensure_environment(storage_locations.home())
        path = record_path(notes, project)
        if updates is None:
            with sync.repo_lock(notes):
                with git_sync.continue_undecided():
                    sync.pull(notes)
                print(json.dumps(read_record(path, project), ensure_ascii=False, indent=2))
            return 0
        with sync.DEFAULT_STORAGE.mutation(notes, skip_push=True) as mutation:
            record = read_record(path, project)
            if git_sync.is_worktree_dirty(notes):
                raise ActionableError(
                    "private-notesに未保存の変更がある",
                    next_action=git_sync_diagnostics.unsaved_changes_next_action(notes),
                )
            for ident, item in updates.items():
                previous = record["items"].get(ident, {})
                if not isinstance(previous, dict) or str(previous.get("checked_on", "")) > item["checked_on"]:
                    raise ValueError(f"既存の確認日と内容を照合してください: {ident}")
            record["items"].update(updates)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            mutation.commit("追従一覧の確認結果を保存する", [path.relative_to(notes).as_posix()])
            saved = True
            shared = git_sync.sharing_target(notes) is not None
            if shared:
                with git_sync.undisplaced([path.relative_to(notes).as_posix()]):
                    sync.push_pending_commits(notes)
                if not git_sync.remote_contains_head(notes, run_git=sync.run_git):
                    raise ValueError("共有先への到達を確認できない")
            outcome.report_success(f"確認記録を{'共有先へ同期した' if shared else 'ローカルだけに保存した'}: {path}")
            return 0
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        if saved:
            outcome.report_failure(
                f"確認記録はローカル保存済み。同期未確認: {error}",
                next_action=for_error(error, hint="同期できなかった記録は、`atk wi commit`で再送する"),
            )
        else:
            outcome.report_failure(str(error), next_action=for_error(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
