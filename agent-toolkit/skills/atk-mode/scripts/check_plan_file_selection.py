from __future__ import annotations

import collections
import pathlib
import re

import yaml
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._atk.wi.constants import WI_TYPE_AWI, is_detailed, normalized_wi_type, requires_detail_for_plan
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import structure
from check_plan_prior_handoffs import resolved_wis

# 選定結果のdecisionが既存計画での再開を示すキーと、行を省略した場合に使う値
# （`atk run-script pick-wi-check -- --help`）。
_RESUME_POSITION_KEY = "再開位置"


_RESUME_POSITION_NONE = "なし"


def _resume_has_plan(value: object, name: str) -> bool:
    candidate = _selection.resume_plan_path(value)
    if candidate is None:
        return False
    try:
        if not pathlib.Path(candidate).expanduser().is_absolute() and not pathlib.PureWindowsPath(candidate).is_absolute():
            candidate = _plan_locations.PORTABLE_PLAN_PREFIX + _plan_locations.relative_resume_plan_path(candidate).as_posix()
        path = _plan_locations.resolve_plan_file(candidate)
        metadata, errors = structure.parse_plan_metadata(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    return not errors and metadata is not None and any(awi == name for awi, _ in metadata.related_wi)


def _check_lane_selection(
    plans: tuple[tuple[pathlib.Path | None, str], ...],
    selection_file: pathlib.Path,
    lane: str,
    prior_plans: tuple[pathlib.Path, ...],
    work_dir: pathlib.Path,
    added_wi: tuple[str, ...] = (),
    starting_wi: tuple[str, ...] = (),
    *,
    plan_paths: tuple[pathlib.Path, ...] = (),
    private_notes: pathlib.Path | str | None = None,
) -> list[str]:
    """選定済みWI集合と人間由来行の根拠が計画の集合に対応するか確かめる。  pyfltr: allow-comment

    計画と比べる集合は、指定レーンが担当する未統合の選定結果のうち、`再開位置`を持たない項目とする。
    計画は詳細化の要否によらずレーンの対象WIを全て列挙する。
    `added_wi`は、作業を伴う回答済みUWIの詳細化で新しく作り、計画の一覧へ加えたAWIで、比べる集合へ加える。
    旧欄名で書かれた選定結果も`agent_toolkit._plan.selection`で新しい欄名へそろえて読む。
    再開位置を持つ項目は再開位置が指す既存計画で続け、新しい計画の対象にしないためである。
    不一致は、割り当てた要求を実行とレビューへ渡せない致命的な問題としてerrorにする。
    `plans`は今回確かめる計画（初回に分割した計画の集合では全件）の本文と、診断の先頭に付けるパスの組とする。
    1件だけを確かめる場合はパスを`None`にして従来と同じ診断を返す。
    """
    selection = yaml.safe_load(selection_file.read_text(encoding="utf-8"))
    items = _selection.decisions(selection)
    if items is None:
        raise ValueError(f"選定結果の`{_selection.DECISIONS_KEY}`がYAMLの配列ではない")
    lane_awis: list[str] = []
    expected: list[str] = []
    integrated: set[str] = set()
    resumed: set[str] = set()
    resumed_with_plan: set[str] = set()
    handed_off_here: set[str] = set()
    handed_off: set[str] = set()
    for decision in items:
        if (
            not isinstance(decision, dict)
            or not isinstance(decision.get(_selection.LANE_KEY), str)
            or not isinstance(decision.get(_selection.WI_KEY), str)
        ):
            raise ValueError(f"選定結果の項目に`{_selection.WI_KEY}`または`{_selection.LANE_KEY}`がない")
        member_lane, name = decision[_selection.LANE_KEY], decision[_selection.WI_KEY]
        owns = _selection.lane_owns(decision, member_lane)
        if not owns:
            handed_off.add(name)
        if member_lane != lane:
            continue
        lane_awis.append(name)
        if decision.get(_selection.INTEGRATION_STATE_KEY) == _selection.INTEGRATED:
            integrated.add(name)
            continue
        if not owns:
            handed_off_here.add(name)
            continue
        resume = decision.get(_RESUME_POSITION_KEY, _RESUME_POSITION_NONE)
        if resume != _RESUME_POSITION_NONE:
            resumed.add(name)
            if prior_plans and _resume_has_plan(resume, name):
                resumed_with_plan.add(name)
            continue
        expected.append(name)
    if not lane_awis:
        raise ValueError(f"選定結果にレーンがない: {lane}")
    if len(lane_awis) != len(set(lane_awis)):
        raise ValueError(f"選定結果のレーンにWIが重複する: {lane}")
    if invalid_added := sorted(integrated.intersection(added_wi)):
        return [f"--added-wiへこのレーンの統合済みWIを指定できない: {invalid_added}"]
    if invalid_added := sorted(handed_off.intersection(added_wi)):
        return [f"--added-wiへ統括に観測を移管したWIを指定できない: {invalid_added}"]
    if invalid_added := sorted(resumed.intersection(added_wi)):
        return [f"--added-wiへ既存の作業として再開するWIを指定できない: {invalid_added}"]
    planned = {
        name
        for _label, text in plans
        if (metadata := structure.parse_plan_metadata(text)[0]) is not None
        for name, _summary in metadata.related_wi
    }
    if reclaimed := sorted(handed_off_here.intersection(planned | set(starting_wi))):
        return [
            f"公開後の観測を統括へ移したWIは新しい計画の対象にできない: {reclaimed}。"
            "再実装が要るなら`atk run-script pick-wi-check`の`--reopen-wi`で元レーンへ戻してから同じ照合を再実行し、"
            "観測だけなら計画から外す。選定原本を手で書き換えない"
        ]
    prior_only = integrated | handed_off_here | resumed_with_plan
    if starting_wi:
        if outside := sorted(set(starting_wi) - set(expected)):
            return [f"--starting-wiへこのレーンの新規計画の対象ではないWIを指定できない: {outside}"]
        prior_only.update(set(expected) - set(starting_wi))
        expected = list(starting_wi)
    expected.extend(name for name in added_wi if name not in expected)
    if not expected:
        return [
            f"レーン{lane}に新しい計画の対象となるWIが無い。再開位置が指す既存計画で続けるか、"
            "統合状態と公開後の観測担当を確かめる"
        ]

    return _check_wi_selection(
        plans,
        tuple(expected),
        f"レーン{lane}の選定結果",
        prior_plans,
        work_dir,
        prior_only,
        require_in_current=bool(starting_wi),
        lane=lane,
        plan_paths=plan_paths,
        private_notes=private_notes,
        starting_wis=frozenset(starting_wi),
    )


def related_wi_bodies(text: str, private_notes: pathlib.Path | str | None) -> list[str]:
    metadata, metadata_errors = structure.parse_plan_metadata(text)
    if metadata_errors or metadata is None:
        return []
    root = _plan_locations.private_notes_root(private_notes)
    if not root.is_dir():
        root = None
    bodies: list[str] = []
    for name, _summary in metadata.related_wi:
        source = _plan_locations.find_wi_source(name, root) if root is not None else None
        parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8")) if source is not None else None
        if parsed is not None:
            bodies.append(parsed[1])
    return bodies


RUNTIME_IMPACT_LABEL = "基盤の影響範囲"
RUNTIME_IMPACT_ITEMS = ("変わる事実", "保持先", "書き手", "利用入口", "失敗後の再開")
_RUNTIME_IMPACT_ITEM = re.compile(r"^\s*[-*]\s*(?P<label>[^:：]+?)\s*[:：]\s*(?P<value>.*)$")


def runtime_impact_problems(text: str) -> list[str]:
    """`基盤の影響範囲:`の欄が全項目を持つか確かめ、足りない項目を返す。  pyfltr: allow-comment

    欄は行頭の`基盤の影響範囲:`と、続く箇条書きの`- <項目>: <内容>`で書く。複数あれば1つが揃えばよい。
    記載の正しさと利用入口の網羅は形式では保証せず、実行レビューが候補HEADの入口と照らす。
    """
    lines = text.splitlines()
    missing_sets: list[list[str]] = []
    for index, line in enumerate(lines):
        if line.strip().lstrip("-* ").rstrip() not in (f"{RUNTIME_IMPACT_LABEL}:", f"{RUNTIME_IMPACT_LABEL}："):
            continue
        filled: set[str] = set()
        for item in lines[index + 1 :]:
            match = _RUNTIME_IMPACT_ITEM.match(item)
            if match is None:
                break
            if match.group("value").strip():
                filled.add(match.group("label").strip())
        missing = [label for label in RUNTIME_IMPACT_ITEMS if label not in filled]
        if not missing:
            return []
        missing_sets.append(missing)
    items = "、".join(RUNTIME_IMPACT_ITEMS)
    if not missing_sets:
        return [
            f"基盤コードを変える計画の`{RUNTIME_IMPACT_LABEL}:`の欄が対象WIの本文にも引き継ぎ記録にもない。"
            f"詳細化するWIの本文（詳細化しないWIは--handoff-fileの引き継ぎ記録）へ、行頭の`{RUNTIME_IMPACT_LABEL}:`と"
            f"続く箇条書きで{items}を書き、同じ引数でもう一度確かめる"
        ]
    fewest = min(missing_sets, key=len)
    return [
        f"`{RUNTIME_IMPACT_LABEL}:`の欄に内容のある項目が足りない: {'、'.join(fewest)}。"
        f"各項目を`- <項目>: <内容>`で欄の直後の箇条書きへ書き、同じ引数でもう一度確かめる"
    ]


def wi_list_target_checks(
    text: str,
    private_notes: pathlib.Path | str | None,
    agent_rule_paths: tuple[str, ...],
    handoff_texts: tuple[str, ...],
    *,
    runtime_change: bool = False,
) -> tuple[list[str], list[str]]:
    """WIリスト形式の計画が列挙したWIの本文を読み、実装の着手前に要る検査を当てる。  pyfltr: allow-comment

    計画は本文を持たないため、計画本文に当てていた検査を一覧のWI本文の連結へ向ける。
    計画で印を要する起票元だけを検査する。本文の置換は計画とは別の検査が扱う。
    選定結果を使わないため、選定の無い協調モードの計画にも同じ検査が働く。
    """
    metadata, metadata_errors = structure.parse_plan_metadata(text)
    if metadata_errors or metadata is None:
        return [], []
    root = _plan_locations.private_notes_root(private_notes)
    if not root.is_dir():
        root = None
    errors: list[str] = []
    bodies: list[str] = []
    unmarked: list[str] = []
    for name, _summary in metadata.related_wi:
        source = _plan_locations.find_wi_source(name, root) if root is not None else None
        parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8")) if source is not None else None
        if parsed is None:
            errors.append(f"計画の対象WIを取得できない: {name}。`atk wi show {name} --pull`で取得してから再実行する")
            continue
        data, body = parsed
        bodies.append(body)
        if (
            normalized_wi_type(data.get("type")) == WI_TYPE_AWI
            and requires_detail_for_plan(data.get("source"))
            and not is_detailed(data)
        ):
            unmarked.append(name)
    if unmarked:
        errors.append(
            f"詳細化が要るAWIに詳細化済みの印が無い: {', '.join(unmarked)}。"
            "`atk wi edit --detail`（回答から作るAWIは`atk wi add --detailed --hold`）で詳細化を保存してから実装に着手する"
        )
    joined = "\n".join((*bodies, *handoff_texts))
    errors.extend(
        f"返却予定のエージェント向け文書のパスが計画の対象WIの本文にも引き継ぎ記録にもない: {relative}。"
        "詳細化するWIでは本文へ、詳細化しないWIでは--handoff-fileの引き継ぎ記録へ明記し、同じ一覧でもう一度確かめる"
        for relative in agent_rule_paths
        if relative not in joined
    )
    if runtime_change:
        errors.extend(runtime_impact_problems(joined))
    return errors, []


def _check_wi_selection(
    plans: tuple[tuple[pathlib.Path | None, str], ...],
    expected: tuple[str, ...],
    selection_label: str,
    prior_plans: tuple[pathlib.Path, ...],
    work_dir: pathlib.Path,
    prior_only: set[str] | None = None,
    *,
    require_in_current: bool = False,
    lane: str | None = None,
    plan_paths: tuple[pathlib.Path, ...] = (),
    private_notes: pathlib.Path | str | None = None,
    starting_wis: frozenset[str] = frozenset(),
) -> list[str]:
    errors: list[str] = []
    duplicate_expected = sorted({name for name in expected if expected.count(name) > 1})
    if duplicate_expected:
        errors.append(f"期待WIが重複する: {duplicate_expected}。比較元の各WIを1回ずつ指定する")
    related: list[tuple[str, str]] = []
    current_members: dict[pathlib.Path, frozenset[str]] = {}
    for index, (label, text) in enumerate(plans):
        metadata, metadata_errors = structure.parse_plan_metadata(text)
        if metadata_errors:
            errors.extend(_labeled(label, error) for error in metadata_errors)
            continue
        if metadata is not None:
            related.extend(metadata.related_wi)
            if index < len(plan_paths):
                current_members[plan_paths[index]] = frozenset(name for name, _ in metadata.related_wi)
    if errors and len(plans) == 1:
        return errors
    current_names = {name for name, _summary in related}
    current_counts = collections.Counter(name for name, _ in related)
    prior_indices: dict[str, list[int]] = collections.defaultdict(list)
    for index, prior_plan in enumerate(prior_plans):
        if not prior_plan.is_absolute():
            raise ValueError(f"先行計画は絶対パスで指定する: {prior_plan}")
        prior_text = prior_plan.read_text(encoding="utf-8")
        prior_metadata, prior_errors = structure.parse_plan_metadata(prior_text)
        if prior_errors or prior_metadata is None:
            errors.extend(f"先行計画{prior_plan}: {error}" for error in prior_errors or ["計画メタ情報がない"])
            continue
        declared = prior_metadata.values.get("対象リポジトリ")

        if declared is None or pathlib.Path(declared).expanduser().resolve() != work_dir.resolve():
            errors.append(
                f"先行計画の対象リポジトリが異なる: {prior_plan}。"
                f"宣言={prior_metadata.values.get('対象リポジトリ')}、--work-dir={work_dir.resolve()}。"
                "先行計画の選択が違う場合は--prior-planへ同じ対象の計画を指定する。"
                "実行場所が違う場合は--work-dirへ対象worktreeを指定する。"
                "宣言自体が誤っている場合は先行計画の対象リポジトリを修正して再実行する"
            )
        for name, _summary in prior_metadata.related_wi:
            prior_indices[name].append(index)
        related.extend(prior_metadata.related_wi)
    counts = collections.Counter(filename for filename, _summary in related)
    resolved: set[str] = set()
    if lane is not None and not errors:
        resolved, handoff_errors = resolved_wis(
            plan_paths,
            prior_plans,
            prior_indices,
            current_names,
            lane,
            private_notes,
            current_counts=current_counts,
            current_members=current_members,
            starting_wis=starting_wis,
        )
        errors.extend(handoff_errors)
    duplicates = sorted(name for name, count in counts.items() if count > 1 and name not in resolved)
    if duplicates:
        errors.append(f"計画間で関連WIが重複する: {duplicates}")
    actual = set(counts)
    missing = sorted(set(expected) - (current_names if require_in_current else actual))
    allowed_in_prior = (prior_only or set()) - current_names
    extra = sorted(actual - set(expected) - allowed_in_prior)
    if missing or extra:
        errors.append(
            f"関連WIと{selection_label}が一致しない: 欠落={missing}, 余剰={extra}。"
            "計画メタ情報の`関連WI`を、比較元の全計画対象へそろえる"
        )

    for label, text in plans:
        errors.extend(_labeled(label, error) for error in _missing_human_reasons(text))
    return errors


def _labeled(label: pathlib.Path | None, message: str) -> str:
    return message if label is None else f"{label}: {message}"


def _validate_expected_wi(expected_wi: tuple[str, ...], selection_file: pathlib.Path | None, lane: str | None) -> None:
    if expected_wi and (selection_file is not None or lane is not None):
        raise ValueError("--expected-wiは--selection-file・--laneと同時指定できない。比較元を1方式で指定する")
    invalid = [name for name in expected_wi if re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md", name) is None]
    if invalid:
        raise ValueError(f"期待WIのファイル名が不正: {invalid}。--expected-wiへyyyymmdd-hhmmss-nnn.md形式で指定する")


def _missing_human_reasons(text: str) -> list[str]:
    headings = structure.extract_headings(text)
    section_index = structure.find_heading_index(headings, 2, structure.PLAN_H2_ACTION)
    if section_index is None:
        return []
    start, end = structure.heading_subtree_range(headings, section_index)
    lines = structure.lines_within(list(structure.iter_markdown_body_lines(text)), start, end)
    errors: list[str] = []
    for table in structure.extract_tables(lines):
        if table.header != structure.PLAN_HUMAN_ACTION_TABLE_HEADER:
            continue
        for index, row in enumerate(table.rows):
            if len(row) != len(table.header):
                continue
            origin = row[table.header.index("由来")]
            if (origin.startswith("人間由来のWI (") or origin == "ユーザー指示") and row[
                table.header.index("根拠")
            ].strip() in {"", "-"}:
                errors.append(
                    f"人間由来行の根拠がない: {table.row_location(index)}。"
                    "`根拠`列へ原文の要求単位ごとの分解と、各単位を実施範囲へ採るか外すかを書く"
                )
    return errors
