"""フック・CLI・管理サービスの仕事量を、時間に左右されない回数で数える性能回帰検査の計測部。

数えるのは、ファイルを開いた回数（`/proc`以外）、ディレクトリの列挙の回数と列挙した項目数、子プロセスの生成の回数と、
Linuxの`/proc`のうち自プロセス以外（ホスト全体の走査）を開いた回数・列挙した回数である。
自プロセスの`/proc/self`の読み取りはスレッド数で揺れるため、別プロセスの入口では数えず、同じプロセス内の操作では記録だけする。Pythonの監査フック（`sys.addaudithook`）で数えるので、
ホストの負荷や速さに左右されず、同じ入力なら同じ値になる。時間は参考として別に記録する。

別プロセスの入口は、`sitecustomize`を置いたディレクトリを`PYTHONPATH`の先頭へ足して起動し、
起動されたPythonのプロセスごとに数えた結果をファイルへ書かせて合計する。子のPythonにも同じ環境が届けば数え、
届かない子（`PYTHONPATH`を外す起動やPython以外のプログラム）は、親が生成した回数としてだけ数える。
同じプロセス内の操作（管理サービスの起動・イベントなど）は`work_scenarios.py`を別プロセスで起動して数える。
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import statistics
import subprocess
import time
from collections.abc import Mapping, Sequence

COUNT_KEYS = ("open", "open_import", "open_proc", "list", "list_import", "list_proc", "list_entries", "spawn")
"""監査フックで数える、時間とホストの負荷に左右されない仕事量の項目。"""

_ENVIRONMENT_KEYS = ("open_import", "list_import")
"""件数ではなく実行環境（`.pyc`の有無など）で決まる項目。基点との比較だけに使う。  pyfltr: allow-comment"""

PROBE_DIR_ENV = "AGENT_TOOLKIT_WORK_PROBE_DIR"
"""数えた結果を書くディレクトリ。設定された時だけ`sitecustomize`が監査フックを入れる。"""

_SITECUSTOMIZE = """
import os as _os

if _os.environ.get("{env}"):
    import atexit as _atexit
    import json as _json
    import sys as _sys
    import time as _time

    _counts = {{
        "open": 0,
        "open_import": 0,
        "open_proc": 0,
        "list": 0,
        "list_import": 0,
        "list_proc": 0,
        "list_entries": 0,
        "spawn": 0,
    }}
    _inside = []
    _directory = _os.environ["{env}"]
    _started = _time.perf_counter()

    def _from_import():
        try:
            name = _sys._getframe(2).f_code.co_filename.replace("\\\\", "/")
            return name.startswith("<frozen importlib") or "/importlib/metadata/" in name
        except ValueError:
            return False

    def _proc_kind(value):
        try:
            text = _os.fsdecode(value) if isinstance(value, (str, bytes)) else ""
        except Exception:
            return None
        if text != "/proc" and not text.startswith("/proc/"):
            return None
        for prefix in ("/proc/%d" % _os.getpid(), "/proc/self", "/proc/thread-self"):
            if text == prefix or text.startswith(prefix + "/"):
                return "self"
        return "host"

    def _flush():
        path = _os.path.join(_directory, "%d-%d.json" % (_os.getpid(), _time.monotonic_ns()))
        with open(path, "w", encoding="utf-8") as handle:
            _json.dump(dict(_counts, seconds=_time.perf_counter() - _started, argv=_sys.argv[:4]), handle)

    def _hook(event, args):
        if _inside:
            return
        if event == "open":
            kind = _proc_kind(args[0]) if args else None
            if kind == "host":
                _counts["open_proc"] += 1
            elif kind is None:
                _counts["open_import" if _from_import() else "open"] += 1
        elif event in ("os.listdir", "os.scandir"):
            if _inside:
                return
            target = args[0] if args else "."
            kind = _proc_kind(target)
            if kind == "self":
                return
            if kind == "host":
                _counts["list"] += 1
                _counts["list_proc"] += 1
            elif _from_import():
                _counts["list_import"] += 1
            else:
                _counts["list"] += 1
                if isinstance(target, (str, bytes, _os.PathLike)):
                    _inside.append(True)
                    try:
                        _counts["list_entries"] += len(_os.listdir(target))
                    except OSError:
                        pass
                    finally:
                        _inside.pop()
        elif event in ("subprocess.Popen", "os.posix_spawn", "os.fork", "os.system", "os.spawn", "os.startfile"):
            _counts["spawn"] += 1
        elif event == "os.exec":
            _counts["spawn"] += 1
            _flush_once()

    _flushed = []

    def _flush_once():
        if not _flushed:
            _flushed.append(True)
            _flush()

    def _reset_in_child():
        # forkした子は親の計数をコピーして持つため、子の仕事だけを数え直す。
        global _started
        for _key in _counts:
            _counts[_key] = 0
        _flushed.clear()
        _started = _time.perf_counter()

    _sys.addaudithook(_hook)
    _atexit.register(_flush_once)
    _os.register_at_fork(after_in_child=_reset_in_child)
