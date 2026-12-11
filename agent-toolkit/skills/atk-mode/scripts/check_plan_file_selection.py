from __future__ import annotations

import pathlib
import re

import yaml
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._atk.wi.constants import WI_TYPE_AWI, is_detailed, normalized_wi_type, requires_detail_for_plan
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import structure


def check_lane_wis(related: list[str], selection_file: pathlib.Path, lane: str, added_wi: tuple[str, ...]) -> list[str]:
    """一覧の対象WIが、選定結果のレーンが担当する未統合のWIと`--added-wi`の範囲にあるか確かめる。  pyfltr: allow-comment

    一覧は索引であり、レーンの全WIを1つの一覧へ載せることは求めない（後から足した計画や見送ったWIがあるため）。
    """
    items = _selection.decisions(yaml.safe_load(selection_file.read_text(encoding="utf-8")))
    if items is None:
        raise ValueError(f"選定結果の`{_selection.DECISIONS_KEY}`がYAMLの配列ではない")
    allowed: set[str] = set(added_wi)
    found = False
    for decision in items:
        if not isinstance(decision, dict) or decision.get(_selection.LANE_KEY) != lane:
            continue
        name = decision.get(_selection.WI_KEY)
        if not isinstance(name, str):
            raise ValueError(f"選定結果の項目に`{_selection.WI_KEY}`がない")
        found = True
        if decision.get(_selection.INTEGRATION_STATE_KEY) != _selection.INTEGRATED and _selection.lane_owns(decision, lane):
            allowed.add(name)
    if not found:
        raise ValueError(f"選定結果にレーンがない: {lane}")
    if not related:
        return [f"一覧に対象WIが無い。レーン{lane}で今回着手するWIを`related_wis`へ書く"]
    if outside := sorted(set(related) - allowed):
        return [
            f"レーン{lane}が担当する未統合のWIでも--added-wiでもない対象WIがある: {outside}。"
            "一覧から外すか、詳細化で作ったAWIなら--added-wiで渡す"
        ]
    return []


def check_expected_wis(related: list[str], expected: tuple[str, ...]) -> list[str]:
    missing = sorted(set(expected) - set(related))
    extra = sorted(set(related) - set(expected))
    if missing or extra:
        return [f"一覧の対象WIと期待WI集合が一致しない: 欠落={missing}, 余剰={extra}。`related_wis`を期待WIへそろえる"]
    return []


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


def wi_list_target_checks(text: str, private_notes: pathlib.Path | str | None) -> list[str]:
    """一覧が列挙したWIの実在と、計画で印を要する起票元のAWIの詳細化済みの印を確かめる。  pyfltr: allow-comment

    選定結果を使わないため、選定のない協調モードの計画にも同じ検査が働く。
    """
    metadata, metadata_errors = structure.parse_plan_metadata(text)
    if metadata_errors or metadata is None:
        return metadata_errors
    root = _plan_locations.private_notes_root(private_notes)
    if not root.is_dir():
        root = None
    errors: list[str] = []
    unmarked: list[str] = []
    for name, _summary in metadata.related_wi:
        source = _plan_locations.find_wi_source(name, root) if root is not None else None
        parsed = _wi_frontmatter.parse_frontmatter(source.read_text(encoding="utf-8")) if source is not None else None
        if parsed is None:
            errors.append(f"計画の対象WIを取得できない: {name}。`atk wi show {name} --pull`で取得してから再実行する")
            continue
        data = parsed[0]
        if (
            normalized_wi_type(data.get("type")) == WI_TYPE_AWI
            and requires_detail_for_plan(data.get("source"))
            and not is_detailed(data)
        ):
            unmarked.append(name)
    if unmarked:
        errors.append(
            f"詳細化が要るAWIに詳細化済みの印が無い: {', '.join(unmarked)}。"
            "`atk wi edit --detail`（回答から作るAWIは`atk wi add --detailed --start-processing`）"
            "で詳細化を保存してから実装に着手する"
        )
    return errors
