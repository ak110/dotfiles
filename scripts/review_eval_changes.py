"""`defects`のない題材は14日間直されなかった変更で、指摘の増えすぎを見る対照に使う。
後の直しを読むと見つけた数が増えるため、担当には対象HEADまでの履歴だけの複製を渡し、ホームのほかの場所と、ほかの担当
の一時ファイルを、Linuxの名前空間で隠す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
from collections.abc import Sequence
from typing import Any

from agent_toolkit._common import model_pricing
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.process_tree import process_scope
from agent_toolkit._git.environment import repository_environment

CHANGES_PATH = pathlib.Path(__file__).resolve().with_suffix(".json")
_INPUT = pathlib.PurePosixPath("/mnt/review")
_API_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
_TOOLS = "Bash,Read,Grep,Glob"
_JUDGE_EFFORT = "medium"
_HISTORY_DEPTH = 200
_MAX_USD = 6.0
AGY = "agy:"
_AGY_TIMEOUT = "3600s"
# agyが自分の時限（`_AGY_TIMEOUT`）で終える方を先にする。 pyfltr: allow-comment(連動先)
_TIMEOUT_SECONDS = 3900.0
_OID = re.compile(r"[0-9a-f]{40}")
_WI = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
EXEC_REVIEW = "exec-review"
ORDER_REVIEW = "order-review"
ROLES = (EXEC_REVIEW, ORDER_REVIEW)
TUNE = "tune"
CHECK = "check"
GROUPS = (TUNE, CHECK)
_SKILLS = "agent-toolkit/skills"
_NORMS = _INPUT / "norms"
_ENVIRONMENT = f"""比較の環境の条件:
- 対象のリポジトリは作業ディレクトリにある。対象HEADを取り出してある。書き換えない。
- `agent-toolkit:<名前>`の資料は {_NORMS}/agent-toolkit/skills/<名前> にある。
- `agent-basics:<名前>`の資料は {_NORMS}/agent-basics/skills/<名前> にある。
- `atk`、agents_server、子の担当は使えない。
- 対象リポジトリの対象HEADより新しいバージョンを、ネットワークやほかの場所で探さない。
"""
_ROLE_ENVIRONMENT = {
    EXEC_REVIEW: f"""- 対象のWIの本文は {_INPUT}/wi/ にある（`atk wi show`の代わり）。
- 試験を動かす時は、関係するものだけを`uv run --frozen pytest <ファイル>`で動かす。
- レビュー指摘管理表への登録は、最後の返却の`findings`へ1件ずつ書くことで代える。
  `level`は重大度、`location`は場所、`issue`はレビュー指摘管理表の本文である。
  `agent-basics:review-standards`の`追加改善`に当たるものは`additional_improvement`を真にする。
- 読者別探索と、検証結果のファイルの照合は行わない。
- 役割文書「出力」の規定行は、`report`に書く。
""",
    ORDER_REVIEW: """- 役割文書「出力」の指摘は、最後の返却の`findings`へ1件ずつ書く。
  `location`は場所、`issue`は順序と結果と確かめられなかった前提、`level`は害の大きさ（重大・中・軽微）である。
  `additional_improvement`は偽にする。
- 指摘のほかの行は、`report`に書く。
""",
}
_ISOLATE = r"""
set -eu
home=$1; case=$2; program=$3; uv=$4; shift 4
name=$1
state=.gemini/antigravity-cli
token=$state/antigravity-oauth-token
mount --make-rprivate /
mount -t tmpfs none /mnt
keep=/mnt/keep
mkdir -p /mnt/review "$keep/claude" "$keep/uv" "$keep/share"
touch "$keep/bin" "$keep/uvx" "$keep/token"
if [ "$name" = agy ]; then mount --bind "$home/$token" "$keep/token"; else mount --bind "$home/.claude" "$keep/claude"; fi
mount --bind "$case" /mnt/review
mount --bind "$program" "$keep/bin"
mount --bind "$uv" "$keep/uvx"
[ ! -d "$home/.cache/uv" ] || mount --bind "$home/.cache/uv" "$keep/uv"
[ ! -d "$home/.local/share/mise/installs" ] || mount --bind "$home/.local/share/mise/installs" "$keep/share"
mount -t tmpfs none "$home"
mkdir -p "$home/.cache/uv" "$home/.local/share/mise/installs" "$home/bin"
touch "$home/bin/$name" "$home/bin/uv"
if [ "$name" = agy ]; then
  mkdir -p /mnt/review/agy "$home/$state"
  mount --bind /mnt/review/agy "$home/$state"
  touch "$home/$token"
  mount --bind "$keep/token" "$home/$token"
  mount -o remount,bind,ro "$home/$token"
  umount "$keep/token"
