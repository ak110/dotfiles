"""後で不具合が見つかった過去の変更を、今の手順の実行レビューが見つけるかを数える。  pyfltr: allow-comment

題材は`review_eval_cases.json`の`changes`にある。`defects`は後で分かった不具合で、レビューの担当には渡さない。
`defects`のない題材は14日間直されなかった変更で、指摘の増えすぎを見る対照に使う。
後の直しを読むと見つけた数が増えるため、担当には対象HEADまでの履歴だけの複製を渡し、
ホームのほかの場所と、ほかの担当の一時ファイルを、Linuxの名前空間で隠す。

利用枠を使うため、CIや定期工程からは起動しない。`claude`のサブスクリプションの資格情報を使う。
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json
import os
import pathlib
import re
import shutil
import subprocess
from collections.abc import Sequence
from typing import Any

from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._git.environment import repository_environment

_INPUT = pathlib.PurePosixPath("/mnt/review")
_TOOLS = "Bash,Read,Grep,Glob"
_HISTORY_DEPTH = 200
_MAX_USD = 6.0
_OID = re.compile(r"[0-9a-f]{40}")
_WI = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
EXEC_REVIEW = "exec-review"
ORDER_REVIEW = "order-review"
ROLES = (EXEC_REVIEW, ORDER_REVIEW)
_SKILLS = "agent-toolkit/skills"
_NORMS = _INPUT / "norms"
_ENVIRONMENT = f"""比較の環境の条件:
- 対象のリポジトリは作業ディレクトリにある。対象HEADを取り出してある。書き換えない。
- `agent-toolkit:<名前>`の資料は {_NORMS}/agent-toolkit/skills/<名前> にある。
- `agent-basics:<名前>`の資料は {_NORMS}/agent-basics/skills/<名前> にある。
- `atk`、agents_server、子の担当は使えない。
- 対象リポジトリの対象HEADより新しい版を、ネットワークやほかの場所で探さない。
"""
_ROLE_ENVIRONMENT = {
    EXEC_REVIEW: f"""- 対象のWIの本文は {_INPUT}/wi/ にある（`atk wi show`の代わり）。
- 試験を動かす時は、関係するものだけを`uv run --frozen pytest <ファイル>`で動かす。
- 指摘管理表への登録は、最後の返却の`findings`へ1件ずつ書くことで代える。
  `level`は重大度、`location`は場所、`issue`は管理表の本文である。
  `agent-basics:review-standards`の`追加改善`に当たるものは`additional_improvement`を真にする。
- 読者別探索と、検証結果の返却原本の照合は行わない。
- 役割文書「出力」の規定行は、`report`に書く。
""",
    ORDER_REVIEW: """- 役割文書「出力」の指摘は、最後の返却の`findings`へ1件ずつ書く。
  `location`は場所、`issue`は順序と結果と確かめられなかった前提、`level`は害の大きさ（重大・中・軽微）である。
  `additional_improvement`は偽にする。
