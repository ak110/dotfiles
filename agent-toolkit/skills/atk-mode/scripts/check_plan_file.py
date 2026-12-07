"""処理対象WI一覧（frontmatterとH1だけの索引）の構造と、一覧のWIを確かめる。  pyfltr: allow-comment

一覧は対象WIを列挙する内部の索引であり、実装と検収の基準は各WIの本文に置く。
検査は、索引として読めること（形式、対象リポジトリ、WIの実在と詳細化の印）と、
選定結果か期待WIとの対応だけを確かめる。中身の妥当性は実行レビューが確かめる。
"""

from __future__ import annotations

import argparse
import pathlib
import re

import yaml
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._git import command as _git_command
from agent_toolkit._plan import locations, structure
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan.structure.parsing import is_wi_list_plan
from check_plan_file_selection import (
    check_expected_wis,
    check_lane_wis,
    related_wi_bodies,
    runtime_impact_problems,
    wi_list_target_checks,
)

TARGET_REPO_NEXT_ACTION = "計画の対象worktreeから再実行するか、--work-dirへ計画の対象worktreeの絶対パスを指定して再実行する"

_FORMAT_ERROR = (
    "処理対象WI一覧の形式ではない（frontmatterの`launch_route`・`target_repo`・`related_wis`とH1だけを持つ）。"
    "`agent-toolkit/skills/write-plan/references/plan-format.md`「初回起草の雛形」の構成で書き直す"
)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_WI_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")


def _unclosed_fence(lines: list[str]) -> bool:
    marker: str | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if match is None:
            continue
        if marker is None:
            marker = match.group(1)
        elif match.group(1)[0] == marker[0] and len(match.group(1)) >= len(marker) and not match.group(2).strip():
            marker = None
    return marker is not None


def _check_working_plan_filename(plan_path: pathlib.Path, home: pathlib.Path | str | None) -> list[str]:
    roots = tuple(
        locations.working_lists_root(home, directory).resolve(strict=False) for directory in locations.PLAN_DIRECTORIES
    )
    if plan_path.parent.resolve(strict=False) not in roots:
        return []
    try:
        locations.validate_working_plan_relative_path(plan_path.name)
    except ValueError as error:
        return [f"ファイル名が保存工程の受理条件を満たさない: {plan_path.name}: {error}"]
    return []


