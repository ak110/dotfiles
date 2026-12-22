#!/usr/bin/env python3
"""稼働中のホストのCPUの使用を、出どころごとに全量で測る。

負荷を直す前と反映した後に、同じ条件で動かして比べる（`docs/development/design-performance-regression.md`
「稼働中のホストの負荷を直すとき」）。Linuxの`/proc`だけを読み、標準ライブラリだけで動くため、
別のホストでは`ssh <ホスト> 'python3 -I - --windows 5' < scripts/host_load_ledger.py`で測る。
pyfltr: allow-comment
"""

import argparse
import collections
import dataclasses
import io
import json
import os
import pathlib
import re
import sys
import time

_SOURCES = (
    ("atk serve", r"atk\.py serve"),
    ("試験(pytest)", r"(^|[/ ])pytest( |$)|execnet"),
    ("静的検査(pyfltr)", r"pyfltr"),
    ("網羅検査", r"interleaving|/deep[^/ ]*\.py"),
    ("フック", r"agent_toolkit/hook\.py"),
    ("agents_server", r"service\.py [^ ]*agents-server"),
    ("スーパーバイザー", r"process-loop run"),
    ("atk CLI", r"agent_toolkit/atk\.py|scripts/atk( |$)"),
)
"""出どころの名前と、起動コマンドの正規表現。祖先を含めて照合し、上にあるものを優先する。  pyfltr: allow-comment"""
_ENGINES = (("Codex", r"codex.* app-server"), ("Claude", r"(^|/)claude( |$)"))
"""エージェントの本体。祖先の照合はここで止め、その子孫を起動元の道具の分に数えない。  pyfltr: allow-comment"""
_ADOPTER = re.compile(r"(^|/)(systemd|init)( |$)")
"""孤児を引き取って回収するプロセス。孤児のCPUは、動いていた間にそのプロセスの分として数えてある。  pyfltr: allow-comment"""
_SAMPLE_SECONDS = 0.3
_YOUNG_SECONDS = 1.5
"""起動からこの時間は`exec`で起動コマンドが変わりうるため、読み直す。  pyfltr: allow-comment"""
_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

Key = tuple[int, int]
"""PIDと起動時刻。PIDの再利用を見分ける。  pyfltr: allow-comment"""


def source_of(commands: list[str]) -> str:
    for name, pattern in _ENGINES:
        if re.search(pattern, commands[0]):
            return name
    own: list[str] = []
    engine = ""
    for command in commands:
        engine = next((name for name, pattern in _ENGINES if re.search(pattern, command)), "")
        if engine:
            break
        own.append(command)
    for name, pattern in _SOURCES:
        if any(re.search(pattern, command) for command in own):
            return name
    return f"{engine}が動かしたコマンド" if engine else "そのほか"


def _label(command: str) -> str:
    return re.sub(r"[0-9a-f]{8,}[0-9a-f-]*", "ID", re.sub(r"/[^ ]*/", "", command))[:90]


def _read(path: str) -> str:
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


@dataclasses.dataclass(frozen=True)
class _Process:
    start: int
    parent: int
    own: int
    children: int


