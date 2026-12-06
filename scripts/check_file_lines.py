"""追跡ファイルの量を検査し、上限超過時だけ削減を求める。  pyfltr: allow-comment

コードとテストはファイルごとの行数で測る。スキルの文書は、起動のたびに読むSKILL.md本体のバイト数と、
SKILL.mdとreferences配下のMarkdownの合計バイト数を分けて測る（`scripts/skill_budgets.json`）。
本体は`body_default`を上限とし、超えている既存の本体だけを`body_allowances`で一時的に許容する。
合計は`targets`（無ければ`default`）を目標とし、目標以上の増減は止めずに警告し、目標の2倍を超えた時だけ止める。
2倍を超えている既存のスキルだけを`allowances`で一時的に許容する。許容値は減らすか外す変更だけを受け付ける。
比較元に許容一覧が無い初回は、許容値を比較元での実測以下に限る（新しい超過を許容値で取り込ませない）。
"""

import argparse
import io
import json
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Iterable
from typing import NamedTuple

from agent_toolkit._git import command as git_command

from pytools._internal.common import format_cli_error

BUDGET_BASE_ENV = "DOTFILES_FILE_LINES_BASE"
OTHER_LIMIT = 1000
OTHER_AFTER_CLEANUP = 600
BUDGETS_PATH = "scripts/skill_budgets.json"
DEFAULT_SKILL_BUDGET = 40_000
DEFAULT_BODY_BUDGET = 16_000
HARD_LIMIT_FACTOR = 2
MARKDOWN_SUFFIXES = (".md", ".md.tmpl")


def _affects_all_paths(path: str) -> bool:
    return pathlib.PurePosixPath(path).name == ".gitattributes" or path in {
        "pyproject.toml",
        "scripts/check_file_lines.py",
        BUDGETS_PATH,
    }


def _git(root: pathlib.Path, *arguments: str, data: bytes | None = None) -> bytes:
    result = git_command.run(["-C", str(root), *arguments], input=data, capture_output=True, check=False, timeout=60)
    if result.returncode:
        decoded = subprocess.CompletedProcess(
            result.args, result.returncode, result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace")
        )
        raise ValueError(f"Gitの照会に失敗: {format_cli_error(decoded)}")
    return result.stdout


def _selected_paths(root: pathlib.Path, directory: pathlib.Path, files: list[pathlib.Path]) -> tuple[str, ...] | None:
    relative = tuple(pathlib.Path(os.path.abspath(directory / path)).relative_to(root).as_posix() for path in files)
    return None if any(_affects_all_paths(path) for path in relative) else relative


def _integration_changes(root: pathlib.Path, base: str) -> set[str] | None:
    if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", base):
        raise ValueError("統合先の基点に完全なcommit OIDを指定する")
    diff = _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{base}^{{commit}}", "--")
    changed = set(map(os.fsdecode, diff.split(b"\0")[:-1]))
    return None if any(_affects_all_paths(path) for path in changed) else changed


class Budgets(NamedTuple):
    default: int = DEFAULT_SKILL_BUDGET
    targets: dict[str, int] = {}
    allowances: dict[str, int] = {}
    body_default: int = DEFAULT_BODY_BUDGET
    body_allowances: dict[str, int] = {}
    declares_body_allowances: bool = False


def _budgets(text: str | None) -> Budgets:
    if text is None:
        return Budgets()
    data = json.loads(text)
    return Budgets(
        int(data.get("default", DEFAULT_SKILL_BUDGET)),
        dict(data.get("targets", {})),
        dict(data.get("allowances", {})),
        int(data.get("body_default", DEFAULT_BODY_BUDGET)),
        dict(data.get("body_allowances", {})),
        "body_allowances" in data,
    )


def _budgets_at(root: pathlib.Path, revision: str) -> str | None:
    result = git_command.run(
        ["-C", str(root), "show", f"{revision}:{BUDGETS_PATH}"], capture_output=True, check=False, timeout=60
    )
    return result.stdout.decode("utf-8") if result.returncode == 0 else None


def _has_commit(root: pathlib.Path, revision: str) -> bool:
    result = git_command.run(
        ["-C", str(root), "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"],
        capture_output=True,
        check=False,
        timeout=60,
    )
    return result.returncode == 0


def _skill_of(path: str, skills: Iterable[str]) -> str | None:
    if not path.endswith(MARKDOWN_SUFFIXES):
        return None
    for skill in skills:
        if path == f"{skill}/SKILL.md" or path.startswith(f"{skill}/references/"):
            return skill
    return None