def _check_target_repo(declared_value: str | None, work_dir: pathlib.Path) -> list[str]:
    if declared_value is None:
        return []
    declared_path = pathlib.Path(declared_value.strip("`")).expanduser()
    if not declared_path.is_absolute():
        declared_path = work_dir / declared_path
    result = _git_command.run(
        ["-C", str(work_dir), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return [result.stderr.strip() or "作業ディレクトリのGitルートを解決できない"]
    actual_root = pathlib.Path(result.stdout.strip()).resolve()
    if declared_path.resolve() != actual_root:
        return [
            f"計画メタ情報の対象リポジトリが作業ディレクトリのGitルートと一致しない: "
            f"計画={declared_path.resolve()}, 実際={actual_root}。" + _next_action.next_action_line(TARGET_REPO_NEXT_ACTION)
        ]
    return []


def check_wi_list_plan(text: str, work_dir: pathlib.Path) -> list[str]:
    metadata, errors = structure.parse_plan_metadata(text)
    if metadata is not None:
        errors.extend(_check_target_repo(metadata.values["対象リポジトリ"], work_dir))
    headings = structure.extract_headings(text)
    body = structure.markdown_body_text(text)
    if len([heading for heading in headings if heading.level == 1]) != 1 or not body.lstrip().startswith("# "):
        errors.append("本文の先頭にH1を1件置く")
    errors.extend(
        f"処理対象WI一覧の見出しはH1だけにする: {'#' * heading.level} {heading.text}。作業の詳細は対象WIの本文へ書く"
        for heading in headings
        if heading.level >= 2
    )
    stray = [line for line in body.splitlines() if line.strip() and not line.startswith("# ")]
    if stray and not any(heading.level >= 2 for heading in headings):
        errors.append("処理対象WI一覧はH1の後に本文を置かない。作業の詳細は対象WIの本文へ書く")
    return errors


def check(
    plan_path: pathlib.Path,
    work_dir: pathlib.Path,
    *,
    private_notes: pathlib.Path | str | None = None,
    home: pathlib.Path | str | None = None,
) -> list[str]:
    text = plan_path.read_text(encoding="utf-8")
    errors = _check_working_plan_filename(plan_path, home)
    if not is_wi_list_plan(text):
        return [*errors, _FORMAT_ERROR]
    if _unclosed_fence(text.splitlines()):
        errors.append("閉じていないMarkdownフェンスがある")
    errors.extend(check_wi_list_plan(text, work_dir))
    errors.extend(wi_list_target_checks(text, private_notes))
    return errors


def check_plan_set(
    plan_paths: tuple[pathlib.Path, ...],
    work_dir: pathlib.Path,
    *,
    private_notes: pathlib.Path | str | None = None,
    home: pathlib.Path | str | None = None,
    selection_file: pathlib.Path | None = None,
    lane: str | None = None,
    expected_wi: tuple[str, ...] = (),
    added_wi: tuple[str, ...] = (),
    agent_rule_paths: tuple[str, ...] = (),
    handoff_texts: tuple[str, ...] = (),
    runtime_change: bool = False,
) -> list[str]:
    if len({path.resolve() for path in plan_paths}) != len(plan_paths):
        raise ValueError("同じ一覧を重複して指定できない")
    if (selection_file is None) != (lane is None):
        raise ValueError("選定結果の出力先ファイルとレーン識別子は組で指定する")
    if expected_wi and selection_file is not None:
        raise ValueError("--expected-wiは--selection-file・--laneと同時指定できない。比較元を1方式で指定する")
    if added_wi and selection_file is None:
        raise ValueError("--added-wiは--selection-file・--laneと組で指定する")
    if invalid := [name for name in (*expected_wi, *added_wi) if _WI_NAME.fullmatch(name) is None]:
        raise ValueError(f"WIのファイル名が不正: {invalid}。yyyymmdd-hhmmss-nnn.md形式で指定する")
    errors: list[str] = []
    related: list[str] = []
    searchable: list[str] = list(handoff_texts)
    for plan_path in plan_paths:
        plan_errors = check(plan_path, work_dir, private_notes=private_notes, home=home)
        errors.extend(plan_errors if len(plan_paths) == 1 else [f"{plan_path}: {error}" for error in plan_errors])
        text = plan_path.read_text(encoding="utf-8")
        metadata, _metadata_errors = structure.parse_plan_metadata(text)
        if metadata is not None:
            related.extend(name for name, _summary in metadata.related_wi)
        searchable.extend(related_wi_bodies(text, private_notes))
    joined = "\n".join(searchable)
    errors.extend(
        f"返却予定のエージェント向け文書のパスが計画の対象WIの本文にも引き継ぎ記録にもない: {relative}。"
        "詳細化するWIでは本文へ、詳細化しないWIでは--handoff-fileの引き継ぎ記録へ明記し、同じ一覧でもう一度確かめる"
        for relative in agent_rule_paths
        if relative not in joined
    )
    if runtime_change:
        errors.extend(runtime_impact_problems(joined))
    if duplicates := sorted({name for name in related if related.count(name) > 1}):
        errors.append(f"一覧の間で対象WIが重複する: {duplicates}")
    if selection_file is not None and lane is not None:
        errors.extend(check_lane_wis(related, selection_file, lane, added_wi))
    if expected_wi:
        errors.extend(check_expected_wis(related, expected_wi))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "plan_file",
        type=pathlib.Path,
        nargs="+",
        metavar="PATH",
        help="処理対象WI一覧の絶対パス。初回に分割した一覧は全件を並べ、1回で確かめる",
    )
    parser.add_argument(
        "--work-dir",
        type=pathlib.Path,
        metavar="DIR",
        default=pathlib.Path.cwd(),
        help="一覧の`target_repo`と一致するかを確かめるGit作業ツリーのパス（省略すると現在のディレクトリを使う）",
    )
    parser.add_argument("--selection-file", type=pathlib.Path, metavar="PATH", help="メインが保存した選定結果の絶対パス")
    parser.add_argument("--lane", help="選定結果内のレーン識別子（lane-NNかlane-<先頭WIのID>）")
    parser.add_argument(
        "--added-wi",
        action="append",
        default=None,
        metavar="WI",
        help="詳細化で新しく作り、一覧へ加えたAWIのファイル名を反復指定する。--selection-file・--laneの照合で選定WIに加えて比べる",
    )
    parser.add_argument(
        "--expected-wi",
        action="append",
        default=None,
        metavar="WI",
        help="選定結果を使わない時に、一覧の対象WIの全件を反復指定する。一覧の対象WIの集合と一致するか確かめる",
    )
    parser.add_argument(
        "--handoff-file",
        action="append",
        default=None,
        type=pathlib.Path,
        metavar="PATH",
        help="詳細化しないWIの判定や`基盤の影響範囲:`を書いた引き継ぎ記録を反復指定する",
    )
    parser.add_argument(
        "--agent-rule-path",
        action="append",
        default=None,
        help="返却予定のエージェント向け文書のリポジトリ相対パス。全件を反復指定し、対象WIの本文か引き継ぎ記録にあるか確かめる",
    )
    parser.add_argument(
        "--runtime-change",
        action="store_true",
        help=(
            "実行基盤のコード（agent_toolkit、スキル付属スクリプト、hook、libexec、pytools）を変える新規の計画で指定する。"
            "対象WIの本文か引き継ぎ記録に、行頭の`基盤の影響範囲:`と続く`- <項目>: <内容>`の箇条書きで"
            "変わる事実、保持先、書き手、利用入口、失敗後の再開が揃うか確かめる"
        ),
    )
    # 撤去したオプション。統合手順に保存済みの検査コマンドを再実行できるよう、受け付けて無視する。  pyfltr: allow-comment
    for retired in ("--starting-wi", "--prior-plan"):
        parser.add_argument(retired, action="append", default=None, help=argparse.SUPPRESS)
    for retired in ("--reject-migration-warnings", "--reject-progress-log-rows"):
        parser.add_argument(retired, action="store_true", help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(argv)
        if args.lane is not None and (
            args.selection_file is None
            or not args.selection_file.is_absolute()
            or _selection.LANE_ID.fullmatch(args.lane) is None
        ):
            raise ValueError("選定結果の出力先ファイルは絶対パス、レーン識別子はlane-NNかlane-<先頭WIのID>で指定する")
        errors = check_plan_set(
            tuple(args.plan_file),
            args.work_dir,
            selection_file=args.selection_file,
            lane=args.lane,
            expected_wi=tuple(args.expected_wi or ()),
            added_wi=tuple(args.added_wi or ()),
            agent_rule_paths=tuple(args.agent_rule_path or ()),
            handoff_texts=tuple(path.read_text(encoding="utf-8") for path in args.handoff_file or ()),
            runtime_change=args.runtime_change,
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as error:
        _next_action.report_failure(
            f"計画を確認するための入力を読み込めない: {error}",
            next_action=(
                "位置引数へ実在するUTF-8の一覧の絶対パスを、`--selection-file`へメインが保存したYAMLの絶対パスを、"
                "`--lane`へ選定のレーン識別子を渡して再実行する"
            ),
        )
        return 2
    if errors:
        _next_action.report_failure(
            "\n".join(errors),
            preview_reason=f"計画に修正が必要な診断が{len(errors)}件ある",
            next_action=(
                "各行の診断に沿って対象を修正し、同じコマンドで確かめる"
                "（形式は`agent-toolkit:write-plan/references/plan-format.md`に従う）"
            ),
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
