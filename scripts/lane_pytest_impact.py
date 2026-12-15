"""レーンの範囲試験を、developのCIが残したtestscopeの記録からCIと同じ選定で選んで実行する。  pyfltr: allow-comment

ジョブ（`pytest-root`・`pytest-toolkit`）ごとに、全分割のtestscopeの記録（成果物）がそろう最も新しいdevelopのpushのCIを
HEADの祖先から探し、分割の記録をまとめて`scripts/ci_pytest_select.py`で影響する試験を選ぶ。
記録がそろわないジョブだけは全件を対象にし、両ジョブの対象をまとめて1回のpytestで実行する。
名前やimportの見当では、試験補助を経て変更したモジュールを使う試験を漏らす（c1a8e1dの漏れ）ため、実行時の依存の記録を使う。

終了コード: 0は選んだ試験が成功したか影響する試験がない、1は試験の失敗、3は全件が必要
（どのジョブにも記録が無い・記録の形式が違う・範囲を限定できない変更。理由と次の操作を標準エラーへ出す）、2は使い方の誤り。
"""

import argparse
import dataclasses
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import tomllib
from collections.abc import Mapping

from agent_toolkit._common import process_tree

FULL_RUN_EXIT = 3
# `ci.yaml`の`pytest-root`・`pytest-toolkit`の分割と対象。違いは`lane_pytest_impact_test.py`が検出する。  pyfltr: allow-comment
ROOT_PATHSPEC = (
    "*_test.py",
    "test_*.py",
    ":!:agent-toolkit/**",
    ":!:agent-toolkit-codex/**",
    ":!:pytools/dirsize_browser_test.py",
)
_RUN_SEARCH_LIMIT = 30
_COMMAND_TIMEOUT = 120
_NEXT_STEP = (
    "次の操作: 範囲を狭めずに、`uv run --frozen python scripts/ci_candidate.py <統合先の完全OID>`で候補のCI全体を通すか、"
    "手元で`make test`を実行する。"
)


@dataclasses.dataclass(frozen=True)
class Shard:
    """CIのpytestの1分割と、その記録の成果物名。  pyfltr: allow-comment"""

    job: str
    index: int
    count: int

    @property
    def artifact(self) -> str:
        return f"{self.job}-testscope-{self.index}-of-{self.count}"

    @property
    def spec(self) -> str:
        return f"{self.index}/{self.count}"


SHARDS = (
    Shard("pytest-root", 1, 2),
    Shard("pytest-root", 2, 2),
    Shard("pytest-toolkit", 1, 6),
    Shard("pytest-toolkit", 2, 6),
    Shard("pytest-toolkit", 3, 6),
    Shard("pytest-toolkit", 4, 6),
    Shard("pytest-toolkit", 5, 6),
    Shard("pytest-toolkit", 6, 6),
)
JOBS = tuple(dict.fromkeys(shard.job for shard in SHARDS))


class FullRunRequired(Exception):
    """記録からどのジョブの範囲も選べず、全件が必要。  pyfltr: allow-comment"""


def _run(argv: list[str], *, cwd: pathlib.Path, timeout: float = _COMMAND_TIMEOUT) -> str:
    completed = process_tree.run_with_timeout(
        argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False, timeout=timeout
    )
    if completed.returncode:
        detail = (completed.stderr.strip() or completed.stdout.strip()) or f"終了コード{completed.returncode}"
        raise FullRunRequired(f"{' '.join(argv[:3])} が失敗: {detail}")
    return completed.stdout


def targets(root: pathlib.Path, job: str) -> list[str]:
    """ジョブの選定の範囲の試験ファイル。CIと同じ指定で作業ツリーから集める。  pyfltr: allow-comment"""
    if job == "pytest-toolkit":
        return ["agent-toolkit"]
    return [path for path in _run(["git", "ls-files", "-z", "--", *ROOT_PATHSPEC], cwd=root).split("\0") if path]