"""


@dataclasses.dataclass(frozen=True)
class Work:
    """1回の入口の実行で数えた仕事量。`processes`は数えられたPythonのプロセス数。"""

    open: int
    open_import: int
    open_proc: int
    list: int
    list_import: int
    list_proc: int
    list_entries: int
    spawn: int
    processes: int
    seconds: float

    def counts(self) -> dict[str, int]:
        """時間に左右されない仕事量。起動されたPythonのプロセス数（子孫の生成）を含む。"""
        return {key: getattr(self, key) for key in (*COUNT_KEYS, "processes")}


class MissingMeasurement(AssertionError):
    """入口が数えた結果を残さなかった。必須の測定の欠落として不合格にする。"""


def _sitecustomize(directory: pathlib.Path) -> pathlib.Path:
    folder = directory / "probe-site"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sitecustomize.py").write_text(_SITECUSTOMIZE.format(env=PROBE_DIR_ENV), encoding="utf-8")
    return folder


def run(
    argv: Sequence[str],
    *,
    workdir: pathlib.Path,
    env: Mapping[str, str],
    cwd: pathlib.Path,
    stdin: str | None = None,
    timeout: float = 120,
    expect_returncode: int | None = 0,
) -> Work:
    """入口を別プロセスで起動し、生成されたPythonのプロセス全体の仕事量を合計する。"""
    output = workdir / f"probe-{time.monotonic_ns()}"
    output.mkdir(parents=True)
    site = _sitecustomize(workdir)
    environment = dict(env)
    environment[PROBE_DIR_ENV] = str(output)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(site), environment.get("PYTHONPATH", "")]))
    started = time.perf_counter()
    result = subprocess.run(  # noqa: S603
        list(argv),
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        cwd=cwd,
        check=False,
        timeout=timeout,
    )
    seconds = time.perf_counter() - started
    if expect_returncode is not None and result.returncode != expect_returncode:
        raise MissingMeasurement(
            f"入口が終了コード{result.returncode}で終わった: {list(argv)[:4]}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
        )
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
    if not records:
        raise MissingMeasurement(f"入口のプロセスが数えた結果を残さなかった: {list(argv)[:4]}")
    total = {key: sum(int(record[key]) for record in records) for key in COUNT_KEYS}
    return Work(**total, processes=len(records), seconds=seconds)


@dataclasses.dataclass(frozen=True)
class Verdict:
    ok: bool
    detail: str


Series = Mapping[int, Mapping[str, float]]
"""規模（件数）ごとの仕事量。"""

_BYTE_SLACK = 4096
_ENVIRONMENT_RATIO = 3.0
"""基点との比較で`_ENVIRONMENT_KEYS`に許す倍率。  pyfltr: allow-comment