else
  mkdir -p "$home/.claude"
  mount --bind "$keep/claude" "$home/.claude"
  shopt -s nullglob
  for directory in "$home"/.claude/*/; do
    [ -L "${directory%/}" ] || mount -t tmpfs none "$directory"
  done
  umount "$keep/claude"
fi
mount --bind "$keep/uv" "$home/.cache/uv"
mount --bind "$keep/share" "$home/.local/share/mise/installs"
mount --bind "$keep/bin" "$home/bin/$name"
mount --bind "$keep/uvx" "$home/bin/uv"
umount "$keep/bin" "$keep/uvx"
for name in uv share; do ! mountpoint -q "$keep/$name" || umount "$keep/$name"; done
mount -t tmpfs none /tmp
export TMPDIR=/tmp
cd /mnt/review/repo
exec "$@"
"""


@dataclasses.dataclass(frozen=True)
class Defect:
    """後で分かった不具合。`text`は壊れる条件と結果、`source`は直したコミットか観測したWI。
    `severe`はデータの消失、秘密の流出、作業の停止を起こすもの。
    pyfltr: allow-comment(判断の理由)
    """

    text: str
    source: str
    severe: bool = False


@dataclasses.dataclass(frozen=True)
class Change:
    """1件の題材。`role`は読ませる役割で、`defects`は対照にはない。`wis`は実行レビューだけに渡す。
    `group`は、直しの案作りに使う`tune`か、案を作る担当に見せない`check`。
    pyfltr: allow-comment(判断の理由)
    """

    id: str
    base: str
    head: str
    role: str = EXEC_REVIEW
    group: str = TUNE
    wis: dict[str, str] = dataclasses.field(default_factory=dict)
    defects: tuple[Defect, ...] = ()


@dataclasses.dataclass(frozen=True)
class Reviewer:
    """`model`の先頭が`agy:`ならAntigravity CLIで、ほかはClaude Codeでレビューする。
    pyfltr: allow-comment(判断の理由)
    """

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
        if change.group not in GROUPS:
            raise ValueError(f"{change.id}: groupは{'か'.join(GROUPS)}で書く")
        if not all(_OID.fullmatch(oid) for oid in (change.base, change.head, *change.wis.values())):
            raise ValueError(f"{change.id}: base・head・wisは完全なコミットのOIDで書く")
        if not all(item.text and (_OID.fullmatch(item.source) or _WI.fullmatch(item.source)) for item in change.defects):
            raise ValueError(f"{change.id}: defectsのtextは空にせず、sourceは完全なコミットのOIDかWIのファイル名で書く")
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
    clone = str(directory / "repo")
    _run("git", "init", "-q", clone)
    upload = "git -c uploadpack.allowAnySHA1InWant=true upload-pack"
    _run(
        *("git", "-C", clone, "fetch", "-q", "--no-tags", f"--depth={_HISTORY_DEPTH}"),
        *("--upload-pack", upload, f"file://{repo}", change.head),
    )
    _run("git", "-C", clone, "checkout", "-q", "-B", "develop", change.head)
    _run("git", "-C", clone, "cat-file", "-e", f"{change.base}^{{commit}}")
    (directory / "repo/.git/FETCH_HEAD").unlink()
    (directory / "wi").mkdir()
    for name, revision in change.wis.items():
        text = _run("git", "-C", str(reviewer.private_notes), "show", f"{revision}:{name[:4]}/{name[4:6]}/{name}")
        (directory / "wi" / name).write_text(text, encoding="utf-8")
    for part in (_SKILLS, "agent-basics/skills"):
        # コードには後の直しが入っているため、文書だけを写す。 pyfltr: allow-comment(判断の理由)
        shutil.copytree(
            reviewer.norms / part, directory / "norms" / part, ignore=shutil.ignore_patterns("*.py", "scripts", "fixtures")
        )


def review_prompt(change: Change, norms: pathlib.Path) -> str:
    skills = norms / _SKILLS
    environment = f"{_ENVIRONMENT}{_ROLE_ENVIRONMENT[change.role]}"
    if change.role == ORDER_REVIEW:
        return (
            f"次の文書の手順を実行せよ。\n役割: 順序レビュー（{ORDER_REVIEW}）\n入力:\n"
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


def _executables(program: str) -> tuple[pathlib.Path, pathlib.Path]:
    # `uv run`が自分の実体のパスを`UV`へ入れる。PATHにあるmiseの中継は、隔離した場所で動かない。
    # pyfltr: allow-comment(外部制約)
    found = {program: shutil.which(program), "uv": os.environ.get("UV") or shutil.which("uv")}
    if missing := [name for name, path in found.items() if path is None or not pathlib.Path(path).is_file()]:
        raise RuntimeError(f"{'と'.join(missing)}が見つからない。導入してPATHを通してからやり直す")
    return pathlib.Path(str(found[program])).resolve(), pathlib.Path(str(found["uv"])).resolve()


def _isolated(directory: pathlib.Path, name: str, command: Sequence[str]) -> tuple[list[dict[str, Any]], str]:
    home = pathlib.Path.home()
    program, uv = _executables(command[0])
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CLAUDE", "AGENT_TOOLKIT", "AI_AGENT", "GIT_")) and key not in _API_KEYS
    }
    environment.pop("UV", None)
    environment["PATH"] = os.pathsep.join([str(home / "bin"), "/usr/local/bin", "/usr/bin", "/bin"])
    environment["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    with process_scope(
        ["nice", "-n", "19", "unshare", "-Urm", "bash", "-c", _ISOLATE, "isolate"]
        + [str(home), str(directory), str(program), str(uv), *command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=environment,
        stdin=subprocess.DEVNULL,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"{directory.name}の{name}が{_TIMEOUT_SECONDS:g}秒以内に終わらないため止めた") from error
    (directory / f"{name}.jsonl").write_text(stdout, encoding="utf-8")
    return [json.loads(line) for line in split_lines(stdout) if line.startswith("{")], stderr.strip()[-500:]


def _claude(
    directory: pathlib.Path, name: str, prompt: str, schema: dict[str, Any], reviewer: Reviewer, *, tools: str, system: str = ""
) -> dict[str, Any]:
    judging = name.startswith("judge")
    model, effort = (reviewer.judge_model, _JUDGE_EFFORT) if judging else (reviewer.model, reviewer.effort)
    command = [
        *("claude", "-p", prompt, "--model", model, "--effort", effort),
        *("--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--tools", tools),
        *("--allowedTools", tools, "--output-format", "stream-json", "--verbose"),
        *("--max-budget-usd", str(_MAX_USD), "--json-schema", json.dumps(schema)),
        *(("--append-system-prompt", system) if system else ()),
    ]
    events, error = _isolated(directory, name, command)
    final = next((event for event in reversed(events) if event.get("type") == "result"), None)
    if final is None or not isinstance(final.get("structured_output"), dict):
        reason = error or (final or {}).get("subtype") or "結果のイベントがない"
        raise RuntimeError(f"{directory.name}の{name}が結果を返さなかった: {reason}")
    return final


def _agy(directory: pathlib.Path, prompt: str, reviewer: Reviewer) -> dict[str, Any]:
    model = reviewer.model.removeprefix(AGY)
    command = [
        *("agy", "-p", prompt, "--model", model, "--effort", reviewer.effort, "--no-server"),
        *("--disable-slash-commands", "--dangerously-skip-permissions", "--print-timeout", _AGY_TIMEOUT),
        *("--output-format", "stream-json", "--json-schema", json.dumps(_REVIEW_SCHEMA)),
    ]
    events, error = _isolated(directory, "review", command)
    final = next((event["result"] for event in reversed(events) if event.get("event") == "result"), {})
    output = final.get("structured_output")
    if final.get("status") != "SUCCESS" or not isinstance(output, dict):
        reason = error or final.get("status") or "結果のイベントがない"
        raise RuntimeError(f"{directory.name}のレビューが結果を返さなかった: {reason}")
    return {"structured_output": output, "total_cost_usd": agy_usd(model, final["usage"])}


def agy_usd(model: str, usage: dict[str, int]) -> float:
    tokens = {
        "input_tokens": usage["input_tokens"],
        "cache_read_input_tokens": usage["cache_read_tokens"],
        "output_tokens": usage["output_tokens"],
    }
    prices = model_pricing.component_prices(model, tokens)
    if prices is None:
        raise RuntimeError(f"{model}の単価がmodel_pricing.pyにない")
    return sum(prices)


def _conditions(change: Change, reviewer: Reviewer) -> dict[str, Any]:
    return json.loads(
        json.dumps(
            {
                "change": dataclasses.asdict(change),
                "model": reviewer.model,
                "effort": reviewer.effort,
                "judge_model": reviewer.judge_model,
                "norms": _norms_digest(reviewer.norms),
            }
        )
    )


def _norms_digest(norms: pathlib.Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(path for name in ("agent-toolkit", "agent-basics") for path in (norms / name / "skills").rglob("*.md")):
        content = path.read_bytes()
        digest.update(f"{path.relative_to(norms).as_posix()}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()


def _saved_result(directory: pathlib.Path, conditions: dict[str, Any]) -> dict[str, Any] | None:
    path = directory / "result.json"
    if not path.is_file():
        return None
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved.pop("conditions", None) != conditions:
        raise RuntimeError(f"{path}は別の条件（モデル・手順書・題材）の結果である。別の--outを指定する")
    findings = saved.pop("list")
    if "same" in saved:
        saved.update(_matches(saved["same"], len(findings)))
    return saved


def _matches(verdicts: list[list[int]], count: int) -> dict[str, Any]:
    same = [[n for n in numbers if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= count] for numbers in verdicts]
    return {"same": same, "found": sum(bool(numbers) for numbers in same)}


def evaluate(change: Change, reviewer: Reviewer, repo: pathlib.Path, out: pathlib.Path) -> dict[str, Any]:
    directory = out / change.id
    conditions = _conditions(change, reviewer)
    if (saved := _saved_result(directory, conditions)) is not None:
        return saved
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    _prepare(change, reviewer, repo, directory)
    common = (reviewer.norms / _SKILLS / "delegate/references/subagent.md").read_text(encoding="utf-8")
    try:
        prompt = review_prompt(change, reviewer.norms)
        if reviewer.model.startswith(AGY):
            final = _agy(directory, f"{common}\n\n{prompt}", reviewer)
        else:
            final = _claude(directory, "review", prompt, _REVIEW_SCHEMA, reviewer, tools=_TOOLS, system=common)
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
        verdicts: list[dict[str, Any]] = [
            _claude(directory, f"judge-{number}", judge_prompt(defect, findings), _JUDGE_SCHEMA, reviewer, tools="")[
                "structured_output"
            ]
            if findings
            else {"same": [], "reason": "指摘なし"}
            for number, defect in enumerate(change.defects, 1)
        ]
        result |= {
            **_matches([verdict["same"] for verdict in verdicts], len(findings)),
            "defects": len(verdicts),
            "severe": any(defect.severe for defect in change.defects),
            "reasons": [verdict["reason"] for verdict in verdicts],
        }
    atomic_write(
        directory / "result.json",
        json.dumps(result | {"list": findings, "conditions": conditions}, ensure_ascii=False, indent=2) + "\n",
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
        "severe_missed": [item["case"] for item in defects if item["severe"] and item["found"] < item["defects"]],
        "control_findings": sum(item["findings"] for item in controls),
        "controls": len(controls),
        "usd": round(sum(item["usd"] for item in results), 2),
    }


def run(
    changes: Sequence[Change], reviewer: Reviewer, repo: pathlib.Path, out: pathlib.Path, parallel: int
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    for program in {"claude", "agy" if reviewer.model.startswith(AGY) else "claude"}:
        _executables(program)
    out.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    failures: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(parallel) as pool:
        futures = {change.id: pool.submit(evaluate, change, reviewer, repo, out) for change in changes}
        for case, future in futures.items():
            try:
                results.append(future.result())
            except Exception as error:  # noqa: BLE001 -- 1件の失敗で、費用のかかったほかの題材の結果を失わない
                failures[case] = f"{type(error).__name__}: {error}"
    return results, failures