def jobs_with_records(root: pathlib.Path, run_id: int) -> list[str]:
    """CIのrunに、期限内の全分割の記録がそろうジョブを返す。  pyfltr: allow-comment"""
    artifacts = json.loads(
        _run(["gh", "api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/artifacts?per_page=100"], cwd=root)
    )
    names = {item["name"] for item in artifacts["artifacts"] if not item["expired"]}
    return [job for job in JOBS if all(shard.artifact in names for shard in SHARDS if shard.job == job)]


def find_runs(root: pathlib.Path) -> dict[str, tuple[int, str]]:
    """ジョブごとに、全分割の記録を持つ最も新しい祖先のdevelopのpushのCIのrun IDとcommitを返す。  pyfltr: allow-comment

    一部の分割の失敗や取消で片方のジョブの記録だけが欠けたrunも、もう片方のジョブには使う。
    """
    runs = json.loads(
        _run(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "ci.yaml",
                "--branch",
                "develop",
                "--event",
                "push",
                "--json",
                "databaseId,headSha,status",
                "--limit",
                str(_RUN_SEARCH_LIMIT),
            ],
            cwd=root,
        )
    )
    found: dict[str, tuple[int, str]] = {}
    for run in runs:
        if run["status"] != "completed":
            continue
        ancestor = process_tree.run_with_timeout(
            ["git", "merge-base", "--is-ancestor", run["headSha"], "HEAD"],
            cwd=root,
            capture_output=True,
            check=False,
            timeout=_COMMAND_TIMEOUT,
        )
        if ancestor.returncode:
            continue
        for job in jobs_with_records(root, run["databaseId"]):
            found.setdefault(job, (run["databaseId"], run["headSha"]))
        if len(found) == len(JOBS):
            return found
    if not found:
        raise FullRunRequired(
            f"HEADの祖先で全分割のtestscopeの記録を持つdevelopのCIが直近{_RUN_SEARCH_LIMIT}件に無い（記録が無いか期限切れ）"
        )
    return found


def download(root: pathlib.Path, runs: Mapping[str, tuple[int, str]], destination: pathlib.Path) -> None:
    """ジョブごとに選んだrunから、そのジョブの全分割の記録を`destination/<成果物名>/`へ取得する。  pyfltr: allow-comment"""
    for run_id in dict.fromkeys(run_id for run_id, _ in runs.values()):
        argv = ["gh", "run", "download", str(run_id), "--dir", str(destination)]
        for shard in SHARDS:
            if shard.job in runs and runs[shard.job][0] == run_id:
                argv += ["--name", shard.artifact]
        _run(argv, cwd=root, timeout=600)


def _testscope_requirement(root: pathlib.Path) -> str:
    groups = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["dependency-groups"]
    return next(item for item in groups["pytest-impact"] if item.startswith("testscope"))


def install_testscope(root: pathlib.Path, destination: pathlib.Path, *, base: Mapping[str, str] | None = None) -> pathlib.Path:
    """testscopeだけを`destination`へ入れ、`with_testscope`へ渡す置き場所を返す。  pyfltr: allow-comment

    依存のpytestはプロジェクトの環境にあるため`--no-deps`で本体だけを入れる。
    """
    completed = process_tree.run_with_timeout(
        ["uv", "pip", "install", "--quiet", "--no-deps", "--target", str(destination), _testscope_requirement(root)],
        cwd=root,
        env=None if base is None else dict(base),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=_COMMAND_TIMEOUT,
    )
    if completed.returncode:
        raise FullRunRequired(f"testscopeを入れられない（終了{completed.returncode}）: {completed.stderr.strip()}")
    return destination