`.pyc`を作り直した実行では、importの`open`が約2.3倍になる（2026-12-08の模擬で582回が1332回）。
これを許しつつ、読み込むモジュールが大きく増える退行は止める。
"""
_STRICT = ("spawn", "processes", "list_proc")
"""基点より1つでも増えたら止める項目。子孫の生成とホスト全体のプロセスの走査（`/proc`直下などの列挙）。"""


def _slack(key: str, slack: int) -> float:
    """項目ごとの許容差。バイト数は書式の小さな揺れを許し、回数は`slack`回までを許す。"""
    return _BYTE_SLACK if key.endswith("_bytes") else slack


def _judged(row: Mapping[str, float]) -> list[str]:
    """判定に使う決定的な項目。CPU時間とI/O回数は参考値として記録だけする。"""
    return [key for key in row if key in COUNT_KEYS or key in ("processes", "read_bytes", "write_bytes")]


def judge_constant(series: Series, *, slack: int = 2, allow: Sequence[str] = ()) -> Verdict:
    """無関係な件数を増やしても仕事量が増えないこと（全件の走査・子の生成の混入がないこと）を判定する。

    `slack`は、件数と無関係に揺れうる小さな差（一時ファイルの名前の衝突回避など）を許す回数である。
    `allow`は、入口の機能に必要で件数に比例してよい項目（期限の候補を探すディレクトリ1つの列挙など）である。
    """
    sizes = sorted(series)
    smallest, largest = series[sizes[0]], series[sizes[-1]]
    grown = {
        key: (smallest[key], largest[key])
        for key in _judged(smallest)
        if key not in allow and key not in _ENVIRONMENT_KEYS and largest[key] - smallest[key] > _slack(key, slack)
    }
    return Verdict(not grown, f"件数{sizes}の仕事量 {[dict(series[size]) for size in sizes]}、増えた項目 {grown}")


def judge_linear(series: Series, *, ratio: float = 1.5, slack: int = 4) -> Verdict:
    """必要な全件の処理（件数に比例する仕事）は許し、1件あたりの増分が規模とともに伸びる（二次以上）ことを検出する。

    小→中の1件あたりの増分に対し、中→大の1件あたりの増分が`ratio`倍を超えた項目を不合格にする。
    """
    sizes = sorted(series)
    if len(sizes) < 3:
        raise ValueError("線形の判定には3段階の規模が要る")
    small, middle, large = (series[size] for size in sizes[-3:])
    first = sizes[-2] - sizes[-3]
    second = sizes[-1] - sizes[-2]
    worse = {}
    for key in _judged(small):
        if key in _ENVIRONMENT_KEYS:
            continue
        before = max(0.0, middle[key] - small[key]) / first
        after = max(0.0, large[key] - middle[key]) / second
        if after > before * ratio + _slack(key, slack) / second:
            worse[key] = (round(before, 2), round(after, 2))
    return Verdict(not worse, f"件数{sizes}の仕事量 {[dict(series[size]) for size in sizes]}、1件あたりの増分の伸び {worse}")


def judge_against_base(base: Series, candidate: Series, *, ratio: float = 1.25, slack: int = 4) -> Verdict:
    """同じ件数での単価の悪化（基点の版より仕事量が意味のある幅で多い）を検出する。

    基点と候補を同じ合成環境で数えた結果を、規模ごとに比べる。子孫の生成（`spawn`・`processes`）は1つでも増えれば
    不合格にする。ホスト全体の`/proc`の列挙（`list_proc`）も同じく1回の増加で止める。基点にない項目は比べない（旧版の起動不能や計測項目の追加を退行に数えない）。
    """
    worse = {}
    for size in sorted(set(base) & set(candidate)):
        for key in _judged(candidate[size]):
            if key not in base[size]:
                continue
            before, after = base[size][key], candidate[size][key]
            factor = _ENVIRONMENT_RATIO if key in _ENVIRONMENT_KEYS else ratio
            allowed = before if key in _STRICT else before * factor + _slack(key, slack)
            if after > allowed:
                worse[f"{key}@{size}"] = (before, after)
    return Verdict(not worse, f"基点 {dict(base)}、候補 {dict(candidate)}、悪化した項目 {worse}")


def judge_time(base: Sequence[float], candidate: Sequence[float], *, ratio: float = 1.5, slack: float = 0.0) -> Verdict:
    """交互に測った基点と候補の時間から、同じ負荷の下での単価の悪化を判定する。

    基点の反復の揺れ（最大/最小）を見積もり、候補の中央値が基点の中央値の`ratio`倍と揺れの大きい方を超えたときだけ
    不合格にする。別の負荷で両方が遅くなった場合は比が変わらないため合格する。
    `slack`は、1回が短い入口でスケジューリングの遅れを許す絶対の差（秒）である。
    """
    if len(base) < 2 or len(candidate) < 2:
        raise ValueError("時間の判定には揺れを見積もる2回以上の反復が要る")
    base_median, candidate_median = statistics.median(base), statistics.median(candidate)
    noise = max(base) / max(min(base), 1e-9)
    limit = base_median * max(ratio, noise) + slack
    return Verdict(
        candidate_median <= limit,
        f"基点 {[round(value, 3) for value in base]}（揺れ{noise:.2f}倍）、候補 {[round(value, 3) for value in candidate]}、"
        f"上限 {limit:.3f}秒",
    )


def judge_rate(counts: Mapping[str, float], seconds: float, budgets: Mapping[str, float]) -> Verdict:
    """常駐する周期処理の、監視時間あたりの仕事量を予算と比べる（ホスト全体の走査の頻度の回帰を検出する）。"""
    rates = {key: counts[key] / seconds for key in budgets}
    over = {key: round(rate, 2) for key, rate in rates.items() if rate > budgets[key]}
    return Verdict(not over, f"{seconds}秒の仕事量 {dict(counts)}、毎秒 {rates}、予算 {dict(budgets)}、超過 {over}")
