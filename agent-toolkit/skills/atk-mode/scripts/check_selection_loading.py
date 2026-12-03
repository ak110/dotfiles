from __future__ import annotations

import functools
import json
import os
import pathlib
import subprocess
import sys
import typing
from collections.abc import Sequence

import selection_compact
import selection_contract
import yaml
from agent_toolkit._atk.environment import AGENT_ENVIRONMENT_VARIABLES
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED, normalized_wi_type
from agent_toolkit._atk.wi.filters import TargetRepoMatcher
from agent_toolkit._atk.wi.listing import selection_snapshot, selection_target
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._git import remote as _git_remote
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import selection as _selection
from check_selection_common import _FIX_CONTENT, _FIX_PATHS, _FIX_PRIVATE_NOTES, InputError, Violation
from check_selection_lanes import _resume_plan_id, derive_lane_order, derives_lane_order

_FIX_YAML = (
    "選定結果のYAML構文を直す。文字列の値を単一引用符で囲み、値の中の`'`は`''`と重ねて書き直してから、同じコマンドを再実行する"
)


_FIX_MODEL = (
    "`担当モデル`は`実装担当`か`実行レビュー担当`のキーごとに"
    "`<claude|codex|agy>:<model>/<effort>`か`opencode:<provider>/<model>@<effort>`の値へ直す"
)


_COMPACT_CANDIDATE_ACTION = (
    "atk wi list --jsonl --state=processable --selection-candidates "
    "--target-repo=<対象worktree> --target-branch=auto --pull の標準出力だけを候補JSONLとして保存し、"
    "--candidate-fileへ指定する。警告は標準エラーで確認する"
)


_NEXT_SOURCE_MISMATCH = "一致しない欄を、元のWIのfrontmatterの`depends_on`・`target_repo`の値へ直す"


def _check_allocation_sources(selection: dict[str, object], private_notes: pathlib.Path) -> list[Violation]:
    data = typing.cast(dict[str, typing.Any], selection[_selection.INITIAL_ALLOCATION_KEY])
    items = {
        item[_selection.WI_KEY]: item for item in typing.cast(list[dict[str, typing.Any]], _selection.decisions(selection))
    }
    sources: dict[str, dict[str, typing.Any]] = {}
    errors: list[Violation] = []
    for group in data["不可分成分"]:
        for edge in group["結合条件"]:
            first, second, kind, evidence = (edge[key] for key in ("WI1", "WI2", "種別", "根拠"))

            if first not in items or second not in items or selection_contract.allocation_edge_failures(edge):
                continue
            mismatches: list[str] = []
            if kind == "依存":
                for name in (first, second):
                    if name not in sources:
                        try:
                            source = _plan_file.find_wi_source(name, private_notes)
                            parsed = None
                            if source is not None:
                                parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8"))
                        except (OSError, UnicodeDecodeError) as error:
                            raise InputError(
                                f"依存元のWI本文を読み込めない: {name}: {error}", next_action=_FIX_PRIVATE_NOTES
                            ) from error
                        sources[name] = parsed[0] if parsed else {}
                        if source is not None and sources[name].get("state") is None:
                            sources[name]["state"] = source.parent.name
                source_name = evidence["依存元"]
                header = sources[source_name]

                if header.get("state") not in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
                    actual = header.get("depends_on", [])
                    if actual != evidence["depends_on"]:
                        mismatches.append(f"depends_on: 根拠={evidence['depends_on']}、{source_name}のfrontmatter={actual}")
                for index, name in enumerate((first, second), 1):
                    repository = sources[name].get("target_repo")
                    resolved = _git_remote.resolve_repo_identifier(repository) if isinstance(repository, str) else None
                    if resolved != evidence[f"リポジトリ{index}"]:
                        mismatches.append(
                            f"リポジトリ{index}: 根拠={evidence[f'リポジトリ{index}']}、{name}のtarget_repo={resolved}"
                        )

            if mismatches:
                errors.append(
                    Violation(
                        f"初回配分: {first}と{second}の{kind}の結合根拠が元入力と一致しない: {'; '.join(mismatches)}",
                        next_action=_NEXT_SOURCE_MISMATCH,
                    )
                )
    return errors