def with_testscope(
    site: pathlib.Path, *command: str, base: Mapping[str, str] | None = None
) -> tuple[list[str], dict[str, str]]:
    """選定と実行の起動形と環境を返す。testscopeの置き場所を足し、自動の選定は止める。  pyfltr: allow-comment

    testscopeはエージェントのpytestで選定を自動で始めるため、仮想環境へ入れず`install_testscope`の置き場所を
    `PYTHONPATH`の先頭へ足す。CIはtestscopeを入れて記録を作るので、`importorskip("testscope")`を持つ試験も選ばれる。
    実行側もtestscopeを読めないと、その試験が収集されず明示したnodeが`found no collectors`で失敗する。
    `uv run --with`の一時環境は`sys.executable`の隣のツールや開発用の依存を欠き、それらを使う試験が失敗するため使わない。
    """
    environ = dict(os.environ if base is None else base)
    environ["PYTHONPATH"] = os.pathsep.join(item for item in (str(site), environ.get("PYTHONPATH", "")) if item)
    environ["TESTSCOPE"] = "off"
    return ["uv", "run", "--frozen", *command], environ


def merge_records(directories: list[pathlib.Path], destination: pathlib.Path) -> None:
    """同じcommitで記録した分割の記録を、分割なしの1つの記録へまとめる。  pyfltr: allow-comment

    分割は`test_durations.json`の所要で試験を配るため、試験を足すと多くの試験が別の分割へ移り、
    分割ごとの記録との照合では移った試験がすべて未記録として選ばれる。まとめた記録を分割なしで照合して避ける。
    """
    maps = [json.loads((directory / "map.json").read_text(encoding="utf-8")) for directory in directories]
    first = maps[0]
    keys = ("version", "commit", "python", "snap")
    if any(any(mapping.get(key) != first.get(key) for key in keys) for mapping in maps[1:]):
        raise FullRunRequired("分割の記録の版・commit・Python・内容の記録が一致しない")
    index: dict[str, int] = {}
    tests: dict[str, list[int]] = {}
    pkgs: dict[str, str] = {}
    durations: dict[str, float] = {}
    for mapping in maps:
        for node, ids in mapping["tests"].items():
            tests[node] = [index.setdefault(mapping["deps"][i], len(index)) for i in ids]
        pkgs.update(mapping.get("pkgs") or {})
        durations.update(mapping.get("dur") or {})
    deps = sorted(index, key=index.__getitem__)
    boundaries = [json.loads((directory / "boundary.json").read_text(encoding="utf-8")) for directory in directories]
    if any(boundary.get("version") != boundaries[0].get("version") for boundary in boundaries):
        raise FullRunRequired("分割の記録の届かない子プロセスの記録の版が一致しない")
    nodes = sorted({node for boundary in boundaries for node in boundary["nodes"]})
    destination.mkdir(parents=True)
    merged = {**first, "deps": deps, "tests": tests, "pkgs": pkgs, "dur": durations}
    (destination / "map.json").write_text(json.dumps(merged), encoding="utf-8")
    (destination / "boundary.json").write_text(json.dumps({**boundaries[0], "nodes": nodes}), encoding="utf-8")
    shutil.copyfile(directories[0] / "modes.json", destination / "modes.json")