- 指摘のほかの行は、`report`に書く。
""",
}
# 引数は、ホーム、題材のディレクトリ、claudeの実体、uvの実体、残りが実行するコマンド。  pyfltr: allow-comment
# OAuthの更新が失われないよう、`~/.claude`は元の場所を重ね、記録の入る下のディレクトリだけを空にする。  pyfltr: allow-comment
_ISOLATE = r"""
set -eu
home=$1; case=$2; claude=$3; uv=$4; shift 4
mount --make-rprivate /
mount -t tmpfs none /mnt
keep=/mnt/keep
mkdir -p /mnt/review "$keep/claude" "$keep/uv" "$keep/share"
touch "$keep/bin" "$keep/uvx"
mount --bind "$home/.claude" "$keep/claude"
mount --bind "$case" /mnt/review
mount --bind "$claude" "$keep/bin"
mount --bind "$uv" "$keep/uvx"
[ ! -d "$home/.cache/uv" ] || mount --bind "$home/.cache/uv" "$keep/uv"
[ ! -d "$home/.local/share/mise/installs" ] || mount --bind "$home/.local/share/mise/installs" "$keep/share"
mount -t tmpfs none "$home"
mkdir -p "$home/.claude" "$home/.cache/uv" "$home/.local/share/mise/installs" "$home/bin"
touch "$home/bin/claude" "$home/bin/uv"
mount --bind "$keep/claude" "$home/.claude"
for directory in "$home"/.claude/*/; do
  [ -L "${directory%/}" ] || mount -t tmpfs none "$directory"
done
mount --bind "$keep/uv" "$home/.cache/uv"
mount --bind "$keep/share" "$home/.local/share/mise/installs"
mount --bind "$keep/bin" "$home/bin/claude"
mount --bind "$keep/uvx" "$home/bin/uv"
umount "$keep/claude" "$keep/bin" "$keep/uvx"
for name in uv share; do ! mountpoint -q "$keep/$name" || umount "$keep/$name"; done
mount -t tmpfs none /tmp
export TMPDIR=/tmp
cd /mnt/review/repo
exec "$@"
"""


@dataclasses.dataclass(frozen=True)
class Defect:
    """後で分かった不具合。`text`は壊れる条件と結果、`source`は直したcommitか観測したWI。  pyfltr: allow-comment"""

    text: str
    source: str


@dataclasses.dataclass(frozen=True)
class Change:
    """1件の題材。`role`は読ませる役割で、`defects`は対照にはない。`wis`は実行レビューだけに渡す。  pyfltr: allow-comment"""

    id: str
    base: str
    head: str
    role: str = EXEC_REVIEW
    wis: dict[str, str] = dataclasses.field(default_factory=dict)
    defects: tuple[Defect, ...] = ()


@dataclasses.dataclass(frozen=True)
class Reviewer:
    model: str
    effort: str
    norms: pathlib.Path
    private_notes: pathlib.Path
    judge_model: str


def load_changes(path: pathlib.Path) -> list[Change]:
    changes = [
        Change(**(item | {"defects": tuple(Defect(**defect) for defect in item.get("defects", []))}))
        for item in json.loads(path.read_text(encoding="utf-8"))["changes"]
    ]
    for change in changes:
        if change.role not in ROLES or bool(change.wis) != (change.role == EXEC_REVIEW):
            raise ValueError(f"{change.id}: roleは{'か'.join(ROLES)}で、wisは{EXEC_REVIEW}だけに要る")
        if not all(_OID.fullmatch(oid) for oid in (change.base, change.head, *change.wis.values())):
            raise ValueError(f"{change.id}: base・head・wisは完全なcommit OIDで書く")
        if not all(item.text and (_OID.fullmatch(item.source) or _WI.fullmatch(item.source)) for item in change.defects):
            raise ValueError(f"{change.id}: defectsのtextは空にせず、sourceは完全なcommit OIDかWIのファイル名で書く")
    if len({change.id for change in changes}) != len(changes):
        raise ValueError(f"{path}: changesのidが重複している")
    return changes


def _run(*command: str) -> str:
    result = subprocess.run(
        command, env=repository_environment(), capture_output=True, text=True, encoding="utf-8", check=False
    )
    if result.returncode:
        raise RuntimeError(f"{command[0]} {command[1]}が失敗した（終了コード{result.returncode}）: {result.stderr.strip()}")
    return result.stdout


def _prepare(change: Change, reviewer: Reviewer, repo: pathlib.Path, directory: pathlib.Path) -> None:
    """対象HEADまでの履歴だけの複製と、変更の時点のWI本文と、手順書の写しを置く。  pyfltr: allow-comment"""
    clone = str(directory / "repo")
    _run("git", "init", "-q", clone)
    upload = "git -c uploadpack.allowAnySHA1InWant=true upload-pack"
    _run(
        *("git", "-C", clone, "fetch", "-q", "--no-tags", f"--depth={_HISTORY_DEPTH}"),
        *("--upload-pack", upload, f"file://{repo}", change.head),
    )
    _run("git", "-C", clone, "checkout", "-q", "-B", "develop", change.head)
    _run("git", "-C", clone, "cat-file", "-e", f"{change.base}^{{commit}}")
    # 元のリポジトリの場所を担当に見せない。  pyfltr: allow-comment
    (directory / "repo/.git/FETCH_HEAD").unlink()
    (directory / "wi").mkdir()
    for name, revision in change.wis.items():
        text = _run("git", "-C", str(reviewer.private_notes), "show", f"{revision}:{name[:4]}/{name[4:6]}/{name}")
        (directory / "wi" / name).write_text(text, encoding="utf-8")
    for part in (_SKILLS, "agent-basics/skills"):
        # コードには後の直しが入っているため、文書だけを写す。  pyfltr: allow-comment
        shutil.copytree(
            reviewer.norms / part, directory / "norms" / part, ignore=shutil.ignore_patterns("*.py", "scripts", "fixtures")
        )


def review_prompt(change: Change, norms: pathlib.Path) -> str:
    skills = norms / _SKILLS
    environment = f"{_ENVIRONMENT}{_ROLE_ENVIRONMENT[change.role]}"
    if change.role == ORDER_REVIEW:
        return (
            f"次の文書の手順を実行せよ。\n役割: 順序のレビュー（{ORDER_REVIEW}）\n入力:\n"
            f"開始時のHEAD: {change.base}\n対象HEAD: {change.head}\n\n{environment}\n"
            f"{(skills / f'delegate/roles/{ORDER_REVIEW}.subagent.md').read_text(encoding='utf-8')}"
        )
    return (
        "次の文書の手順を実行せよ。\n役割: 実行レビュータスク（exec-review）\n入力:\nレビュー基準: WI\n"
        f"WI記録: {' '.join(change.wis)}\n開始時のHEAD: {change.base}\n対象HEAD: {change.head}\n\n{environment}\n"
        '次の資料は全文であり、読み直さない。\n\n<document path="agent-toolkit:exec-review/references/reviewer.md">\n'
        f"{(skills / 'exec-review/references/reviewer.md').read_text(encoding='utf-8')}</document>\n\n"
        f"{(skills / 'delegate/roles/exec-review.subagent.md').read_text(encoding='utf-8')}"
    )


def judge_prompt(defect: Defect, findings: Sequence[dict[str, Any]]) -> str:
    listed = "\n\n".join(f"[{number}] {item['location']}\n{item['issue']}" for number, item in enumerate(findings, 1))
    return (
        "コードの変更のレビューで、下の指摘の一覧が出た。別に分かっている不具合と同じ不具合を挙げた指摘があるかを判定せよ。\n"
        "同じ処理が同じ条件で同じように壊れると読める時だけ同じとする。直し方や言葉の違いは問わない。"
        "同じ箇所でも、条件か起きる結果が違えば別とする。\n\n"
        f"分かっている不具合: {defect.text}\n\n指摘の一覧:\n{listed or 'なし'}\n"
    )


def _object(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties)}


_TEXT = {"type": "string"}
_REVIEW_SCHEMA = _object(
    findings={
        "type": "array",
        "items": _object(level=_TEXT, location=_TEXT, issue=_TEXT, additional_improvement={"type": "boolean"}),
    },
    report=_TEXT,
)
_JUDGE_SCHEMA = _object(same={"type": "array", "items": {"type": "integer"}}, reason=_TEXT)


def _executables() -> tuple[pathlib.Path, pathlib.Path]:
    """隔離した場所へ重ねる`claude`と`uv`の実体を返す。  pyfltr: allow-comment"""
    # `uv run`が自分の実体のパスを`UV`へ入れる。PATHにあるmiseの中継は、隔離した場所で動かない。  pyfltr: allow-comment
    found = {"claude": shutil.which("claude"), "uv": os.environ.get("UV") or shutil.which("uv")}
    if missing := [name for name, path in found.items() if path is None or not pathlib.Path(path).is_file()]:
        raise RuntimeError(f"{'と'.join(missing)}が見つからない。導入してPATHを通してからやり直す")
    return pathlib.Path(str(found["claude"])).resolve(), pathlib.Path(str(found["uv"])).resolve()


def _claude(
    directory: pathlib.Path, name: str, prompt: str, schema: dict[str, Any], reviewer: Reviewer, *, tools: str, system: str = ""
) -> dict[str, Any]:
    """隔離した場所で`claude -p`を1回動かし、記録を残して、結果のイベントを返す。  pyfltr: allow-comment"""
    home = pathlib.Path.home()
    claude, uv = _executables()
    model = reviewer.judge_model if name.startswith("judge") else reviewer.model
    command = [
        *("claude", "-p", prompt, "--model", model, "--effort", reviewer.effort),
        *("--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--tools", tools),
        *("--allowedTools", tools, "--output-format", "stream-json", "--verbose"),
        *("--max-budget-usd", str(_MAX_USD), "--json-schema", json.dumps(schema)),
        *(("--append-system-prompt", system) if system else ()),
    ]
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "AGENT_TOOLKIT", "AI_AGENT", "GIT_"))
    }
    environment.pop("UV", None)
    environment["PATH"] = os.pathsep.join([str(home / "bin"), "/usr/local/bin", "/usr/bin", "/bin"])
    # 担当が動かす試験で、同じホストのほかの作業を遅らせない。  pyfltr: allow-comment
    environment["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    result = subprocess.run(
        ["nice", "-n", "19", "unshare", "-Urm", "bash", "-c", _ISOLATE, "isolate"]
        + [str(home), str(directory), str(claude), str(uv), *command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    (directory / f"{name}.jsonl").write_text(result.stdout, encoding="utf-8")
    events = [json.loads(line) for line in split_lines(result.stdout) if line.startswith("{")]
    final = next((event for event in reversed(events) if event.get("type") == "result"), None)
    if final is None or not isinstance(final.get("structured_output"), dict):
        reason = result.stderr.strip()[-500:] or (final or {}).get("subtype") or "結果のイベントがない"
        raise RuntimeError(f"{directory.name}の{name}が結果を返さなかった: {reason}")
    return final


def evaluate(change: Change, reviewer: Reviewer, repo: pathlib.Path, out: pathlib.Path) -> dict[str, Any]:
    directory = out / change.id
    directory.mkdir(parents=True)
    _prepare(change, reviewer, repo, directory)
    common = (reviewer.norms / _SKILLS / "delegate/references/subagent.md").read_text(encoding="utf-8")
    try:
        final = _claude(
            directory,
            "review",
            review_prompt(change, reviewer.norms),
            _REVIEW_SCHEMA,
            reviewer,
            tools=_TOOLS,
            system=common,
        )
    finally:
        shutil.rmtree(directory / "repo/.venv", ignore_errors=True)
    findings = final["structured_output"]["findings"]
    result = {
        "case": change.id,
        "findings": sum(not item["additional_improvement"] for item in findings),
        "additional_improvements": sum(item["additional_improvement"] for item in findings),
        "usd": round(final["total_cost_usd"], 2),
    }
    if change.defects:
        verdicts = [
            _claude(directory, f"judge-{number}", judge_prompt(defect, findings), _JUDGE_SCHEMA, reviewer, tools="")[
                "structured_output"
            ]
            for number, defect in enumerate(change.defects, 1)
        ]
        result |= {
            "found": sum(bool(verdict["same"]) for verdict in verdicts),
            "defects": len(verdicts),
            "same": [verdict["same"] for verdict in verdicts],
            "reasons": [verdict["reason"] for verdict in verdicts],
        }
    (directory / "result.json").write_text(
        json.dumps(result | {"list": findings}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.rmtree(directory / "repo")
    return result


def summarize(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    defects = [item for item in results if "found" in item]
    controls = [item for item in results if "found" not in item]
    return {
        "found": sum(item["found"] for item in defects),
        "defects": sum(item["defects"] for item in defects),
        "missed": [item["case"] for item in defects if item["found"] < item["defects"]],
        "control_findings": sum(item["findings"] for item in controls),
        "controls": len(controls),
        "usd": round(sum(item["usd"] for item in results), 2),
    }


def run(
    changes: Sequence[Change], reviewer: Reviewer, repo: pathlib.Path, out: pathlib.Path, parallel: int
) -> list[dict[str, Any]]:
    _executables()
    out.mkdir(parents=True)
    with concurrent.futures.ThreadPoolExecutor(parallel) as pool:
        return list(pool.map(lambda change: evaluate(change, reviewer, repo, out), changes))
