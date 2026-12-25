import argparse
import dataclasses
import enum
import importlib
import itertools
import os
import pathlib
import subprocess
import sys
import time

from agent_toolkit._common import process_tree, short_pytest
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import interleaving_mutants, interleaving_properties
from pyfltr.command import execution_slot

ROOT = pathlib.Path(__file__).resolve().parents[1]
TIMEOUT_SECONDS = 600


@dataclasses.dataclass(frozen=True)
class Case:
    path: str
    check: interleaving_mutants.Mutants
    mutant: interleaving_mutants.Mutant
    properties: tuple[interleaving_properties.Property, ...]

    def argv(self) -> list[str]:
        targets = [f"{self.path}::{test}" for test in self.mutant.tests] or [self.path]
        # 変異で探索が広がった試験を通常の1件ごとの上限で打ち切らず、試験全体の上限に合わせる。
        # 検出には違反が1件あればよいので、最初に落ちた試験で終える。 pyfltr: allow-comment(判断の理由)
        options = ["-s", "-n0", "-x", "-p", "no:cacheprovider", f"--timeout={TIMEOUT_SECONDS}"]
        return [sys.executable, "-m", "pytest", *options, *targets]

    def environment(self) -> dict[str, str]:
        return {**os.environ, **self.check.extended, self.check.variable: self.mutant.name}


def collect() -> tuple[Case, ...]:
    package = ROOT / "agent-toolkit"
    cases = []
    for path in sorted((package / "agent_toolkit").rglob("*_interleaving_test.py")):
        module = importlib.import_module(".".join(path.relative_to(package).with_suffix("").parts))
        check, properties = module.MUTANTS, module.MUTANTS.properties(module)
        cases += [Case(path.relative_to(ROOT).as_posix(), check, mutant, properties) for mutant in check.mutants]
    return tuple(cases)


class Verdict(enum.StrEnum):
    DETECTED = "検出"
    MISSED = "未検出"
    INCONCLUSIVE = "判定不能"


def judge(mutant: interleaving_mutants.Mutant, returncode: int | None, output: str) -> tuple[Verdict, str]:
    if returncode is None:
        return Verdict.INCONCLUSIVE, f"{TIMEOUT_SECONDS}秒以内に試験が終わらなかった"
    if interleaving_mutants.MissingTarget.__name__ in output:
        return Verdict.INCONCLUSIVE, "差し替え先か試験が見つからない（改名・削除に変異の定義が追従していない）"
    if f"{interleaving_mutants.APPLIED}: {mutant.name}" not in output:
        return Verdict.INCONCLUSIVE, f"変異が適用されなかった（終了コード{returncode}）"
    if returncode == 0:
        return Verdict.MISSED, "変異を当てても試験が通った"
    if returncode != 1:
        return Verdict.INCONCLUSIVE, f"試験の失敗でなく終了コード{returncode}で終わった"
    if mutant.violation not in output:
        return Verdict.INCONCLUSIVE, f"期待する性質の違反（{mutant.violation}）が出力にない（別の理由で失敗した）"
    return Verdict.DETECTED, ""


def _run(case: Case) -> tuple[int | None, str]:
    try:
        completed = process_tree.run_with_timeout(
            case.argv(),
            cwd=ROOT,
            env=case.environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        return None, (error.output or b"").decode("utf-8", "replace")
    return completed.returncode, completed.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="総当たり試験へ既知の誤りを適用し、検出できるかを確かめる。")
    parser.add_argument("names", nargs="*", help="当てる変異の名前（省略時はすべて）")
    parser.add_argument(
        "--list", action="store_true", help="変異を当てずに、試験ごとの性質と害、変異の名前・ねらい・期待する違反を出す"
    )
    parser.add_argument("--file", action="append", help="この名前で終わる試験のファイルだけを対象にする（複数指定できる）")
    args = parser.parse_args(argv)
    cases = collect()
    unknown = sorted(set(args.names) - {case.mutant.name for case in cases})
    if unknown:
        parser.error(Check.MISTAKE.explain(f"定義されていない変異: {', '.join(unknown)}"))
    selected = [
        case
        for case in cases
        if (not args.names or case.mutant.name in args.names) and (not args.file or case.path.endswith(tuple(args.file)))
    ]
    if not selected:
        files = " ".join(sorted({case.path for case in cases}))
        parser.error(Check.MISTAKE.explain(f"指定に当たる変異がない。試験のファイル: {files}"))
    if args.list:
        for path, group in itertools.groupby(selected, key=lambda case: case.path):
            chosen = list(group)
            print(path)
            for item in chosen[0].properties:
                print(f"  性質「{item.name}」: {item.keeps} → 害: {item.harm}")
            for case in chosen:
                print(f"  変異{case.mutant.name}: {case.mutant.aim} → {case.mutant.violation}")
        return 0
    if short_pytest.ancestor_slot_directory() is not None:
        return _check_mutants(selected)
    with short_pytest.hold(
        label="interleaving-mutants", on_wait=_notify_slot_wait, directory=short_pytest.exhaustive_lock_dir()
    ):
        return _check_mutants(selected)


def _notify_slot_wait(_owner: execution_slot.SlotOwner | None) -> None:
    print("総当たり試験の実行枠が空くまで待ちます。時間上限は変異を当てた試験の開始から数えます。", file=sys.stderr, flush=True)


def _check_mutants(selected: list[Case]) -> int:
    missed = inconclusive = 0
    started = time.monotonic()
    for case in selected:
        begun = time.monotonic()
        try:
            returncode, output = _run(case)
        except OSError as error:
            verdict, reason, output = Verdict.INCONCLUSIVE, f"試験を起動できなかった: {error}", ""
        else:
            verdict, reason = judge(case.mutant, returncode, output)
        seconds = time.monotonic() - begun
        if verdict is Verdict.DETECTED:
            print(f"検出: {case.path} {case.mutant.name}（{seconds:.1f}秒）", flush=True)
            continue
        if verdict is Verdict.MISSED:
            missed += 1
            title = "総当たり試験が変異を検出できない"
        else:
            inconclusive += 1
            title = "総当たり試験の結果を判定できない"
        if output:
            print(output, flush=True)
        print(f"::error file={case.path},title={title}::{case.path}の変異{case.mutant.name}: {reason}", flush=True)
    print(
        f"変異{len(selected)}件、未検出{missed}件、判定不能{inconclusive}件、実行時間{time.monotonic() - started:.1f}秒",
        flush=True,
    )
    if missed:
        print("次の操作: 未検出の試験と変異を、試験のファイルのMUTANTSと、対応するスキルの「追従」に従って直す。", flush=True)
    if inconclusive:
        print(
            "次の操作: 判定不能の理由と試験の出力を確認し、実行を妨げた原因を直して該当の変異をもう一度確かめる。", flush=True
        )
    if missed or inconclusive:
        print(Check.MISTAKE, file=sys.stderr)
    return int(bool(missed or inconclusive))


if __name__ == "__main__":
    sys.exit(main())
