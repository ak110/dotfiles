from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass
from typing import Any

from agent_toolkit._common.frontmatter import normalize_newlines, parse_frontmatter
from agent_toolkit._plan.structure.constants import (
    _PLAN_METADATA_CANONICAL_BY_FIELD_ALIAS,
    PLAN_H2_OVERVIEW,
    PLAN_METADATA_BUG_FIELD,
    PLAN_METADATA_DETAIL_FIELD,
    PLAN_METADATA_FALLBACK_H2,
    PLAN_METADATA_H3,
    PLAN_METADATA_MAIN_FIELDS,
    PLAN_METADATA_RELATED_WI_FIELD,
)
from agent_toolkit._plan.structure.markdown import (
    extract_headings,
    heading_subtree_range,
    iter_markdown_body_lines,
    lines_within,
)

BOM = chr(0xFEFF)


def canonical_metadata_field(field: str) -> str:
    return _PLAN_METADATA_CANONICAL_BY_FIELD_ALIAS.get(field, field)


@dataclass(frozen=True)
class PlanMetadata:
    parent: str

    entries: tuple[tuple[str, str], ...]

    values: dict[str, str]

    related_wi: tuple[tuple[str, str], ...]

    base_commit_candidates: tuple[str, ...]


_METADATA_ENTRY_PATTERN = re.compile(r"^- (?P<field>[^:]+):(?: (?P<value>.*?))?\s*$")
_METADATA_RELATED_WI_PATTERN = re.compile(r"^  - (?P<filename>[^:]+):(?: (?P<summary>.*?))?\s*$")
_METADATA_BASE_COMMIT_LINE = re.compile(r"^\s*-\s*(?:ベースコミット|基準コミット):\s*`(?P<oid>[0-9a-fA-F]+)`.*$")


def _strip_backticks(value: str) -> str:
    if len(value) >= 2 and value.startswith("`") and value.endswith("`"):
        return value[1:-1]
    return value


PLAN_METADATA_TOP_PARENT: str = ""


def metadata_parent_label(parent: str) -> str:
    return "H1直下" if parent == PLAN_METADATA_TOP_PARENT else f"`## {parent}`直下"


def _awi_plan_header(content: str) -> dict[str, Any] | None:
    parsed = parse_frontmatter(normalize_newlines(content.lstrip(BOM)))
    if parsed is None or not any(key in parsed[0] for key in ("launch_route", "related_wis", "work_kind")):
        return None
    return parsed[0]


def is_awi_plan(content: str) -> bool:
    return _awi_plan_header(content) is not None


def is_wi_list_plan(content: str) -> bool:
    header = _awi_plan_header(content)
    return header is not None and "work_kind" not in header


