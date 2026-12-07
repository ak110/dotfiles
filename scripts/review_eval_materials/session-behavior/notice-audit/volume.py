"""主会話の固定範囲で読んだ規範を、常時届く量・工程ごとに取得する量・重複した量に分けて数える。  pyfltr: allow-comment

使い方: `volume.py <リポジトリ> <conversation.jsonl> <主記録ID> <最終行> <当時の版> <文書表.tsv.gz> > volume-summary.json`
文字数は当時の版（`git show <版>:<パス>`）と作業ツリーの現行版の両方で数える。
見直しで移動・統合した文書は、次の順で現行版の移動先を1つ決め、移動先の文字数を現行版の量とする。
1. `git diff -M30% --name-status <当時の版> HEAD`の改名（試験用の素材`fixtures/`への改名は除く）。
2. 現行版で同じファイル名の文書が1つだけあり、当時の版の空でない行の2割以上がその文書に残る。
3. 現行版にファイル名と同じ名前のスキルがあり、その`SKILL.md`を移動先とする。
決められない文書は移動先を空にし、理由を`mapping`列に書く。
常時届く量は、起動のたびに読む文書（`AGENTS.md`、`~/.claude/rules`、atk-modeとquality-principlesの`SKILL.md`）とスキル説明の合計である。
"""

from __future__ import annotations

import collections
import csv
import gzip
import io
import json
import pathlib
import re
import subprocess
import sys

_DOC = re.compile(r"((?:agent-toolkit|agent-basics)/skills/[\w./-]+?\.md|\.claude/skills/[\w./-]+?\.md|AGENTS\.md)")
_SKILL = re.compile(r"skill:\s*[\"']([\w-]+:)?([\w-]+)[\"']|\"skill\": \"([\w-]+:)?([\w-]+)\"")
_ALWAYS = ("AGENTS.md", "agent-toolkit/skills/atk-mode/SKILL.md", "agent-basics/skills/quality-principles/SKILL.md")
_BASES = {"agent-basics": "agent-basics/skills", "agent-toolkit": "agent-toolkit/skills"}


def _relative(path: str) -> str:
    for root in ("agent-toolkit/", "agent-basics/", ".claude/skills/"):
        index = path.find(root)
        if index >= 0:
            return path[index:]
    return path


def _documents(text: str, tool: str) -> set[str]:
    found = set()
    for match in _SKILL.finditer(text):
        prefix = (match.group(1) or match.group(3) or "").rstrip(":")
        name = match.group(2) or match.group(4)
        found.add(f"{_BASES.get(prefix, '.claude/skills')}/{name}/SKILL.md")
    if tool in ("Read", "REPL", "Bash"):
        found.update(_relative(match.group(1)) for match in _DOC.finditer(text))
    return found


def _chars_at(repo: pathlib.Path, revision: str, relative: str) -> int | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{revision}:{relative}"], capture_output=True, encoding="utf-8", check=False
    )
    return len(result.stdout) if result.returncode == 0 else None


def _chars_now(repo: pathlib.Path, relative: str) -> int | None:
    path = repo / relative
    return len(path.read_text(encoding="utf-8")) if path.is_file() else None


_ROOTS = ("agent-toolkit/skills", "agent-basics/skills", ".claude/skills")


def _renames(repo: pathlib.Path, revision: str) -> dict[str, str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "-M30%", "--name-status", revision, "HEAD", "--", *_ROOTS],
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    pairs = (line.split("\t") for line in result.stdout.splitlines() if line.startswith("R"))
    return {old: new for _status, old, new in pairs if new.endswith(".md") and "/fixtures/" not in new}


def _overlap(old: str, new: str) -> float:
    lines = [line for line in old.splitlines() if line.strip()]
    kept = set(new.splitlines())
    return sum(1 for line in lines if line in kept) / len(lines) if lines else 0.0


