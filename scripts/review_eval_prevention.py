#!/usr/bin/env python3
"""不具合の記録の`再発防止:`が、直し方の言い換えや今回だけの試験になっていないかを、書式の前後で比べる材料を作る。

標本と判定は`review_eval_materials/prevention-records/samples.json`にあり、WIの本文はprivate-notesの固定のコミットから読む。
使い方は`.claude/skills/agent-toolkit-edit/references/review-eval-set.md`「再発防止の記載の評価」にある。

実行例:
    uv run --frozen python scripts/review_eval_prevention.py prepare --out <managed-tempの絶対パス>
    uv run --frozen python scripts/review_eval_prevention.py mix --before <TSV> --after <TSV> --out <同じ場所>
    uv run --frozen python scripts/review_eval_prevention.py score --key <同じ場所>/key.json --verdicts <判定のTSV>
"""

import argparse
import collections
import dataclasses
import json
import pathlib
import random
import re
from collections.abc import Sequence

from agent_toolkit._git import command as git_command
from agent_toolkit._plan import locations

SAMPLES_PATH = pathlib.Path(__file__).resolve().parent / "review_eval_materials/prevention-records/samples.json"
PREVENTED = "防止"
VERDICTS = (PREVENTED, "言い換え", "試験だけ", "なし")
_ANALYSIS = re.compile(r"^## 原因分析[^\n]*\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_PREVENTION = re.compile(r"^[ \t*+`-]*(?:再発防止|再発)[*`]*[:：].*(?:\n[ \t]+.*)*\n?", re.MULTILINE)
_RECORD_LINE = re.compile(r"^- (?:期待|原因|構造|対策|回帰防止|再発防止|確認)[:：].*", re.MULTILINE)
_TITLE_LINES = 4


@dataclasses.dataclass(frozen=True)
class Sample:
    wi: str
    verdict: str


def load_samples(path: pathlib.Path = SAMPLES_PATH) -> tuple[str, dict[str, Sample]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["revision"], {f"S{number:02}": Sample(**row) for number, row in enumerate(data["samples"], start=1)}


def section(label: str, text: str, *, with_prevention: bool) -> str:
    body = text.split("\n---\n", 1)[1].strip()
    title = "\n".join(body.splitlines()[:_TITLE_LINES])
    found = _ANALYSIS.search(body + "\n")
    analysis = found[1] if found else "\n".join(_RECORD_LINE.findall(body))
    text = f"## {label}\n\n{title}\n\n{analysis.strip()}\n"
    return text if with_prevention else _PREVENTION.sub("", text)


def _git_text(notes: pathlib.Path, *arguments: str) -> str:
    result = git_command.run(["-c", "core.quotePath=false", *arguments], notes, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout.decode("utf-8")


def _read_texts(notes: pathlib.Path, revision: str, samples: dict[str, Sample]) -> dict[str, str]:
    listed = _git_text(notes, "ls-tree", "-r", "--name-only", revision)
    paths = {pathlib.PurePosixPath(line).name: line for line in listed.splitlines()}
    return {label: _git_text(notes, "show", f"{revision}:{paths[f'{sample.wi}.md']}") for label, sample in samples.items()}


def read_rows(path: pathlib.Path) -> dict[str, str]:
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            label, value = line.split("\t", 1)
            if label in rows:
                raise ValueError(f"{path}: ラベルが重複している: {label}")
            rows[label] = value.strip()
    return rows


def mix(before: dict[str, str], after: dict[str, str], seed: int) -> dict[str, dict[str, str]]:
    if before.keys() != after.keys():
        raise ValueError(f"前後で記載の件が一致しない: {sorted(before.keys() ^ after.keys())}")
    rows = [(side, label, text) for side, texts in (("before", before), ("after", after)) for label, text in texts.items()]
    random.Random(seed).shuffle(rows)
    return {
        f"R{number:02}": {"side": side, "sample": label, "text": text}
        for number, (side, label, text) in enumerate(rows, start=1)
    }


def shown(text: str) -> str:
    """書式を見分けられないよう、例の部分を除いた、止める変更だけを判定へ渡す。 pyfltr: allow-comment(判断の理由)"""
    return re.sub(r"^再発防止[:：]\s*", "", text).split("→", 1)[-1].strip()


def score(key: dict[str, dict[str, str]], verdicts: dict[str, str]) -> dict[str, dict[str, int]]:
    if key.keys() != verdicts.keys():
        raise ValueError(f"判定と記載が一致しない: {sorted(key.keys() ^ verdicts.keys())}")
    counts: dict[str, collections.Counter[str]] = {"before": collections.Counter(), "after": collections.Counter()}
    for label, row in key.items():
        verdict = verdicts[label].split("\t", 1)[0]
        if verdict not in VERDICTS:
            raise ValueError(f"判定の語が違う: {label}: {verdict}")
        counts[row["side"]][verdict] += 1
    return {side: {verdict: counter[verdict] for verdict in VERDICTS} for side, counter in counts.items()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    preparing = commands.add_parser("prepare", help="書き手へ渡す原因分析と、標本の判定に使う入力を作る")
    preparing.add_argument("--out", type=pathlib.Path, required=True, help="出力先の絶対パス")
    mixing = commands.add_parser("mix", help="2つの書式の記載を混ぜ、どちらかを伏せた判定の入力を作る")
    mixing.add_argument("--before", type=pathlib.Path, required=True, help="今の書式の記載（番号とタブと記載の行）")
    mixing.add_argument("--after", type=pathlib.Path, required=True, help="変えた書式の記載")
    mixing.add_argument("--out", type=pathlib.Path, required=True, help="prepareと同じ出力先")
    mixing.add_argument("--seed", type=int, default=1, help="混ぜる乱数の種")
    scoring = commands.add_parser("score", help="判定を書式ごとに数える")
    scoring.add_argument("--key", type=pathlib.Path, required=True, help="mixが書いたkey.json")
    scoring.add_argument("--verdicts", type=pathlib.Path, required=True, help="判定（番号・判定・理由をタブで区切った行）")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        revision, samples = load_samples()
        texts = _read_texts(locations.private_notes_root(), revision, samples)
        args.out.mkdir(parents=True, exist_ok=True)
        rewritten = [label for label, sample in samples.items() if sample.verdict != PREVENTED]
        for name, labels, with_prevention in (("write-input.md", rewritten, False), ("sample-input.md", samples, True)):
            sections = [section(label, texts[label], with_prevention=with_prevention) for label in labels]
            (args.out / name).write_text("\n".join(sections), encoding="utf-8")
    elif args.command == "mix":
        key = mix(read_rows(args.before), read_rows(args.after), args.seed)
        written = (args.out / "write-input.md").read_text(encoding="utf-8")
        parts = []
        for text in re.split(r"^(?=## S\d{2,}$)", written, flags=re.MULTILINE)[1:]:
            label = text.partition("\n")[0].removeprefix("## ")
            lines = [f"- {number}: {shown(row['text'])}" for number, row in key.items() if row["sample"] == label]
            parts.append(f"{text.strip()}\n\n### 判定する記載\n\n" + "\n".join(lines) + "\n")
        (args.out / "judge-input.md").write_text("\n".join(parts), encoding="utf-8")
        (args.out / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        key = json.loads(args.key.read_text(encoding="utf-8"))
        print(json.dumps(score(key, read_rows(args.verdicts)), ensure_ascii=False, indent=2))
        return 0
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
