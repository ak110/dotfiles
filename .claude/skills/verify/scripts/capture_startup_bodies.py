"""委譲先の起動本文とhookの案内を偽のCLIで採取し、本文中の参照の実在を検証対象のworktreeで確かめる。  pyfltr: allow-comment

`.claude/skills/verify/SKILL.md`「委譲先の起動本文とhookの案内の参照の確認」の手順からだけ、pytestへ本ファイルを明示して起動する。
名前を`*_test.py`にしないことで、通常のpytestの収集とCIから外す。
agent-toolkitのpytestのfixture（`agents_server_isolation`、`engine_env`など）と隔離を使うため、pytestで動かす。

採取の対象は次のとおりで、本文の組み立ては実装のまま通し、子のCLIの起動だけを偽物に置き換える。

- hook: SessionStart（Claude Codeの`startup`・`compact`、Codexの`startup`）とUserPromptSubmitの追加本文
- `atk run-skill`: 偽の`claude`・`codex`が受け取る目的文と、その起動入力で開始したSessionStartの追加本文
- agents_serverの公開`start`: 全役割のtask起動と、delegate・explore・writeをclaude・codexで起動した本文

採取した本文と検査の結果は環境変数`VERIFY_OUT`のディレクトリへ保存し、不成立の参照があれば一覧を添えて失敗する。
試験の一時パスは試験の終了で消えるため、参照の検査は各試験の中で行う。
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess
import uuid
from typing import Any

import pytest
from agent_toolkit._agents_server import claude, claude_settings, codex, manager, mcp_tools, plugin_root, state
from agent_toolkit._common import task_documents
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import FakeBackend, install_backend
from agent_toolkit._testing.pretooluse_support import run_hook_with_notice_details
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _records, _run, set_orchestrate_environment

__all__ = ["_engine_env"]

REPO = pathlib.Path(__file__).resolve().parents[4]
PLUGIN_ROOTS = {"agent-toolkit": REPO / "agent-toolkit", "agent-basics": REPO / "agent-basics"}
ROLES_DIR = PLUGIN_ROOTS["agent-toolkit"] / "skills/delegate/roles"
ROLES = sorted(path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) for path in ROLES_DIR.glob("*.subagent.md"))
CANDIDATES = {"claude": "claude:test/medium", "codex": "codex:gpt-6-sol/medium"}
REAL_HOME = pathlib.Path.home()
"""収集時点の実ホーム。試験中はホームが隔離されるため、本文に残る実環境のパスの判定に使う。  pyfltr: allow-comment"""

_PLUGIN_REFERENCE = re.compile(
    r"(?P<plugin>agent-toolkit|agent-basics):(?P<path>[A-Za-z0-9_.\-/]+)`?(?:「(?P<section>[^」]+)」(?:の「(?P<item>[^」]+)」)?)?"
)
_ABSOLUTE_PATH = re.compile(r"(?<![\w.~:/-])(/[A-Za-z0-9_.\-/+@=%]+)(?P<new>（新規）)?")
_USER_RULES = re.compile(r'<atk-auto source="agents-server" kind="user-rules" path="([^"]*)">.*?</atk-auto>', re.DOTALL)
_STARTUP_INPUT = re.compile(r"^起動入力: .*$", re.MULTILINE)
_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")


@dataclasses.dataclass
class _Report:
    lines: list[str] = dataclasses.field(default_factory=list)
    bad: list[str] = dataclasses.field(default_factory=list)
    count: int = 0

    def add(self, status: str, detail: str) -> None:
        self.count += 1
        self.lines.append(f"{status}\t{detail}")
        if status not in ("OK", "EXCLUDED"):
            self.bad.append(f"{status}\t{detail}")


def _sections(path: pathlib.Path) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    fenced = False
    for line in path.read_text(encoding="utf-8").split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := _HEADING.match(line)):
            current = sections.setdefault(match[1], [])
            continue
        if current is not None:
            current.append(line)
    return sections


def _item_in(lines: list[str], item: str) -> bool:
    pattern = re.compile(rf"^\s*(?:[-*+]|\d+[.)])\s+(?:\*\*)?{re.escape(item)}(?:\*\*)?(?:[:：]|$)")
    return any(pattern.match(line) for line in lines)


def _plugin_reference_status(match: re.Match[str]) -> str:
    parts = match["path"].rstrip("./").split("/", 1)
    skill_dir = PLUGIN_ROOTS[match["plugin"]] / "skills" / parts[0]
    path = skill_dir / "SKILL.md" if len(parts) == 1 else skill_dir / parts[1]
    if not path.exists():
        return f"NOFILE {path}"
    if match["section"] is None:
        return "OK"
    if not path.is_file():
        return f"NOSECTION {match['section']}（ファイルでない: {path}）"
    sections = _sections(path)
    if match["section"] not in sections:
        return f"NOSECTION {match['section']}"
    item = match["item"]
    if item is not None and item not in sections and not _item_in(sections[match["section"]], item):
        return f"NOITEM {item}"
    return "OK"


def check_references(text: str, path_roots: list[pathlib.Path]) -> _Report:
    """本文中のスキル名付きの参照と、検査対象の領域の絶対パスの実在を確かめる。  pyfltr: allow-comment

    スキル名付きの参照（`agent-toolkit:<スキル>[/<パス>]`に続く「節」と「節」の「項目」）は検証対象のworktreeのファイルで、
    節は見出しで、項目はその節の見出しか箇条の項目名で判定する。
    Codexの起動本文に埋め込まれる`~/.claude/rules`の本文は、実行ホストの配布状態に依存し検証対象のworktreeのファイルではないため、
    検査から外して`EXCLUDED`で示す。run-skillの起動入力の行も、旧い作業名を含む受理の一覧で参照でないため同様に外す。
    絶対パスは`path_roots`の配下だけを調べ、`（新規）`を伴う未作成の引き継ぎ記録先は`EXCLUDED`で示す。
    """
    report = _Report()
    for rules in _USER_RULES.finditer(text):
        report.add("EXCLUDED", f"配布済みの規範（検証対象のworktreeのファイルでない）: {rules[1]}")
    text = _USER_RULES.sub("", text)
    if _STARTUP_INPUT.search(text):
        report.add("EXCLUDED", "run-skillの起動入力のデータ（受理する作業名の一覧で、参照でない）")
        text = _STARTUP_INPUT.sub("", text)
    seen: set[str] = set()
    for match in _PLUGIN_REFERENCE.finditer(text):
        if match[0] not in seen:
            seen.add(match[0])
            status = _plugin_reference_status(match)
            report.add(status.split(" ", 1)[0], match[0] if status == "OK" else f"{match[0]}\t{status}")
    roots = [str(root) for root in path_roots]
    for match in _ABSOLUTE_PATH.finditer(text):
        path = match[1].rstrip(".,:;")
        if path in seen or not any(path == root or path.startswith(root + "/") for root in roots):
            continue
        seen.add(path)
        if match["new"]:
            report.add("EXCLUDED", f"未作成の引き継ぎ記録先: {path}")
        else:
            report.add("OK" if os.path.exists(path) else "NOPATH", path)
    return report


@pytest.fixture(name="out_dir")
def _out_dir() -> pathlib.Path:
    value = os.environ.get("VERIFY_OUT", "")
    if not os.path.isabs(value):
        pytest.fail("環境変数VERIFY_OUTに、採取した本文と検査結果を保存するディレクトリの絶対パスを指定する")
    path = pathlib.Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(name="record_body")
def _record_body(out_dir: pathlib.Path, tmp_path_factory: pytest.TempPathFactory):
    roots = [REPO, tmp_path_factory.getbasetemp(), REAL_HOME, pathlib.Path(os.environ["HOME"])]

    def record(name: str, text: str) -> None:
        (out_dir / f"{name}.txt").write_text(text, encoding="utf-8")
        report = check_references(text, roots)
        summary = f"# refs={report.count} bad={len(report.bad)}"
        (out_dir / f"{name}.refcheck.txt").write_text("\n".join([*report.lines, summary]) + "\n", encoding="utf-8")
        assert not report.bad, f"{name}: 不成立の参照が{len(report.bad)}件ある\n" + "\n".join(report.bad)

    return record


def _hook_text(stdout: str) -> str:
    def strings(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [text for item in value.values() for text in strings(item)]
        if isinstance(value, list):
            return [text for item in value for text in strings(item)]
        return []

    return "\n".join(strings(json.loads(stdout))) if stdout.strip() else ""


_SESSION_START = {
    "startup": ("rules_context", "startup"),
    "compact": ("rules_context", "compact"),
    "codex": ("rules_context_codex", "startup"),
}
_PROMPTS = {
    "plain": "この設定の意味を教えて",
    "implement": "/atk-mode implement 設定の既定値を変える",
    "delegate": "/atk-mode delegate 調査を任せる",
    "add-awi-by-user": "/atk-mode add-awi-by-user 要求本文",
    "process-wi-all-repos": "/atk-mode process-wi all-repos",
    "review-session": "/atk-mode review-session",
}


@pytest.mark.parametrize("label", sorted(_SESSION_START))
def test_session_start_context(tmp_path, monkeypatch, record_body, label):
    subcommand, source = _SESSION_START[label]
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")
    payload = {
        "hook_event_name": "SessionStart",
        "source": source,
        "session_id": str(uuid.uuid4()),
        "cwd": str(tmp_path),
        "transcript_path": str(transcript),
    }
    result = run_hook_with_notice_details(subcommand, payload)
    assert result.returncode == 0, result.stderr
    record_body(f"hook-session-start-{label}", _hook_text(result.stdout))


@pytest.mark.parametrize("label", sorted(_PROMPTS))
def test_user_prompt_submit_context(tmp_path, monkeypatch, record_body, label):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "prompt": _PROMPTS[label],
        "session_id": str(uuid.uuid4()),
        "cwd": str(tmp_path),
    }
    result = run_hook_with_notice_details("user_prompt_submit", payload)
    assert result.returncode == 0, result.stderr
    record_body(f"hook-user-prompt-{label}", _hook_text(result.stdout))


_RUN_SKILLS = {
    "process-wi-single-lane": ("agent-toolkit:process-wi", "single-lane 検証"),
    "process-wi": ("process-wi", None),
    "implement": ("agent-toolkit:implement", None),
    "review-session": ("agent-toolkit:review-session", None),
    "delegate": ("agent-toolkit:delegate", None),
    "add-awi-by-user": ("agent-toolkit:add-awi-by-user", "要求本文"),
}


@pytest.mark.parametrize("engine", sorted(CANDIDATES))
@pytest.mark.parametrize("label", sorted(_RUN_SKILLS))
def test_run_skill_goal(engine_env: _Env, monkeypatch, capsys, record_body, engine, label):
    """偽の`claude`・`codex`が受けた目的文と、その起動入力で始めたSessionStartの本文を検査する。  pyfltr: allow-comment

    偽のCLIは報告用UWIを保存しないため、`atk run-skill`の終了コードは判定しない。
    """
    set_orchestrate_environment(monkeypatch, CANDIDATES[engine])
    skill, arguments = _RUN_SKILLS[label]
    _run(["--target-repo", str(engine_env.repo), *(["--args", arguments] if arguments else []), skill], capsys)
    sessions = _records(engine_env, "session")
    assert sessions, "偽のCLIが起動されていない"
    session = sessions[-1]
    record_body(f"run-skill-{label}-{engine}-goal", session["argv"][-1])
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START", "false")
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", session["env"]["AGENT_TOOLKIT_SESSION_START_INPUT"])
    result = run_hook_with_notice_details(
        "rules_context_codex" if engine == "codex" else "rules_context",
        {"hook_event_name": "SessionStart", "source": "startup", "session_id": str(uuid.uuid4())},
    )
    assert result.returncode == 0, result.stderr
    record_body(f"run-skill-{label}-{engine}-session-start", _hook_text(result.stdout))


class _CaptureBackend(FakeBackend):
    def __init__(self, sessions: dict[str, state.SessionState], engine: str) -> None:
        super().__init__(sessions, engine)
        self.delivered: list[str] = []

    def _system_prompt(self, cwd: str, launch_kind: state.LaunchKind) -> str:
        if self.engine == "codex":
            return codex._developer_instructions(launch_kind)
        options = claude._build_options(cwd, "test", "medium", launch_kind=launch_kind)
        try:
            return str(options.system_prompt)
        finally:
            claude_settings.cleanup_settings(options)

    async def start(self, prompt: str, cwd: str, *args: Any, **kwargs: Any) -> state.SessionState:
        self.delivered.append(f"{self._system_prompt(cwd, kwargs['launch_kind'])}\n===== PROMPT =====\n{prompt}")
        session = await super().start(prompt, cwd, *args, **kwargs)
        self.sessions.pop(session.session_id)
        session.session_id = str(uuid.uuid4())
        self.sessions[session.session_id] = session
        session.publish_registry = True
        session.model_output_observed = True
        return session


def _task_inputs(role: str, tmp_path: pathlib.Path) -> dict[str, str]:
    """役割文書の必須入力を、起動前の検査を通る最小の値で埋める。引き継ぎ記録先はサーバーが補う。  pyfltr: allow-comment"""
    declaration = task_documents.read_declaration(ROLES_DIR / f"{role}{task_documents.TASK_DOCUMENT_SUFFIX}")
    assert not isinstance(declaration, str), declaration
    dummy = tmp_path / "input.md"
    dummy.write_text("# 入力\n投入先: github.com/example/verify\n\n検証用\n", encoding="utf-8")
    values = {name: str(dummy) for name in declaration.required if name != "引き継ぎ記録先"}
    if role == "exec-review":
        head = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        wi = tmp_path / "20260101-000000-001.md"
        condition = "実行レビューへの起動本文を採取できる。"
        wi.write_text(
            "---\ntype: awi\nsource: fix\nstate: processing\ntarget_repo: github.com/example/verify\n---\n\n"
            "# 起動本文の採取\n\n## 反映内容と反映先\n- 起動前の入力照合を通す。\n\n"
            f"## 完成条件\n- {condition}\n",
            encoding="utf-8",
        )
        originals = tmp_path / "wi-originals.json"
        originals.write_text(json.dumps({wi.name: str(wi)}), encoding="utf-8")
        contract = tmp_path / "review-contract.md"
        contract.write_text(
            "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
            "| --- | --- | --- | --- | --- |\n"
            f"| {wi.name} | 2 | 主要完成状態 | 起動前の入力照合を通す。 | 反映内容1 |\n"
            f"| {wi.name} | 1 | 補足条件 | {condition} | 完成条件1 |\n",
            encoding="utf-8",
        )
        values.update(
            {
                "レビュー基準": "WI",
                "WI記録": f"対象WI: {wi.name}",
                "開始時のHEAD": head,
                "評価用WIの一覧": str(originals),
                "review_contract": str(contract),
            }
        )
    if role == "reader-fit-review":
        values.update(
            {
                "成果物": str(dummy),
                "種別": "エージェント向け文書",
                "読者像": "agent-toolkitを使うエージェント",
                "修正範囲": "新規作成のため全文",
                "比較資料": json.dumps({"比較元本文": "新規", "今回差分": "全文", "現行本文": str(dummy)}, ensure_ascii=False),
            }
        )
    if role == "ui-ux-review":
        values["変更画面"] = json.dumps(["設定画面: 検証用"], ensure_ascii=False)
    if role == "wi-draft-review":
        values.update({"確認段階": "本文", "原稿": str(dummy)})
    return values


async def _start_and_record(tmp_path, monkeypatch, record_body, engine: str, name: str, **start_args: Any) -> None:
    assert plugin_root.SERVER_PLUGIN_ROOT.resolve() == PLUGIN_ROOTS["agent-toolkit"].resolve(), (
        f"agents_serverの配布物rootが検証対象のworktreeでない: {plugin_root.SERVER_PLUGIN_ROOT}"
    )
    project = tmp_path / "project"
    project.mkdir()
    whole = tmp_path / "work-contract.md"
    whole.write_text("# 作業契約\n目的: 検証\n", encoding="utf-8")
    for kind in ("CHORES", "EXECUTE", "REVIEW", "REVIEW_FAST"):
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{kind}_MODEL", CANDIDATES[engine])
    async with manager.AgentsServerManager(None) as current:
        backend = _CaptureBackend(current.sessions, engine)
        install_backend(current, engine, backend)
        manager_conversation.use(monkeypatch, current)
        if start_args.pop("whole_contract", True):
            start_args["whole_contract_path"] = str(whole)
        response = await mcp_tools.start(cwd=str(project), **start_args)
        assert response.get("status") == "running", response
        record_body(name, backend.delivered[-1])


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("engine", sorted(CANDIDATES))
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.asyncio
async def test_task_start_body(tmp_path, monkeypatch, record_body, engine, role):
    await _start_and_record(
        tmp_path,
        monkeypatch,
        record_body,
        engine,
        f"start-task-{role}-{engine}",
        subagent_md_path=str(ROLES_DIR / f"{role}{task_documents.TASK_DOCUMENT_SUFFIX}"),
        extra_params=_task_inputs(role, tmp_path),
    )


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("engine", sorted(CANDIDATES))
@pytest.mark.parametrize("mode", ["delegate", "explore", "write"])
@pytest.mark.asyncio
async def test_free_start_body(tmp_path, monkeypatch, record_body, engine, mode):
    await _start_and_record(
        tmp_path,
        monkeypatch,
        record_body,
        engine,
        f"start-{mode}-{engine}",
        mode=mode,
        prompt="検証用の依頼",
        model_type="chores",
        whole_contract=mode == "delegate",
    )