class Ledger:
    """標本の間に生まれて消えたプロセスの分も、残った祖先の子のCPU時間から数える。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self._commands: dict[Key, tuple[str, float]] = {}
        self._parents: dict[Key, Key] = {}
        self._last = self._scan()
        self.own: collections.Counter[Key] = collections.Counter()
        self.unseen: collections.Counter[Key] = collections.Counter()
        self._balance: dict[Key, int] = {}

    def _scan(self) -> dict[int, _Process]:
        found: dict[int, _Process] = {}
        now = time.monotonic()
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or not (stat := _read(f"/proc/{entry}/stat")):
                continue
            fields = stat[stat.rindex(")") + 2 :].split()
            pid, start = int(entry), int(fields[19])
            found[pid] = _Process(start, int(fields[1]), int(fields[11]) + int(fields[12]), int(fields[13]) + int(fields[14]))
            known = self._commands.get((pid, start))
            if known is None or now - known[1] < _YOUNG_SECONDS:
                command = _read(f"/proc/{entry}/cmdline").replace("\0", " ").strip()
                name = stat[stat.index("(") : stat.rindex(")") + 1]
                self._commands[pid, start] = (command or name)[:400], now if known is None else known[1]
        for pid, process in found.items():
            parent = found.get(process.parent)
            self._parents.setdefault((pid, process.start), (process.parent, parent.start if parent else 0))
        return found

    def sample(self) -> None:
        current = self._scan()

        def survives(pid: int) -> bool:
            return pid in current and current[pid].start == self._last[pid].start

        counted: collections.Counter[int] = collections.Counter()
        for pid, process in self._last.items():
            if survives(pid):
                continue
            ancestor = process.parent
            seen = {pid}
            while ancestor in self._last and ancestor not in seen and not survives(ancestor):
                seen.add(ancestor)
                ancestor = self._last[ancestor].parent
            counted[ancestor] += process.own + process.children
        balances: dict[Key, int] = {}
        for pid, process in current.items():
            before = self._last.get(pid)
            same = before is not None and before.start == process.start
            self.own[pid, process.start] += process.own - (before.own if before and same else 0)
            children = process.children - (before.children if before and same else 0)
            balances[pid, process.start] = self._count_unseen((pid, process.start), children - counted[pid])
        self._balance = balances
        self._last = current

    def _count_unseen(self, key: Key, balance: int) -> int:
        """走査の途中で子が回収されると、子の消滅と親の子のCPU時間の増加が隣の標本に分かれるため、打ち消し合う分を除く。

        除かないと、長く動いた子の一生分のCPUを、標本の間に消えた子の分に数える。  pyfltr: allow-comment
        """
        if _ADOPTER.search(self._commands.get(key, ("", 0.0))[0]):
            return 0
        before = self._balance.get(key, 0)
        cancelled = min(abs(before), abs(balance)) if before * balance < 0 else 0
        self.unseen[key] += max(0, balance) - cancelled
        return balance + (cancelled if before > 0 else -cancelled)

    def chain(self, key: Key) -> list[str]:
        commands: list[str] = []
        while key in self._commands and len(commands) < 40:
            commands.append(self._commands[key][0])
            key = self._parents.get(key, (0, 0))
        return commands


def _threads() -> dict[tuple[str, str], tuple[int, int]]:
    """スレッドごとの、CPUの順番を待った時間（ナノ秒）と動いた回数を返す。  pyfltr: allow-comment"""
    found: dict[tuple[str, str], tuple[int, int]] = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            tasks = os.listdir(f"/proc/{pid}/task")
        except OSError:
            continue
        for task in tasks:
            values = _read(f"/proc/{pid}/task/{task}/schedstat").split()
            if len(values) == 3:
                found[pid, task] = int(values[1]), int(values[2])
    return found


def _totals() -> tuple[int, int, int, int]:
    text = _read("/proc/stat")
    cpu = [int(value) for value in text.splitlines()[0].split()[1:9]]
    switches, forks = (int(re.findall(rf"^{name} (\d+)", text, re.MULTILINE)[0]) for name in ("ctxt", "processes"))
    return sum(cpu) - cpu[3] - cpu[4], cpu[4], switches, forks


def measure(seconds: float, windows: int) -> dict:
    ledger = Ledger()
    threads, started, begun = _threads(), time.strftime("%Y%m%d-%H%M%S"), time.monotonic()
    first = _totals()
    rows = []
    for _ in range(windows):
        before, window_begun, loads = _totals(), time.monotonic(), []
        while time.monotonic() - window_begun < seconds:
            time.sleep(min(_SAMPLE_SECONDS, seconds))
            ledger.sample()
            loads.append(os.getloadavg()[0])
        busy = (_totals()[0] - before[0]) / _TICKS / (time.monotonic() - window_begun)
        rows.append({"busy": busy, "load": sum(loads) / len(loads), "load_max": max(loads)})
    elapsed = time.monotonic() - begun
    last = _totals()
    sources: dict[str, dict] = {}

    def source(name: str) -> dict:
        return sources.setdefault(name, {"cores": 0.0, "unseen": 0.0, "wait": 0.0, "switches": 0.0, "commands": {}})

    for key in ledger.own.keys() | ledger.unseen.keys():
        own, unseen = ledger.own[key] / _TICKS / elapsed, ledger.unseen[key] / _TICKS / elapsed
        if not own and not unseen:
            continue
        chain = ledger.chain(key)
        name = source_of(chain)
        source(name)["cores"] += own
        label = _label(chain[0])
        commands = source(name)["commands"]
        commands[label] = commands.get(label, 0.0) + own
        if unseen:
            engine = any(name == engine_name for engine_name, _pattern in _ENGINES)
            child = source(f"{name}が動かしたコマンド" if engine else name)
            child["cores"] += unseen
            child["unseen"] += unseen
    live = {str(pid): (pid, process.start) for pid, process in ledger._last.items()}
    for (pid, task), (wait, switches) in _threads().items():
        if pid in live and (pid, task) in threads:
            name = source(source_of(ledger.chain(live[pid])))
            name["wait"] += (wait - threads[pid, task][0]) / 1e9 / elapsed
            name["switches"] += (switches - threads[pid, task][1]) / elapsed
    return {
        "started": started,
        "seconds": elapsed,
        "cpus": os.cpu_count(),
        "windows": rows,
        "busy": (last[0] - first[0]) / _TICKS / elapsed,
        "load": sum(row["load"] for row in rows) / len(rows),
        "iowait": (last[1] - first[1]) / _TICKS / elapsed,
        "switches": (last[2] - first[2]) / elapsed,
        "forks": (last[3] - first[3]) / elapsed,
        "sources": sources,
    }


def render(result: dict, baseline: dict | None) -> str:
    def change(value: float, name: str) -> str:
        return f"{value:.2f}" if baseline is None else f"{baseline[name]:.2f}→{value:.2f}"

    lines = [
        f"{result['started']}から{result['seconds']:.0f}秒、{result['cpus']}コア",
        f"使用 {change(result['busy'], 'busy')}コア、負荷の平均 {change(result['load'], 'load')}、"
        f"IO待ち {change(result['iowait'], 'iowait')}コア、"
        f"切り替え {change(result['switches'], 'switches')}回/秒、新しいプロセス {change(result['forks'], 'forks')}個/秒",
        *(
            f"  区間{number} 使用{row['busy']:.1f} 負荷{row['load']:.1f}（最大{row['load_max']:.1f}）"
            for number, row in enumerate(result["windows"], 1)
        ),
        "コア（うち標本の間に消えた子） 順番待ち 切り替え/秒 出どころ",
    ]
    before = {} if baseline is None else baseline["sources"]
    empty = {"cores": 0.0, "unseen": 0.0, "wait": 0.0, "switches": 0.0, "commands": {}}
    rows = {name: (before.get(name, empty), result["sources"].get(name, empty)) for name in {*before, *result["sources"]}}
    for name, (old, new) in sorted(rows.items(), key=lambda item: -max(item[1][0]["cores"], item[1][1]["cores"])):
        cores = f"{new['cores']:.2f}" if baseline is None else f"{old['cores']:.2f}→{new['cores']:.2f}"
        lines.append(f"{cores}（{new['unseen']:.2f}） {new['wait']:.2f} {new['switches']:.0f} {name}")
        top = sorted(new["commands"].items(), key=lambda item: -item[1])[:5]
        lines += [f"    {value:.2f} {command}" for command, value in top if value >= 0.02]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=60.0, help="1つの区間の長さ（秒、既定60）")
    parser.add_argument("--windows", type=int, default=5, help="続けて測る区間の数（既定5）")
    parser.add_argument("--save", type=pathlib.Path, help="結果のJSONの保存先")
    parser.add_argument("--baseline", type=pathlib.Path, help="比べる前の結果のJSON")
    args = parser.parse_args(argv)
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    result = measure(args.seconds, args.windows)
    if args.save:
        args.save.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print(render(result, baseline))
    return 0


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