def _candidate_records(
    path: pathlib.Path, *, next_action: str = "--with-stalenessで取得済みのwi listの保存先を--candidate-fileへ指定する"
) -> list[dict[str, typing.Any]]:
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = [json.loads(line) for line in split_lines(text) if line.strip()]
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ValueError("候補情報はJSON LinesまたはJSON objectの配列で指定する")
        return data
    except (OSError, UnicodeError, ValueError) as error:
        raise InputError(
            f"取得済み候補情報を読めない: {path}: {error}",
            next_action=next_action,
        ) from error


def _generate_selection(
    judgments: object,
    candidates: pathlib.Path | list[dict[str, typing.Any]],
    *,
    additional: bool,
    already_selected: frozenset[str] = frozenset(),
) -> dict[str, object]:
    @functools.cache
    def metadata(name: str) -> dict[str, typing.Any]:
        source = _plan_file.find_wi_source(name, _plan_file.private_notes_root())
        if source is None:
            raise InputError(f"生成に使うWI本文が無い: {name}", next_action=_FIX_PRIVATE_NOTES)
        parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8"))
        header = dict(parsed[0]) if parsed else {}
        repo = header.get("target_repo")
        if isinstance(repo, str):
            header["target_repo"] = _git_remote.resolve_repo_identifier(repo)
        return header

    try:
        return selection_contract.generate_selection(
            judgments,
            _candidate_records(candidates) if isinstance(candidates, pathlib.Path) else candidates,
            metadata,
            _resume_plan_id,
            additional=additional,
            already_selected=already_selected,
            full_candidates=isinstance(candidates, pathlib.Path),
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        raise InputError(
            str(error),
            next_action=(
                "候補情報と意味判断を`agent-toolkit:process-wi/references/process-wi-selection-format.md`"
                "「選定の生成入力」へそろえて再実行する"
            ),
        ) from error


def complete_detail_requirements(selection: dict[str, object], private_notes: pathlib.Path) -> None:
    def metadata(name: str) -> dict[str, typing.Any]:
        try:
            source = _plan_file.find_wi_source(name, private_notes)
            parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8")) if source else None
        except (OSError, UnicodeError, ValueError) as error:
            raise InputError(f"詳細化要否を補えない: {name}: {error}", next_action=_FIX_PRIVATE_NOTES) from error
        kind = normalized_wi_type(parsed[0].get("type")) if parsed else None
        if parsed is None or kind is None:
            raise InputError(
                f"詳細化要否を補えない: {name}の本文またはfrontmatterのtypeを確認できない",
                next_action="元WIを取得し、frontmatterのtypeを確認して同じpick-wi-checkを再実行する",
            )
        return {**parsed[0], "type": kind}

    selection_contract.complete_detail_requirements(selection, metadata)


def compact_input(
    text: str,
    work_dir: pathlib.Path,
    *,
    existing: dict[str, object] | None = None,
    names: set[str] | None = None,
    candidate_file: pathlib.Path | None = None,
) -> tuple[dict[str, object], int]:
    if candidate_file is None:
        candidates = selection_snapshot(_plan_file.private_notes_root(), work_dir).candidate_records()
    else:
        target = selection_target(work_dir)
        matcher = TargetRepoMatcher(target.repo_id)
        candidates = _candidate_records(candidate_file, next_action=_COMPACT_CANDIDATE_ACTION)
        for row in candidates:
            prerequisites = row.get("prerequisites")
            if (
                not isinstance(row.get("target_repo"), str)
                or not matcher.matches(row["target_repo"])
                or row.get("target_branch") != target.branch
                or not isinstance(row.get("filename"), str)
                or "staleness" not in row
                or not isinstance(prerequisites, list)
                or not all(isinstance(prior, str) for prior in prerequisites)
            ):
                raise InputError(
                    f"対象リポジトリ・系統か候補の書式が異なる: {candidate_file} / {row.get('filename')}",
                    next_action=_COMPACT_CANDIDATE_ACTION,
                )
    try:
        judgments = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise InputError(
            f"判断YAMLの構文が不正: {error}",
            next_action="コマンドへ渡した判断YAMLの構文を直し、同じコマンドを再実行する",
        ) from error
    return selection_compact.compact_selection(judgments, candidates, existing=existing, names=names)


def validate_compact_transfer(work_dir: pathlib.Path, selection: dict[str, object], moved: str) -> None:
    snapshot = selection_snapshot(_plan_file.private_notes_root(), work_dir)
    if moved not in {entry[0].name for entry in snapshot.candidates}:
        raise ValueError(f"{moved}: 現在の対象系統の候補にないWIは移管できない")
    placed, integrated, _handed_off = selection_compact.partition_existing(selection)
    positions = {name: index for index, name in enumerate(placed)}
    costs = {
        str(row[_selection.LANE_KEY]): row
        for row in typing.cast(list[dict[str, object]], _selection.lane_costs(selection) or [])
    }
    for follower, prerequisites in snapshot.readiness.internal_prerequisites:
        if follower not in placed or (follower != moved and moved not in prerequisites):
            continue
        unfinished = tuple(prior for prior in prerequisites if prior not in integrated)
        lane = placed[follower]
        predecessors = typing.cast(list[str], costs[lane].get(_selection.START_DEPENDENCIES_KEY, []))
        external = {
            str(item[_selection.WI_KEY])
            for predecessor in predecessors
            for item in _selection.unfinished_lane_requirements(selection, predecessor, {follower})
            if item[_selection.LANE_KEY] != lane
        }
        if any(
            prior not in external and (prior not in placed or placed[prior] != lane or positions[prior] >= positions[follower])
            for prior in unfinished
        ):
            raise ValueError(f"{follower}: 未完の先行WI {unfinished} と同じレーンの後ろへ置く")


def compact_resumption_count(
    work_dir: pathlib.Path, old: dict[str, object], reopened: dict[str, object], names: list[str]
) -> int:
    snapshot = selection_snapshot(_plan_file.private_notes_root(), work_dir)
    candidates = {record[0].name for record in snapshot.candidates}
    if blocked := set(names) - candidates:
        raise ValueError(f"再開時点で候補に入らないWI: {sorted(blocked)}。キューの状態と未完の依存を確かめる")
    before, _completed, _not_owned = selection_compact.partition_existing(old)
    after, integrated, handed_off = selection_compact.partition_existing(reopened)
    held = set(before.values())
    lanes = set(after.values())
    count = len(candidates - integrated - handed_off)
    limit = selection_contract.lane_bound(count)
    if selection_contract.addition_exceeds_lane_bound(lanes, held, count):
        raise ValueError(f"N={count}、上限B={limit}: 元レーンの再起動に空きがない")
    return count


def load_inline_addition(
    text: str, existing: dict[str, object], work_dir: pathlib.Path, candidate_file: pathlib.Path | None
) -> tuple[dict[str, object], object]:
    decisions = yaml.safe_load(text)
    if not isinstance(decisions, dict):
        raise ValueError("標準入力へ追加の意味判断YAMLを渡してください")
    rows = _selection.decisions(decisions)
    if not isinstance(rows, list) or not rows:
        raise ValueError("標準入力の`選定`へ追加するWIを指定してください")
    names = [row.get(_selection.WI_KEY) if isinstance(row, dict) else None for row in rows]
    if any(not isinstance(name, str) for name in names):
        raise ValueError("追加の判断にWIファイル名を指定してください")
    mapping = decisions.pop("レーン対応", None)
    if mapping is None:
        mapping = {
            row[_selection.LANE_KEY]: row[_selection.LANE_KEY]
            for row in rows
            if isinstance(row, dict) and isinstance(row.get(_selection.LANE_KEY), str) and row[_selection.LANE_KEY] != "なし"
        }
    candidates: pathlib.Path | list[dict[str, typing.Any]]
    if candidate_file is None:
        if selection_contract.EXCLUSION_CONFIRMATION_KEY in decisions:
            raise ValueError("除外確認には取得した候補全体を --candidate-file で渡す")
        environment = dict(os.environ)
        for name in AGENT_ENVIRONMENT_VARIABLES:
            environment.pop(name, None)
        launcher = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "launch.py"
        result = subprocess.run(
            [
                sys.executable,
                str(launcher),
                "agent_toolkit/atk.py",
                "wi",
                "list",
                "--jsonl",
                "--with-staleness",
                "--skip-pull",
                "--status=processable",
                "--target-branch=auto",
                "--target-repo",
                str(work_dir),
            ],
            env=environment,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode:
            raise ValueError(f"追加WIの候補を取得できない（終了コード{result.returncode}）: {result.stderr.strip()}")
        candidates = [json.loads(line) for line in split_lines(result.stdout) if line.strip()]
        excluded = decisions.get("除外候補", [])
        relevant = names + excluded if isinstance(excluded, list) else names
        candidates = [candidate for candidate in candidates if candidate.get("filename") in relevant]
    else:
        candidates = candidate_file
    return _generate_selection(decisions, candidates, additional=True, already_selected=_selected_wis(existing)), mapping


def _selected_wis(selection: dict[str, object]) -> frozenset[str]:
    items = typing.cast(list[dict[str, object]], _selection.decisions(selection))
    return frozenset(str(item[_selection.WI_KEY]) for item in items)


def _read_yaml(selection_file: pathlib.Path) -> object:
    try:
        text = selection_file.read_text(encoding="utf-8")
    except OSError as error:
        raise InputError(f"選定結果を読み込めない: {selection_file}: {error}", next_action=_FIX_PATHS) from error
    except UnicodeDecodeError as error:
        raise InputError(
            f"選定結果がUTF-8ではない: {selection_file}: {error}",
            next_action="選定結果をUTF-8で保存し直してから、同じコマンドを再実行する",
        ) from error
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise InputError(f"選定結果のYAML構文が不正: {selection_file}: {error}", next_action=_FIX_YAML) from error


def repair_compact_lane_bound(selection_file: pathlib.Path, work_dir: pathlib.Path) -> tuple[dict[str, object], int]:
    document = _read_yaml(selection_file)
    if not isinstance(document, dict) or not isinstance(document.get(_selection.LANE_ORDER_KEY), list):
        raise InputError("候補数の修復は現形式の選定原本を指定する", next_action=_FIX_CONTENT)
    if _selection.compact_lane_candidate_count(document) is not None:
        raise InputError("レーン上限の候補数は有効で、修復は不要", next_action="元の選定原本を使う")
    document.pop(_selection.LANE_CANDIDATE_COUNT_KEY, None)
    errors, models = selection_contract.structure_errors(document)
    if errors or models:
        raise InputError("\n".join([*models, *errors]), next_action=_FIX_CONTENT)
    try:
        snapshot = selection_snapshot(_plan_file.private_notes_root(), work_dir)
        scoped = {path.name for path, _repo, _text, _state, kind in snapshot.entries if kind is not None}
        if outside := _selected_wis(document) - scoped:
            raise ValueError(f"選定原本の対象・系統を照合できない: {', '.join(sorted(outside))}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise InputError(str(error), next_action=_FIX_PRIVATE_NOTES) from error
    saved_waits = document.get("公開待ち", {})
    prerequisites = dict(snapshot.readiness.internal_prerequisites)
    dependencies: dict[str, tuple[object, Sequence[str]]] = {}
    if isinstance(saved_waits, dict) and saved_waits:
        for path, _repo, text, _state, kind in snapshot.entries:
            if kind is None or path.name not in saved_waits:
                continue
            parsed = _wi_frontmatter.parse_frontmatter(text)
            if parsed is not None:
                dependencies[path.name] = (parsed[0].get("depends_on", []), prerequisites.get(path.name, ()))
    try:
        waiting = selection_compact.publication_waits(saved_waits, dependencies)
    except ValueError as error:
        raise InputError(str(error), next_action=_FIX_CONTENT) from error
    scope, placed, _satisfied = selection_compact.candidate_scope(
        {row[0].name: prerequisites.get(row[0].name, ()) for row in snapshot.candidates}, waiting, document
    )
    count = len(placed.keys() | scope)
    document[_selection.LANE_CANDIDATE_COUNT_KEY] = count
    return document, count


def load_selection(
    selection_file: pathlib.Path,
    *,
    additional: bool = False,
    candidate_file: pathlib.Path | None = None,
    reorder: bool = False,
    existing: dict[str, object] | None = None,
    allow_empty: bool = False,
) -> dict[str, object]:
    """選定結果を読み、YAML構文、欄名、必須の欄および値の型を確かめて返す。

    ファイルを開けない失敗はパスの誤りとして、読めた内容の誤りは選定結果の修正として、別の次の操作を付けて送出する。
    """
    selection = _read_yaml(selection_file)
    if candidate_file is not None:
        selection = _generate_selection(
            selection,
            candidate_file,
            additional=additional,
            already_selected=_selected_wis(existing) if existing else frozenset(),
        )
    else:
        _drop_deprecated_fields(selection)
    if allow_empty and selection == {_selection.DECISIONS_KEY: []}:
        return typing.cast(dict[str, object], selection)
    if reorder and isinstance(selection, dict):
        costs = _selection.lane_costs(selection)
        if costs is not None:
            integrated = _selection.integrated_lanes(selection)
            for row in costs:
                if isinstance(row, dict) and _selection.lane_has_self_dependency(row):
                    lane = row.get(_selection.LANE_KEY)
                    raise InputError(f"{lane}: 自身を先行レーンには指定できない", next_action=_FIX_CONTENT)
                if isinstance(row, dict) and row.get(_selection.LANE_KEY) not in integrated:
                    row.pop(_selection.STAGE_KEY, None)
                    row.pop(_selection.PRIOR_LANES_KEY, None)
            selection.pop("lane_costs", None)
            selection[_selection.lane_rows_key(selection)] = costs
    errors, model_errors = selection_contract.structure_errors(selection)
    if (
        candidate_file is not None
        and not additional
        and not (errors or model_errors)
        and isinstance(selection, dict)
        and derives_lane_order(selection)
    ):
        try:
            derive_lane_order(selection)
        except (KeyError, ValueError) as error:
            raise InputError(str(error), next_action=_FIX_CONTENT) from error
    if (
        isinstance(selection, dict)
        and not additional
        and _selection.INITIAL_ALLOCATION_KEY not in selection
        and _selection.LANE_ORDER_KEY not in selection
    ):
        errors.append(
            "初回配分がない。初回候補WI・レーン割当・不可分成分の構成WIと結合条件を、"
            "元候補と初回選定の記録から補い、`agent-toolkit:process-wi/references/process-wi-selection-format.md`"
            "「選定結果の書式」の`初回配分`の形式で再実行する"
        )
    if errors or model_errors:
        next_action = f"{_FIX_MODEL}。{_FIX_CONTENT}" if model_errors else _FIX_CONTENT
        raise InputError(
            "\n".join([f"選定結果の内容が不正: {selection_file}", *model_errors, *errors]), next_action=next_action
        )
    return typing.cast(dict[str, object], selection)


def _drop_deprecated_fields(selection: object) -> None:
    """廃止した旧欄と`書込重複`の結合条件を検査の前に読み捨てる。  pyfltr: allow-comment"""
    if not isinstance(selection, dict):
        return
    for key in _selection.DEPRECATED_TOP_LEVEL_KEYS:
        selection.pop(key, None)
    items = selection.get(_selection.DECISIONS_KEY, selection.get("decisions"))
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            for key in _selection.DEPRECATED_DECISION_KEYS:
                item.pop(key, None)
    initial = selection.get(_selection.INITIAL_ALLOCATION_KEY)
    if isinstance(initial, dict) and isinstance(initial.get("不可分成分"), list):
        rebuilt: list[object] = []
        for component in initial["不可分成分"]:
            if not isinstance(component, dict) or not isinstance(component.get("結合条件"), list):
                rebuilt.append(component)
                continue
            raw_edges = component["結合条件"]
            if not any(isinstance(edge, dict) and edge.get("種別") == "書込重複" for edge in raw_edges):
                rebuilt.append(component)
                continue
            kept_edges = [edge for edge in raw_edges if not (isinstance(edge, dict) and edge.get("種別") == "書込重複")]
            members = component.get("WI")
            if not selection_contract.is_string_list(members) or not members:
                rebuilt.append({**component, "結合条件": kept_edges})
                continue
            links: dict[str, set[str]] = {name: set() for name in members}
            for edge in kept_edges:
                if isinstance(edge, dict) and edge.get("WI1") in links and edge.get("WI2") in links:
                    links[edge["WI1"]].add(edge["WI2"])
                    links[edge["WI2"]].add(edge["WI1"])
            remaining = set(members)
            while remaining:
                seed = next(name for name in members if name in remaining)
                connected = selection_contract._connected_members(links, seed)  # pylint: disable=protected-access
                rebuilt.append(
                    {
                        "WI": [name for name in members if name in connected],
                        "結合条件": [edge for edge in kept_edges if isinstance(edge, dict) and edge.get("WI1") in connected],
                    }
                )
                remaining -= connected
        initial["不可分成分"] = rebuilt