def select(root: pathlib.Path, records: pathlib.Path, site: pathlib.Path) -> list[str]:
    """ジョブごとに分割の記録をまとめてCIと同じ選定を行い、pytestへ渡す指定を重複なく返す。  pyfltr: allow-comment

    記録がそろわないジョブは、nodeの代わりにそのジョブの試験の範囲（ファイルかディレクトリ）の全体を返す。
    前提を確かめた後に`site`へtestscopeを入れる。呼出元は同じ`site`を実行にも使う。
    """
    files = ("map.json", "boundary.json", "modes.json")
    missing = [shard for shard in SHARDS if not all((records / shard.artifact / name).is_file() for name in files)]
    full_jobs = {shard.job for shard in missing}
    if len(full_jobs) == len(JOBS):
        raise FullRunRequired(f"{', '.join(shard.artifact for shard in missing)}の記録が無い")
    scope = root / ".testscope"
    if scope.exists():
        raise FullRunRequired(f"作業ツリーに既存の{scope}がある。退避か削除をしてから再実行する")
    python, env = with_testscope(install_testscope(root, site), "python")
    nodes: dict[str, None] = {}
    try:
        for job in JOBS:
            if job in full_jobs:
                print(f"{job}: 使えるrunか記録に全分割がそろわないため、このジョブは全件を対象にする", file=sys.stderr)
                nodes.update(dict.fromkeys(targets(root, job)))
                continue
            try:
                merge_records([records / shard.artifact for shard in SHARDS if shard.job == job], scope)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                raise FullRunRequired(f"{job}の記録の形式が違う: {error!r}") from error
            completed = process_tree.run_with_timeout(
                [*python, "scripts/ci_pytest_select.py", *targets(root, job)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            shutil.rmtree(scope)
            sys.stderr.write(f"{job}: {completed.stderr}")
            if completed.returncode == FULL_RUN_EXIT:
                raise FullRunRequired(f"{job}の選定が全件を求めた")
            if completed.returncode:
                raise FullRunRequired(f"{job}の選定が終了{completed.returncode}で失敗")
            nodes.update(dict.fromkeys(line for line in completed.stdout.splitlines() if line))
    finally:
        if scope.exists():
            shutil.rmtree(scope)
    return list(nodes)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-id", type=int, help="記録を取るdevelopのCIのrun。省略時はジョブごとにHEADの祖先で最も新しいもの")
    parser.add_argument("--records", type=pathlib.Path, help="取得済みの記録のディレクトリ（成果物名ごとの下位ディレクトリ）")
    parser.add_argument("--select-only", action="store_true", help="選んだ試験の指定を標準出力へ出し、pytestを実行しない")
    args = parser.parse_args(argv)
    root = pathlib.Path.cwd()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="lane-pytest-impact-") as work:
        try:
            records = args.records
            if records is None:
                if args.run_id is None:
                    runs = find_runs(root)
                else:
                    runs = {job: (args.run_id, "指定") for job in jobs_with_records(root, args.run_id)}
                    if not runs:
                        raise FullRunRequired(f"run {args.run_id}に全分割の記録がそろうジョブが無い")
                records = pathlib.Path(work) / "records"
                download(root, runs, records)
                for job, (run_id, sha) in runs.items():
                    print(f"影響選択: {job}はdevelop CI run {run_id}（{sha}）の記録を使う", file=sys.stderr)
            site = pathlib.Path(work) / "testscope"
            selected = select(root, records, site)
        except FullRunRequired as error:
            print(f"影響選択: 全件が必要（{error}）\n{_NEXT_STEP}", file=sys.stderr)
            return FULL_RUN_EXIT
        print(
            f"影響選択: {len(selected)}件の指定を選択（全件のジョブはファイルかディレクトリの単位。"
            f"取得と選定{time.monotonic() - started:.1f}秒）",
            file=sys.stderr,
        )
        if args.select_only:
            sys.stdout.write("".join(f"{node}\n" for node in selected))
            return 0
        if not selected:
            return 0
        node_file = pathlib.Path(work) / "selected"
        node_file.write_text("".join(f"{node}\n" for node in selected), encoding="utf-8")
        junit = pathlib.Path(work) / "junit.xml"
        pytest, env = with_testscope(site, "pytest", "--maxfail=0", f"--junitxml={junit}", f"@{node_file}")
        code = process_tree.run_with_timeout(pytest, cwd=root, env=env, check=False).returncode
        golden = ["uv", "run", "--frozen", "python", "scripts/golden_paths.py", "check-junit", str(junit)]
        golden_code = process_tree.run_with_timeout([*golden, "--selected", str(node_file)], cwd=root, check=False).returncode
        print(f"影響選択: 取得・選定・実行の合計{time.monotonic() - started:.1f}秒", file=sys.stderr)
        return 1 if code or golden_code else 0


if __name__ == "__main__":
    sys.exit(main())