def _skill_sizes_at(root: pathlib.Path, revision: str, skills: Iterable[str]) -> tuple[dict[str, int], dict[str, int]]:
    totals: dict[str, int] = {}
    bodies: dict[str, int] = {}
    for entry in _git(root, "ls-tree", "-r", "-l", "-z", f"{revision}^{{tree}}").split(b"\0"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        mode, _, _, size = meta.split()
        relative = os.fsdecode(name)
        skill = _skill_of(relative, skills)
        if skill is None or mode == b"120000":
            continue
        totals[skill] = totals.get(skill, 0) + int(size)
        if relative == f"{skill}/SKILL.md":
            bodies[skill] = int(size)
    return totals, bodies


def _allowance_diagnostics(
    previous: Budgets | None, current: Budgets, revision: str, measured: tuple[dict[str, int], dict[str, int]]
) -> list[str]:
    diagnostics = []
    for label, before, after, sizes in (
        ("許容一覧", previous.allowances if previous else None, current.allowances, measured[0]),
        (
            "本体の許容一覧",
            previous.body_allowances if previous and previous.declares_body_allowances else None,
            current.body_allowances,
            measured[1],
        ),
    ):
        for skill, value in sorted(after.items()):
            if before is not None and value > before.get(skill, -1):
                diagnostics.append(
                    f"{BUDGETS_PATH}:1: error: {label}の{skill}を{before.get(skill, 'なし')}から{value}バイトへ増やしている。"
                    "次の操作: 許容値は減らすか外す変更だけにし、超過分は文書から削除する。"
                )
            elif before is None and value > sizes.get(skill, 0):
                diagnostics.append(
                    f"{BUDGETS_PATH}:1: error: {label}の{skill}を初回に{value}バイトとしているが、"
                    f"比較元{revision}での実測は{sizes.get(skill, 0)}バイト。"
                    "次の操作: 初回の許容値は比較元の実測以下にし、新しい超過分は文書から削除する。"
                )
    return diagnostics


def _unchanged(changed: set[str] | None, skill: str, *, body: bool) -> bool:
    if changed is None:
        return False
    return f"{skill}/SKILL.md" not in changed if body else not any(_skill_of(path, (skill,)) for path in changed)


def _body_diagnostics(bodies: dict[str, int], budgets: Budgets, changed: set[str] | None) -> list[str]:
    diagnostics = []
    for skill, size in sorted(bodies.items()):
        allowance = budgets.body_allowances.get(skill)
        limit = max(budgets.body_default, allowance or 0)
        if size > limit:
            if _unchanged(changed, skill, body=True):
                print(f"{skill}/SKILL.md: 統合前から変わらない本体の上限超過（{size}バイト、上限{limit}バイト）")
                continue
            diagnostics.append(
                f"{skill}/SKILL.md:1: error: SKILL.md本体{size}バイトが上限{limit}バイト"
                f"（目標{budgets.body_default}バイト）を超えている。"
                "次の操作: 起動のたびに読む必要の無い記述を、条件付きで読む参照資料へ移すか削除する。"
            )
        elif allowance is not None and size <= budgets.body_default:
            diagnostics.append(
                f"{BUDGETS_PATH}:1: error: {skill}/SKILL.mdは目標{budgets.body_default}バイト以下（{size}バイト）に収まった。"
                "次の操作: 本体の許容一覧からこのスキルを外す。"
            )
    return diagnostics


def _skill_diagnostics(
    totals: dict[str, int],
    previous: dict[str, int],
    budgets: Budgets,
    changed: set[str] | None,
) -> list[str]:
    diagnostics = []
    for skill, total in sorted(totals.items()):
        target = budgets.targets.get(skill, budgets.default)
        allowance = budgets.allowances.get(skill)
        ceiling = target * HARD_LIMIT_FACTOR
        limit = max(ceiling, allowance or 0)
        if total > limit:
            if _unchanged(changed, skill, body=False):
                print(f"{skill}: 統合前から変わらない文書量の上限超過（{total}バイト、上限{limit}バイト）")
                continue
            diagnostics.append(
                f"{skill}/SKILL.md:1: error: スキルの文書量{total}バイトが上限{limit}バイト"
                f"（目標{target}バイトの{HARD_LIMIT_FACTOR}倍か許容値）を超えている。"
                "次の操作: ファイルを分けずに削除する。"
                "CLIの仕様の写しは--helpと入力検査へ任せ、同じ規則の再掲と上位の原則から導ける細則を消す。"
            )
        elif allowance is not None and total <= ceiling:
            diagnostics.append(
                f"{BUDGETS_PATH}:1: error: {skill}は目標の{HARD_LIMIT_FACTOR}倍{ceiling}バイト以下（{total}バイト）に収まった。"
                "次の操作: 許容一覧からこのスキルを外す。"
            )
        elif total >= target:
            delta = total - previous.get(skill, 0)
            if delta == 0:
                print(f"{skill}: 目標{target}バイト以上で{total}バイト（比較元から増減なし）")
                continue
            print(
                f"{skill}/SKILL.md:1: warning: スキルの文書量{total}バイトが目標{target}バイト以上"
                f"（超過{total - target}バイト、比較元から{delta:+}バイト、{limit}バイトを超えると止まる）。"
                "次の操作: 他の資料と同じ規則の再掲と、上位の原則から導ける細則を削る。"
            )
    return diagnostics


def _stale_allowances(budgets: Budgets, skills: set[str]) -> list[str]:
    return [
        f"{BUDGETS_PATH}:1: error: {label}の{skill}に対応するスキル（{skill}/SKILL.md）が無い。"
        f"次の操作: {label}からこのスキルを外す。"
        for label, allowances in (("許容一覧", budgets.allowances), ("本体の許容一覧", budgets.body_allowances))
        for skill in sorted(allowances.keys() - skills)
    ]


def check_repository(
    directory: pathlib.Path,
    files: list[pathlib.Path] | None = None,
    *,
    integration_base: str | None = None,
    budget_base: str | None = None,
) -> int:
    try:
        root = pathlib.Path(os.fsdecode(_git(directory, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        changed = _integration_changes(root, integration_base) if integration_base is not None else None
        selected = _selected_paths(root, directory, files) if files else ()
        tracked = _git(root, "--literal-pathspecs", "ls-files", "-z", "--")
        attributes = _git(root, "check-attr", "-z", "--stdin", "linguist-generated", "linguist-vendored", data=tracked)
        fields = attributes.split(b"\0")
        excluded = {
            fields[index]
            for index in range(0, len(fields) - 1, 3)
            if fields[index + 2] not in (b"unspecified", b"unset", b"false")
        }
        names = [os.fsdecode(name) for name in tracked.split(b"\0") if name and name not in excluded]
        skills = sorted(
            (str(pathlib.PurePosixPath(name).parent) for name in names if pathlib.PurePosixPath(name).name == "SKILL.md"),
            key=len,
            reverse=True,
        )
        budget_file = root / BUDGETS_PATH
        budget_text = budget_file.read_text(encoding="utf-8") if budget_file.is_file() else None
        budgets = _budgets(budget_text)
        diagnostics = []
        base = integration_base or budget_base
        if base is not None:
            _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        compared = base or ("HEAD" if _has_commit(root, "HEAD") else None)
        measured = _skill_sizes_at(root, compared, skills) if compared else ({}, {})
        if compared is not None and budget_text is not None:
            previous = _budgets_at(root, compared)
            previous_budgets = _budgets(previous) if previous is not None else None
            diagnostics += _allowance_diagnostics(previous_budgets, budgets, compared, measured)
        wanted = set(selected) if selected else None
        wanted_skills = None if wanted is None else {skill for path in wanted if (skill := _skill_of(path, skills))}
        totals: dict[str, int] = {}
        bodies: dict[str, int] = {}
        for relative in names:
            path = root / relative
            if path.is_symlink() or not path.is_file():
                continue
            skill = _skill_of(relative, skills)
            if skill is not None:
                if wanted_skills is None or skill in wanted_skills:
                    size = path.stat().st_size
                    totals[skill] = totals.get(skill, 0) + size
                    if relative == f"{skill}/SKILL.md":
                        bodies[skill] = size
                continue
            if relative.endswith(MARKDOWN_SUFFIXES) or (wanted is not None and relative not in wanted):
                continue
            content = path.read_bytes()
            if b"\0" in content:
                continue
            lines = content.count(b"\n")
            if lines > OTHER_LIMIT:
                if changed is not None and relative not in changed:
                    print(f"{relative}: 統合前から変わらない行数上限超過（{lines}行、上限{OTHER_LIMIT}行）")
                    continue
                diagnostics.append(
                    f"{relative}:1: error: {lines}行が上限{OTHER_LIMIT}行を超えている。次の操作: "
                    f"分割・統合・削除で整理後の行数{OTHER_AFTER_CLEANUP}行以下にする。数行の削除で上限以下へ戻さない。"
                )
        if wanted_skills is None:
            diagnostics += _stale_allowances(budgets, set(skills))
        diagnostics += _body_diagnostics(bodies, budgets, changed)
        diagnostics += _skill_diagnostics(totals, measured[0], budgets, changed)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(
            f"文書量と行数の検査に失敗: {error}。次の操作: Gitの実行環境と作業ツリーの読取権限、"
            f"{BUDGETS_PATH}のJSONを確認して再実行する。",
            file=sys.stderr,
        )
        return 2
    for diagnostic in diagnostics:
        print(diagnostic)
    return 1 if diagnostics else 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--integration-base", metavar="OID", help="統合先の完全OIDから変わらない超過だけを報告に分ける")
    parser.add_argument(
        "--budget-base",
        metavar="OID",
        default=os.environ.get(BUDGET_BASE_ENV) or None,
        help=(
            f"許容値の増額を比べる比較元のcommit。省略時は環境変数{BUDGET_BASE_ENV}、それも無ければHEAD。"
            "--integration-baseの指定時はそちらを使う。CIはPRの基点かpush前のOIDを渡す"
        ),
    )
    parser.add_argument("files", nargs="*", type=pathlib.Path)
    args = parser.parse_args(argv)
    return check_repository(
        pathlib.Path.cwd(), args.files, integration_base=args.integration_base, budget_base=args.budget_base
    )


if __name__ == "__main__":
    raise SystemExit(main())
