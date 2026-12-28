import pathlib
import re
from typing import Literal, TypedDict

from agent_toolkit._atk import git_sync, plans_bundle, plans_storage
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import private_notes
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git
from agent_toolkit._plan import locations
from agent_toolkit._review.table_inputs import WI_REVIEW_TABLE_NAME, is_wi_review_name


def saved_wi_review(path: pathlib.Path) -> bool:
    return re.fullmatch(r"\d{4}/(?:0[1-9]|1[0-2])", path.parent.as_posix()) is not None and is_wi_review_name(path.name)


def archive_lane_review(wis: list[str]) -> None:
    """レーンの途中で始めたWIの表も残すため、名前のOIDでは絞らない。 pyfltr: allow-comment(判断の理由)"""
    stems = {pathlib.Path(wi).stem for wi in wis}
    for directory in locations.PLAN_DIRECTORIES:
        for table in sorted(locations.working_lists_root(None, directory).glob("wi-*.exec-review.tsv")):
            if (match := WI_REVIEW_TABLE_NAME.fullmatch(table.name)) and match[2] in stems:
                archive_review(private_notes.default_private_notes(), directory, table)


def working_review(
    notes: pathlib.Path, value: str, home: pathlib.Path | str | None
) -> tuple[locations.PlanDirectory, pathlib.Path] | None:
    directory, relative, saved = locations.locate_plan_input(value, private_notes=notes, home=home)
    if not WI_REVIEW_TABLE_NAME.fullmatch(relative.name):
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
    match = WI_REVIEW_TABLE_NAME.fullmatch(table.name)
    if not match or table.is_symlink() or not table.is_file():
        raise ValueError(Check.DATA.explain(f"レビュー表は通常ファイルにしてください: {table}"))
    sources = plans_bundle.member_files(table)
    snapshots = plans_storage.working_snapshots(sources)
    contents = {source.name: snapshots[source][1] for source in sources}
    with git_sync.repo_lock(notes, timeout=lock_timeout):
        wi_sync.ensure_mutation_allowed(notes)
        sync = not skip_push and git_sync.sharing_target(notes) is not None
        if sync:
            git_sync.push_pending_commits(notes)
            git_sync.pull(notes)
        relative = _saved_relative(notes, directory, table)
        saved_table = locations.saved_plan_path(notes, directory, relative)
        members = tuple(saved_table.with_name(name) for name in plans_bundle.member_names(table.name))
        plans_storage.require_regular(notes, members)
        present = tuple(path for path in members if path.is_file())
        _require_committed(notes, [path for path in present if contents.get(path.name) != path.read_bytes()])
        saved_table.parent.mkdir(parents=True, exist_ok=True)
        plans_storage.update_saved_bundle(saved_table.parent, present, contents)
        paths = tuple(
            plans_bundle.as_relative_notes_path(path, notes) for path in members if path in present or path.name in contents
        )
        # 前回の保存がコミットの前に止まると、消した付属はどちらにも残らないため、対象は両方にないものも渡す。
        # pyfltr: allow-comment(判断の理由)
        targets = [plans_bundle.as_relative_notes_path(path, notes) for path in members]
        git_sync.commit_and_push(notes, f"chore: update WI review {match[2]}", targets, skip_push=skip_push)
        if sync and not git_sync.remote_contains_head(notes):
            raise WebInputError(
                Check.MISTAKE.explain("レビュー表のコミットがリモートブランチへ到達していません"),
                next_action=plans_bundle.UNPUSHED_NEXT_ACTION,
            )
        plans_storage.remove_checked_out_working_bundle(
            sources,
            snapshots,
            pathlib.Path(table.name),
        )
    return {"kind": "wi-review", "plan_file": relative.as_posix(), "paths": paths, "synced": sync}


def _require_committed(notes: pathlib.Path, replaced: list[pathlib.Path]) -> None:
    for path in replaced:
        pathspec = plans_bundle.as_relative_notes_path(path, notes)
        if git.output(["--literal-pathspecs", "status", "--porcelain", "--", pathspec], notes):
            raise WebInputError(
                plans_bundle.SAVED_BUNDLE_CONFLICT_MESSAGE.format(destination=path),
                next_action=plans_bundle.SAVED_BUNDLE_CONFLICT_NEXT_ACTION,
            )


def _saved_relative(notes: pathlib.Path, directory: locations.PlanDirectory, table: pathlib.Path) -> pathlib.Path:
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
        with git_sync.continue_undecided():
            if git_sync.sharing_target(notes) is not None:
                git_sync.push_pending_commits(notes)
                git_sync.pull(notes)
        directory = plans_bundle.saved_source_directory(notes, relative, directory)
        saved = locations.saved_plan_path(notes, directory, relative)
        root = locations.working_lists_root(home, directory)
        if saved.is_symlink() or not saved.is_file():
            raise WebInputError(
                f"保存済みレビュー表を読めません: {relative}", next_action="保存済みの年月とファイル名を指定する"
            )
        sources = plans_bundle.member_files(saved)
        destinations = tuple(root / source.name for source in sources)
        with plans_bundle.copied_files(sources, destinations):
            return destinations