def _successor(repo: pathlib.Path, revision: str, document: str, renames: dict[str, str]) -> tuple[str | None, str]:
    if document in renames and (repo / renames[document]).is_file():
        return renames[document], "改名"
    name = document.rsplit("/", 1)[-1]
    same = sorted(
        {str(p.relative_to(repo)) for root in _ROOTS for p in (repo / root).rglob(name) if "/fixtures/" not in str(p)}
    )
    if name != "SKILL.md" and len(same) == 1:
        old = subprocess.run(
            ["git", "-C", str(repo), "show", f"{revision}:{document}"], capture_output=True, encoding="utf-8", check=False
        ).stdout
        ratio = _overlap(old, (repo / same[0]).read_text(encoding="utf-8"))
        if ratio >= 0.2:
            return same[0], "同じファイル名"
        return None, f"未対応（同じファイル名の{same[0]}は当時の行の{ratio:.0%}しか残らず、移動先と決められない）"
    stem = name.removesuffix(".md")
    skills = [f"{root}/{stem}/SKILL.md" for root in _ROOTS if (repo / root / stem / "SKILL.md").is_file()]
    if len(skills) == 1:
        return skills[0], "同じ名前のスキル"
    if len(same) > 1:
        return None, f"未対応（同じファイル名の文書が{len(same)}件あり1つに決められない）"
    return None, "未対応（改名・同名の文書・同名のスキルが無い。内容が複数の文書へ分割・統合されたか撤去された）"


def main() -> int:
    repo = pathlib.Path(sys.argv[1])
    conversation, main_record, until, revision, table = sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]
    reads: collections.Counter[str] = collections.Counter()
    first: dict[str, int] = {}
    with open(conversation, encoding="utf-8") as handle:
        for raw in handle:
            event = json.loads(raw)
            if event.get("record") != main_record or event["kind"] != "tool-call" or event["line"] > until:
                continue
            for document in _documents(event["text"], event["tool"]):
                reads[document] += 1
                first.setdefault(document, event["line"])
    rules = sorted((repo / ".chezmoi-source/dot_claude/rules").glob("*.md*"))
    always_now = {name: _chars_now(repo, name) or 0 for name in _ALWAYS}
    always_now.update({f"~/.claude/rules/{rule.name}": len(rule.read_text(encoding="utf-8")) for rule in rules})
    descriptions = 0
    for skill in sorted(repo.glob("*/skills/*/SKILL.md")) + sorted(repo.glob(".claude/skills/*/SKILL.md")):
        match = re.search(r"^description:\s*(.*?)(?=^\w+:|^---)", skill.read_text(encoding="utf-8"), re.S | re.M)
        descriptions += len(match.group(1)) if match else 0
    renames = _renames(repo, revision)
    rows = []
    for document, count in sorted(reads.items(), key=lambda item: (-item[1], item[0])):
        now = _chars_now(repo, document)
        then = _chars_at(repo, revision, document)
        current, mapping = (document, "同じパス") if now is not None else _successor(repo, revision, document, renames)
        if now is None and current is not None:
            now = _chars_now(repo, current)
        rows.append(
            (document, "常時" if document in _ALWAYS else "工程別", count, first[document], then, now, current or "", mapping)
        )
    with io.TextIOWrapper(gzip.GzipFile(table, "wb", mtime=0), encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(
            ("document", "class", "reads", "first_line", "at_time_chars", "current_chars", "current_path", "mapping")
        )
        writer.writerows(rows)
    per_step = [row for row in rows if row[1] == "工程別"]
    mapped = {row[6]: row[5] for row in per_step if row[6]}
    always_current = sum(always_now.values())
    summary = {
        "revision_at_time": revision,
        "always_chars_at_time": sum(_chars_at(repo, revision, name) or 0 for name in _ALWAYS),
        "always_chars_current": always_current,
        "always_documents_current": always_now,
        "skill_description_chars_current": descriptions,
        "always_chars_current_with_descriptions": always_current + descriptions,
        "per_step_documents": len(per_step),
        "per_step_documents_missing_in_current": sum(1 for row in per_step if row[7] != "同じパス"),
        "per_step_documents_by_mapping": dict(collections.Counter(row[7].split("（")[0] for row in per_step)),
        "per_step_chars_at_time": sum(row[4] or 0 for row in per_step),
        "per_step_chars_at_time_unmapped": sum(row[4] or 0 for row in per_step if not row[6]),
        "per_step_chars_current_existing_only": sum(row[5] or 0 for row in per_step if row[7] == "同じパス"),
        "per_step_current_documents": len(mapped),
        "per_step_chars_current_mapped": sum(v or 0 for v in mapped.values()),
        "duplicate_reads": sum(row[2] - 1 for row in rows),
        "duplicate_chars_at_time": sum((row[2] - 1) * (row[4] or 0) for row in rows),
        "duplicate_chars_current_existing_only": sum((row[2] - 1) * (row[5] or 0) for row in rows if row[7] == "同じパス"),
        "duplicate_chars_current_mapped": sum((row[2] - 1) * (row[5] or 0) for row in rows if row[6]),
    }
    json.dump(summary, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
