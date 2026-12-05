"""追跡ファイルの量を検査し、上限超過時だけ削減を求める。  pyfltr: allow-comment

コードとテストはファイルごとの行数、スキルの文書はスキル単位の総量（SKILL.mdとreferences配下の
Markdownの合計バイト数）で測る。スキルの上限は`scripts/skill_budgets.json`の`targets`（無ければ`default`）で、
目標を超えているスキルだけを`allowances`に載せて一時的に許容する。許容値は減らすか外す変更だけを受け付ける。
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

from agent_toolkit._git import command as git_command

from pytools._internal.common import format_cli_error

BUDGET_BASE_ENV = "DOTFILES_FILE_LINES_BASE"
OTHER_LIMIT = 1000
OTHER_AFTER_CLEANUP = 600
BUDGETS_PATH = "scripts/skill_budgets.json"
DEFAULT_SKILL_BUDGET = 40_000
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


def _budgets(text: str | None) -> tuple[int, dict[str, int], dict[str, int]]:
    if text is None:
        return DEFAULT_SKILL_BUDGET, {}, {}
    data = json.loads(text)
    return int(data.get("default", DEFAULT_SKILL_BUDGET)), dict(data.get("targets", {})), dict(data.get("allowances", {}))


def _budgets_at(root: pathlib.Path, revision: str) -> str | None:
    result = git_command.run(
        ["-C", str(root), "show", f"{revision}:{BUDGETS_PATH}"], capture_output=True, check=False, timeout=60
    )
    return result.stdout.decode("utf-8") if result.returncode == 0 else None


def _skill_of(path: str, skills: Iterable[str]) -> str | None:
    if not path.endswith(MARKDOWN_SUFFIXES):
        return None
    for skill in skills:
        if path == f"{skill}/SKILL.md" or path.startswith(f"{skill}/references/"):
            return skill
    return None


def _allowance_diagnostics(previous: dict[str, int], current: dict[str, int]) -> list[str]:
    return [
        f"{BUDGETS_PATH}:1: error: 許容一覧の{skill}を{previous.get(skill, 'なし')}から{value}バイトへ増やしている。"
        "次の操作: 許容値は減らすか外す変更だけにし、超過分は文書から削除する。"
        for skill, value in sorted(current.items())
        if value > previous.get(skill, -1)
    ]


def _skill_diagnostics(
    totals: dict[str, int],
    budgets: tuple[int, dict[str, int], dict[str, int]],
    changed: set[str] | None,
    skills: set[str] | None,
) -> list[str]:
    default, targets, allowances = budgets
    diagnostics = (
        [
            f"{BUDGETS_PATH}:1: error: 許容一覧の{skill}に対応するスキル（{skill}/SKILL.md）が無い。"
            "次の操作: 許容一覧からこのスキルを外す。"
            for skill in sorted(allowances.keys() - skills)
        ]
        if skills is not None
        else []
    )
    for skill, total in sorted(totals.items()):
        target = targets.get(skill, default)
        allowance = allowances.get(skill)
        limit = max(target, allowance or 0)
        if total > limit:
            if changed is not None and not any(_skill_of(path, (skill,)) for path in changed):
                print(f"{skill}: 統合前から変わらない文書量の上限超過（{total}バイト、上限{limit}バイト）")
                continue
            diagnostics.append(
                f"{skill}/SKILL.md:1: error: スキルの文書量{total}バイトが上限{limit}バイト（目標{target}バイト）を超えている。"
                "次の操作: ファイルを分けずに削除する。"
                "CLIの仕様の写しは--helpと入力検査へ任せ、同じ規則の再掲と上位の原則から導ける細則を消す。"
            )
        elif allowance is not None and total <= target:
            diagnostics.append(
                f"{BUDGETS_PATH}:1: error: {skill}は目標{target}バイト以下（{total}バイト）に収まった。"
                "次の操作: 許容一覧からこのスキルを外す。"
            )
        elif allowance is not None:
            print(f"{skill}: 目標{target}バイトを{total - target}バイト超過（一時許容{allowance}バイト）")
    return diagnostics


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
        previous = _budgets_at(root, base or "HEAD")
        if previous is None and base is not None:
            print(f"{base}に{BUDGETS_PATH}が無いため、許容値の増額の検査を省いた（予算の初回導入）")
        elif previous is not None and budget_text is not None:
            diagnostics += _allowance_diagnostics(_budgets(previous)[2], budgets[2])
        wanted = set(selected) if selected else None
        wanted_skills = None if wanted is None else {skill for path in wanted if (skill := _skill_of(path, skills))}
        totals: dict[str, int] = {}
        for relative in names:
            path = root / relative
            if path.is_symlink() or not path.is_file():
                continue
            skill = _skill_of(relative, skills)
            if skill is not None:
                if wanted_skills is None or skill in wanted_skills:
                    totals[skill] = totals.get(skill, 0) + path.stat().st_size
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
        diagnostics += _skill_diagnostics(totals, budgets, changed, set(skills) if wanted_skills is None else None)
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