def _awi_plan_metadata(header: dict[str, Any], *, any_os_repo: bool = False) -> tuple[PlanMetadata | None, list[str]]:
    route, repo, wis, kind = (header.get(key) for key in ("launch_route", "target_repo", "related_wis", "work_kind"))
    errors = []
    if not isinstance(route, str) or not route.strip():
        errors.append("launch_routeは空でない文字列にする")
    path_types = (pathlib.PurePosixPath, pathlib.PureWindowsPath) if any_os_repo else (pathlib.Path,)
    if not isinstance(repo, str) or not any(path_type(repo).is_absolute() for path_type in path_types):
        errors.append("target_repoは対象リポジトリの絶対パスにする")
    if kind is not None and kind not in ("通常変更", "バグ対応"):
        errors.append("work_kindは通常変更またはバグ対応にする")
    if (
        not isinstance(wis, list)
        or not all(isinstance(name, str) and re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md", name) for name in wis)
        or len(set(wis)) != len(wis)
    ):
        errors.append("related_wisは重複のないWIファイル名のリストにする")
    if errors:
        return None, errors
    assert isinstance(route, str) and isinstance(repo, str) and isinstance(wis, list)
    values = {"起動経路": route, "対象リポジトリ": repo}
    if isinstance(kind, str):
        values["作業種別"] = kind
    return PlanMetadata("", tuple(values.items()), values, tuple((name, "") for name in wis), ()), []


def parse_plan_metadata(content: str, *, any_os_repo: bool = False) -> tuple[PlanMetadata | None, list[str]]:
    """`any_os_repo`は、別のOSのホストで保存した記録を表示する時に指定する。
    費用の集計は、過去の期間の値を変えないように指定しない。 pyfltr: allow-comment(判断の理由)
    """
    header = _awi_plan_header(content)
    if header is not None:
        return _awi_plan_metadata(header, any_os_repo=any_os_repo)
    body = list(iter_markdown_body_lines(content))
    headings = extract_headings(body)
    sections: dict[str, list[int]] = {}
    for index, heading in enumerate(headings):
        if heading.level != 3 or heading.text != PLAN_METADATA_H3:
            continue
        parent = next(
            (candidate.text for candidate in reversed(headings[:index]) if candidate.level == 2),
            "",
        )
        sections.setdefault(parent, []).append(index)

    if PLAN_H2_OVERVIEW in sections:
        parent = PLAN_H2_OVERVIEW
    elif PLAN_METADATA_TOP_PARENT in sections:
        parent = PLAN_METADATA_TOP_PARENT
    else:
        fallback_parents = [name for name in PLAN_METADATA_FALLBACK_H2 if name in sections]
        if not fallback_parents:
            return None, []
        if len(fallback_parents) > 1:
            return None, [f"計画メタ情報の配置が複数のH2に分かれています: {fallback_parents}"]
        parent = fallback_parents[0]

    indices = sections[parent]
    if len(indices) > 1:
        return None, [f"{metadata_parent_label(parent)}の`### {PLAN_METADATA_H3}`が1件ではありません: 実際={len(indices)}件"]

    start, end = heading_subtree_range(headings, indices[0])
    section = lines_within(body, start, end)
    entries: list[tuple[str, str]] = []
    for _lineno, line in section:
        match = _METADATA_ENTRY_PATTERN.fullmatch(line)
        if match is not None:
            entries.append((match.group("field").strip(), match.group("value") or ""))

    related_wi: list[tuple[str, str]] = []
    in_related_wi = False
    for _lineno, line in section:
        entry_match = _METADATA_ENTRY_PATTERN.fullmatch(line)
        if entry_match is not None:
            in_related_wi = canonical_metadata_field(entry_match.group("field").strip()) == PLAN_METADATA_RELATED_WI_FIELD
            continue
        if not in_related_wi:
            continue
        child_match = _METADATA_RELATED_WI_PATTERN.fullmatch(line)
        if child_match is not None:
            related_wi.append((child_match.group("filename").strip(), (child_match.group("summary") or "").strip()))
        elif line.strip():
            in_related_wi = False

    values: dict[str, str] = {}
    conflicts: list[str] = []
    for field, raw_value in entries:
        canonical_field = canonical_metadata_field(field)
        if canonical_field not in (
            *PLAN_METADATA_MAIN_FIELDS,
            PLAN_METADATA_DETAIL_FIELD,
            PLAN_METADATA_BUG_FIELD,
        ):
            continue
        normalized = _strip_backticks(raw_value)
        if canonical_field in values and values[canonical_field] != normalized:
            conflicts.append(f"計画メタ情報の`{canonical_field}`に競合する値があります")
        values.setdefault(canonical_field, normalized)
    base_candidates = [
        match.group("oid") for _lineno, line in section if (match := _METADATA_BASE_COMMIT_LINE.fullmatch(line)) is not None
    ]
    if conflicts:
        return None, conflicts
    return PlanMetadata(parent, tuple(entries), values, tuple(related_wi), tuple(base_candidates)), []


# `(^|/)`接頭辞で先頭一致・任意の親ディレクトリ配下一致の両方を許容する
# （`pretooluse.py`側が絶対パス・tmp_path配下等の任意接頭辞パスを渡す既存挙動を保つ）。
# pyfltr: allow-comment(判断の理由)
AGENT_DOC_TARGET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)agent-toolkit/skills/[^/]+/SKILL\.md$"),
    re.compile(r"(^|/)agent-toolkit/skills/[^/]+/references/.+\.md$"),
    re.compile(r"(^|/)agent-toolkit/skills/[^/]+/roles/.+\.md$"),
    re.compile(r"(^|/)agent-basics/skills/[^/]+/SKILL\.md$"),
    re.compile(r"(^|/)agent-basics/skills/[^/]+/references/.+\.md$"),
    re.compile(r"(^|/)agent-toolkit/agents/.+\.md$"),
    # chezmoi配布元のテンプレート（`<name>.md.tmpl`）も配布先ではエージェント向け文書として読み込まれるため、
    # `.tmpl`終了を受理する。原本側だけが対象から外れると、テンプレートによる規範の改訂を判定できなくなる。
    # pyfltr: allow-comment(判断の理由)
    re.compile(r"(^|/)\.chezmoi-source/dot_config/agent-toolkit/rules/.+\.md(\.tmpl)?$"),
    re.compile(r"(^|/)\.chezmoi-source/dot_agents/skills/.+\.md(\.tmpl)?$"),
    re.compile(r"(^|/)\.chezmoi-source/dot_gemini/(.+/)?skills/.+\.md(\.tmpl)?$"),
    # ユーザーのプロジェクトが直接持つエージェント向け文書。
    # 配布元固有パスだけを対象にすると、プラグインとして配布された先のプロジェクトで改訂を判定できなくなる。
    # pyfltr: allow-comment(判断の理由)
    re.compile(r"(^|/)\.claude/rules/.+\.md$"),
    re.compile(r"(^|/)\.claude/skills/[^/]+/SKILL\.md$"),
    re.compile(r"(^|/)\.claude/skills/[^/]+/references/.+\.md$"),
    re.compile(r"(^|/)\.claude/agents/.+\.md$"),
)


AGENT_DOC_TARGET_BASENAMES: frozenset[str] = frozenset({"AGENTS.md", "CLAUDE.md", "GEMINI.md"})


def is_agent_doc_target_file(file_path: str | pathlib.Path) -> bool:
    """対象集合は`agent-basics:writing-standards`の成果物種別表が定めるエージェント向け文書（`AGENTS.md`・`CLAUDE.md`・`GEMINI.md`・
    ルール・`SKILL.md`・サブエージェント定義・`references/`）とスキルの`roles/`にある役割文書とし、chezmoiの配布元に
    あるルールとスキルも含む。 pyfltr: allow-comment(連動先)
    """
    normalized = str(file_path).replace("\\", "/")
    if not normalized:
        return False
    if any(pat.search(normalized) for pat in AGENT_DOC_TARGET_PATTERNS):
        return True
    return pathlib.Path(normalized).name in AGENT_DOC_TARGET_BASENAMES
