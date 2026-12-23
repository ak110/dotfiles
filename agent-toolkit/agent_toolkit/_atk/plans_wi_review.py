import pathlib
import re
from typing import Literal, TypedDict

from agent_toolkit._atk import git_sync, plans_bundle, plans_storage
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import private_notes
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git
from agent_toolkit._plan import locations

_NAME = re.compile(r"wi-([0-9a-f]{7,64})-([0-9]{8}-[0-9]{6}-[0-9]{3})\.exec-review\.tsv")


def saved_wi_review(path: pathlib.Path) -> bool:
    return (
        re.fullmatch(r"\d{4}/(?:0[1-9]|1[0-2])", path.parent.as_posix()) is not None and _NAME.fullmatch(path.name) is not None
    )


def archive_lane_review(initial_head: str, wis: list[str]) -> None:
    if not wis:
        return
    first = pathlib.Path(min(wis)).stem
    tables: list[tuple[locations.PlanDirectory, pathlib.Path]] = [
        (directory, path)
        for directory in locations.PLAN_DIRECTORIES
        for path in locations.working_lists_root(None, directory).glob("wi-*.exec-review.tsv")
        if (match := _NAME.fullmatch(path.name)) and match[2] == first and initial_head.startswith(match[1])
    ]
    if not tables:
        return
    if len(tables) != 1:
        raise ValueError(Check.DATA.explain(f"保存対象のレビュー表が一意ではありません: {tables}"))
    directory, table = tables[0]
    archive_review(private_notes.default_private_notes(), directory, table)


def working_review(
    notes: pathlib.Path, value: str, home: pathlib.Path | str | None
) -> tuple[locations.PlanDirectory, pathlib.Path] | None:
    directory, relative, saved = locations.locate_plan_input(value, private_notes=notes, home=home)
    if not _NAME.fullmatch(relative.name):
        return None
    if directory is None or saved or len(relative.parts) != 1:
        raise WebInputError(
            Check.MISTAKE.explain(f"WI単独のレビュー指摘管理表は作業先直下の絶対パスで指定してください: {value}"),
            next_action="作業先の表を絶対パスで指定し直してください",
        )
    return directory, locations.working_lists_root(home, directory) / relative


class ArchivedReview(TypedDict):
    kind: Literal["wi-review"]
    plan_file: str
    paths: tuple[str, ...]
    synced: bool


def archive_review(
    notes: pathlib.Path,
    directory: locations.PlanDirectory,
    table: pathlib.Path,
    *,
    skip_push: bool = False,
    lock_timeout: float | None = None,
) -> ArchivedReview:
    match = _NAME.fullmatch(table.name)
    if not match or table.is_symlink() or not table.is_file():
        raise ValueError(Check.DATA.explain(f"レビュー表は通常ファイルにしてください: {table}"))
    sources = plans_bundle.with_similar_review(table)
    with git_sync.repo_lock(notes, timeout=lock_timeout):
        sync = not skip_push and git_sync.has_remote(notes)
        if sync:
            git_sync.push_pending_commits(notes)
            git_sync.pull(notes)
        relative = _saved_relative(notes, directory, table)
        # 次の統合で変わった表は更新する。未commitの版は履歴に残らないため、下の複写が断る。  # pyfltr: allow-comment
        destination = locations.saved_plan_path(notes, directory, relative).parent
        present = tuple(path for source in sources if (path := destination / source.name).is_file() and not path.is_symlink())
        pathspecs = [plans_bundle.as_relative_notes_path(path, notes) for path in present]
        if present and not git.output(["--literal-pathspecs", "status", "--porcelain", "--", *pathspecs], notes):
            plans_storage.update_saved_bundle(destination, present, plans_storage.bundle_contents(sources))
        saved, snapshots = plans_storage.copy_working_bundle(notes, relative, sources, directory=directory)
        paths = tuple(plans_bundle.as_relative_notes_path(path, notes) for path in saved)
        git_sync.commit_and_push(notes, f"chore: update WI review {match[2]}", paths, skip_push=skip_push)
        if sync and not git_sync.remote_contains_head(notes):
            raise WebInputError(
                Check.MISTAKE.explain("レビュー表のcommitがremote branchへ到達していません"),
                next_action=plans_bundle.UNPUSHED_NEXT_ACTION,
            )
        plans_storage.remove_checked_out_working_bundle(
            sources,
            snapshots,
            pathlib.Path(table.name),
        )
    return {"kind": "wi-review", "plan_file": relative.as_posix(), "paths": paths, "synced": sync}


def _saved_relative(notes: pathlib.Path, directory: locations.PlanDirectory, table: pathlib.Path) -> pathlib.Path:
    """保存済みの同じ表があればその年月へ、なければ作成した年月へ保存する。  pyfltr: allow-comment"""
    root = locations.saved_plans_root(notes, directory)
    saved = [path.relative_to(root) for path in root.glob(f"*/*/{table.name}") if saved_wi_review(path.relative_to(root))]
    if saved:
        return max(saved)
    year, month, _day = plans_storage.birth_date(table).split("/")
    return pathlib.Path(year, month, table.name)


def checkout_wi_review(
    notes: pathlib.Path, relative: pathlib.Path, home: pathlib.Path | str | None, *, directory: locations.PlanDirectory | None
) -> tuple[pathlib.Path, ...]:
    with git_sync.repo_lock(notes):
        if git_sync.has_remote(notes):
            git_sync.push_pending_commits(notes)
            git_sync.pull(notes)
        directory = plans_bundle.saved_source_directory(notes, relative, directory)
        saved = locations.saved_plan_path(notes, directory, relative)
        root = locations.working_lists_root(home, directory)
        if saved.is_symlink() or not saved.is_file():
            raise WebInputError(
                f"保存済みレビュー表を読めません: {relative}", next_action="保存済みの年月とファイル名を指定する"
            )
        sources = plans_bundle.with_similar_review(saved)
        destinations = tuple(root / source.name for source in sources)
        with plans_bundle.copied_files(sources, destinations):
            return destinations
