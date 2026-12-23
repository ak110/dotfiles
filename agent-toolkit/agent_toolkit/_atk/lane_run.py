"""レーンの通常AWI1件の下調べから統合までか、マージ用AWIの取り込みから統合までを順に進める。  pyfltr: allow-comment

工程の順序とモデルの根拠は`docs/development/design-process-loop.md`「1件を進めるコマンド」にある。
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import io
import itertools
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import time
import tomllib
import typing
import uuid
from collections.abc import Callable, Generator, Sequence

from agent_toolkit._atk import (
    lane_integration_input,
    lane_integration_steps,
    lane_merge_groups,
    lane_records,
    lane_report,
    lane_run_merge,
    lane_workers,
)
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import PERIODIC_FOLLOWUP_SOURCE
from agent_toolkit._common import (
    atomic_file,
    delegated_session,
    file_lock,
    host_homes,
    mcp_environment,
    private_notes,
    state_paths,
)
from agent_toolkit._common.inherited_venv import strip_inherited_venv
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
lazy from agent_toolkit._atk import publisher_gate

_MANUALS = pathlib.Path(__file__).resolve().parents[2] / "skills" / "process-wi" / "references" / "lane-run"
_RETENTION_SECONDS = 30 * 24 * 60 * 60
"""`lane-runs/`の工程の記録を残す秒数。レーンの回収後もコストを数えるため、回収とは別に期限で消す。  pyfltr: allow-comment"""
_READ_TOOLS = "Bash,Read"
_WRITE_TOOLS = "Bash,Read,Edit,Write,Skill"
_BUDGETS = {"read": 1, "work": 8, "repair": 5, "review": 3, "fix": 5, "check": 3}
_WRITES = ("work", "repair", "fix")
_OUTPUT_LENGTHS = {"read": "30000", **dict.fromkeys(_WRITES, "10000")}
_DENIED = (
    "Bash(git push:*)",
    "Bash(ssh:*)",
    "Bash(gh:*)",
    "Bash(atk:*)",
    "Bash(uv run atk:*)",
    "Bash(uv run --frozen atk:*)",
)
_TARGET_ADVANCE_LIMIT = 5
_FAILURE_LENGTH = 6000
_SUMMARY_LENGTH = 800
_CANNOT_CONTINUE = re.compile(r"[\W_]*続行できない[:：]")
_SKILL_UNAVAILABLE = re.compile(r"[\W_]*続行できない[:：]\s*必須スキル起動不能")
_SKILL_HANDOFF = (
    "commitを拒否したhookの必須スキルを、lane-runの担当が起動できない。差分は作業ツリーに残っている。"
    "次の操作: agents_serverでexecuteの担当を作業ツリー{worktree}に起動し、必要なスキルの起動と指定資料の読了の後、"
    "対象の差分だけを最後の段落に`WI: {wi}`を書いてcommitさせ、同じ引数でlane-runを再実行する。"
)
_VERDICT = re.compile(r"^[\W_]*判定[:：]\s*[*`]*(合格|修正要)", re.MULTILINE)
_WATCH = re.compile(r"監視: source=([^\s`]+)")
_RESUME = (
    "前の実行が途中で止まった。作業ツリーに残った変更とcommitを確かめ、終わっていない所から続けて、手順の「返すもの」を返す。"
)

_NEXT_ACTION = "\n次の操作: "
"""利用枠の保護が返す文で、理由と次の操作を分ける区切り。  pyfltr: allow-comment"""

_BlockerKind = typing.Literal["conflict", "environment", "question", "other"]


class _Refused(Exception):
    """何も起動せずに断る。  pyfltr: allow-comment"""


class _Verification(typing.NamedTuple):
    argv: list[str]
    retry_code: int | None


class _VerificationFailure(typing.NamedTuple):
    detail: str
    retry_same_head: bool


class _Blocked(Exception):
    """作業ツリーとcommitを残して止まり、`blocked`を報告する。  pyfltr: allow-comment"""

    def __init__(self, step: str, kind: _BlockerKind, reason: str, *, handoff: str = "") -> None:
        super().__init__(reason)
        self.step = step
        self.handoff = handoff
        self.kind: _BlockerKind = kind


class _TargetAdvanced(Exception):
    """`atk lane integrate`の検証中に統合先が進み、取り込み直しが要る。  pyfltr: allow-comment"""


class _Unreported(Exception):
    """起動した後に止まり、報告も保存できない。  pyfltr: allow-comment"""


_STOPS = (_Blocked, ValueError, OSError, subprocess.SubprocessError)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _runs_root() -> pathlib.Path:
    return state_paths.state_dir() / "lane-runs"


def _run_directory(record_path: pathlib.Path, registration: dict[str, typing.Any]) -> pathlib.Path:
    started = re.sub(r"[^0-9A-Za-z]+", "", str(registration.get("lane_started_at", "")))
    return _runs_root() / f"{record_path.parent.name}-{registration['lane']}-{started}"


def _sweep(current: pathlib.Path) -> None:
    limit = time.time() - _RETENTION_SECONDS
    for directory in _runs_root().iterdir():
        record = directory / "record.json"
        with contextlib.suppress(OSError):
            if directory != current and (record if record.exists() else directory).stat().st_mtime < limit:
                shutil.rmtree(directory)


@contextlib.contextmanager
def _exclusive(directory: pathlib.Path) -> Generator[int]:
    """同じ登録での二重の実行を断る。子へ渡したロックは、本体だけが止まっても子が終わるまで残る。  pyfltr: allow-comment"""
    with (directory / "run.lock").open("a+", encoding="utf-8") as stream:
        try:
            file_lock.acquire_lock(stream, blocking=False)
        except OSError as error:
            raise _Refused(Check.OWNER.explain("同じ登録で実行中")) from error
        try:
            yield stream.fileno()
        finally:
            file_lock.release_lock(stream)


@contextlib.contextmanager
def _sole_worker(record_path: pathlib.Path, registration: dict[str, typing.Any]) -> Generator[None]:
    with contextlib.ExitStack() as scopes:
        try:
            scopes.enter_context(lane_workers.reserve(lane_workers.Lane(record_path, registration), lane_run_owner=True))
        except lane_workers.LaneWorkerConflict as error:
            raise _Refused(error.message) from error
        yield


def is_running(record_path: pathlib.Path, registration: dict[str, typing.Any]) -> bool:
    """この登録の`lane-run`か、その子が動いているか。  pyfltr: allow-comment"""
    directory = _run_directory(record_path, registration)
    if not (directory / "run.lock").exists():
        return False
    try:
        with _exclusive(directory):
            return False
    except _Refused:
        return True


def _child_environment(step: str) -> dict[str, str]:
    environment = dict(os.environ)
    strip_inherited_venv(environment)
    mcp_environment.strip_conversation_context(environment)
    for name in (
        lane_records.SESSION_ENV,
        delegated_session.HANDOFF_PATH_ENV,
        # `shell`の担当の5分の保持を引き継ぐと、試験を待つ間にキャッシュが失効して作り直しになる。  pyfltr: allow-comment
        "CLAUDE_CODE_PROMPT_CACHE_TTL",
    ):
        environment.pop(name, None)
    if step in _OUTPUT_LENGTHS:
        environment["BASH_MAX_OUTPUT_LENGTH"] = _OUTPUT_LENGTHS[step]
    return environment


def _has_conversation(session_id: str | None) -> bool:
    projects = host_homes.claude_config_dir() / "projects"
    return session_id is not None and any(projects.glob(f"*/{session_id}.jsonl"))


def _passed(step: dict[str, typing.Any]) -> bool:
    found = _VERDICT.search(_text(step))
    return found is not None and found[1] == "合格"


def _text(step: dict[str, typing.Any]) -> str:
    return pathlib.Path(step["output"]).read_text(encoding="utf-8")


class _Run:
    def __init__(
        self,
        record_path: pathlib.Path,
        registration: dict[str, typing.Any],
        directory: pathlib.Path,
        args: argparse.Namespace,
        lock: int,
        blocked_reason: Callable[[bool], str | None],
    ) -> None:
        self.record_path = record_path
        self.registration = registration
        self.directory = directory
        self.worktree = pathlib.Path(registration["worktree"])
        self.target = f"refs/heads/{registration['base_branch']}"
        self.override: str | None = args.quota_override
        self.lock = lock
        self.blocked_reason = blocked_reason
        self.launched = False
        path = directory / "record.json"
        self.resumed = path.is_file()
        self.data: dict[str, typing.Any]
        if self.resumed:
            self.data = {"merge": None, **json.loads(path.read_text(encoding="utf-8"))}
        else:
            self.data = {
                "version": 1,
                "record": str(record_path),
                "lane": registration["lane"],
                "repo": registration["repo"],
                "worktree": registration["worktree"],
                "wi": None,
                "merge": None,
                "model": args.model,
                "started_at": _now(),
                "quota_overrides": [],
                "steps": [],
                "outcome": None,
            }
        self.data["model"] = args.model
        self.wis: list[str] = []
        self.stopped = ""
        if (outcome := self.data["outcome"]) and (blocker := lane_report.read_report(pathlib.Path(outcome["report"])).blocker):
            self.stopped = f"前に止まった理由: {blocker.detail}"
        for step in self.steps:
            if step["status"] == "running":
                step["status"] = "failed"

    @property
    def steps(self) -> list[dict[str, typing.Any]]:
        return self.data["steps"]

    @property
    def wi(self) -> str:
        return self.data["wi"]

    def save(self) -> None:
        atomic_file.atomic_write(self.directory / "record.json", json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")

    def git(self, *argv: str) -> str:
        return lane_records.git(self.worktree, *argv)

    def check_startable(self) -> None:
        # 判定が登録を正規化して書き換えるため、複製に対して呼ぶ。  pyfltr: allow-comment
        allocated = lane_records.allocation(copy.deepcopy(self.registration))
        outcome = self.data["outcome"]
        # 統合を終えて報告の前に止まった時だけは、続きから報告する。  pyfltr: allow-comment
        reported = (outcome or {}).get("phase") == "integrated"
        integrating = self.steps and self.steps[-1]["step"] == "integrate"
        # 外した項目が残るレーンも、報告まで終えた後は担当が続ける。  pyfltr: allow-comment
        if reported or (allocated["integrated"] and not integrating):
            raise _Refused(Check.MISTAKE.explain("統合済み" + (f"。報告は{outcome['report']}" if outcome else "")))
        self.wis = allocated["lane_wis"]
        merging = []
        followup = False
        for wi in self.wis:
            parsed = frontmatter.parse_frontmatter(lane_integration_steps.local_wi_text(wi))
            if parsed is None:
                raise _Refused(f"WIを読めない: {wi}")
            if frontmatter.has_merge_branch(parsed[0]):
                merging.append(wi)
            followup = followup or parsed[0].get("source") == PERIODIC_FOLLOWUP_SOURCE
        if merging and len(merging) < len(self.wis):
            raise _Refused(Check.MISTAKE.explain(f"merge_branchを持つ項目と持たない項目が混ざる: {', '.join(merging)}"))
        if merging:
            self.check_merge_startable()
        elif len(self.wis) != 1:
            raise _Refused(Check.MISTAKE.explain(f"割当のWIが1件でない（{len(self.wis)}件）"))
        elif self.data["model"] is None:
            raise _Refused(Check.MISTAKE.explain("通常AWIには--modelが要る"))
        elif followup and not self.resumed:
            raise _Refused(
                Check.MISTAKE.explain(
                    "定期追従のAWIは、作業ツリーの外の確認記録へ判定を保存するため、lane-runでは完了できない。execで担当を起動する"
                )
            )
        else:
            self.data["wi"] = self.wis[0]
            if not self.resumed:
                self.check_integrable()
        if not self.resumed and self.git("status", "--porcelain"):
            raise _Refused(Check.DATA.explain("このコマンドの記録がないのに、作業ツリーに未commitの変更がある"))

    def check_integrable(self) -> None:
        """統合できない場所では、統合の直前で止まらないよう、始める前に断る。  pyfltr: allow-comment"""
        repo = git_remote.resolve_repo_identifier(str(self.registration["repo"]))
        if repo is not None and not publisher_gate.can_publish(repo):
            raise _Refused(
                Check.AUTHORITY.explain(
                    f"{repo}の公開担当は別の場所で、lane-runは統合の直前で止まる。"
                    "execで担当を起動し、レビューの後にatk lane handoffで公開担当へ渡す"
                )
            )

    def check_merge_startable(self) -> None:
        if self.data["model"] is not None:
            raise _Refused(Check.MISTAKE.explain("マージ用AWIはモデルを起動しないため、--modelを受け付けない"))
        if self.completed("select") is None:
            self.data["merge"] = {"included": [], "excluded": []}
            return
        included, excluded = ({item["wi"] for item in self.data["merge"][key]} for key in ("included", "excluded"))
        if not included <= set(self.wis) <= included | excluded:
            raise _Refused(Check.OWNER.explain("取り込む項目を選んだ後に、割当が変わった"))

    def wi_text(self) -> str:
        return lane_integration_steps.local_wi_text(self.wi)

    def completed(self, name: str, index: int = 0) -> dict[str, typing.Any] | None:
        found = [step for step in self.steps if step["step"] == name and step["status"] == "done"]
        return found[index] if index < len(found) else None

    def begin(self, name: str, model: str | None, session_id: str | None) -> dict[str, typing.Any]:
        step = {
            "step": name,
            "role": f"lane-run-{name}",
            "model": model,
            "session_id": session_id,
            "started_at": _now(),
            "ended_at": None,
            "cost_usd": None,
            "output": None,
            "head": None,
            "status": "running",
        }
        self.steps.append(step)
        self.data["outcome"] = None
        self.launched = True
        self.save()
        print(f"工程: {name}", flush=True)
        return step

    def end(self, step: dict[str, typing.Any], status: str) -> None:
        step.update(ended_at=_now(), head=self.git("rev-parse", "HEAD"), status=status)
        self.save()

    @contextlib.contextmanager
    def command_step(self, name: str) -> Generator[None]:
        """会話を持たない工程を記録し、止まれば失敗として残す。  pyfltr: allow-comment"""
        step = self.begin(name, None, None)
        try:
            yield
        except _STOPS:
            self.end(step, "failed")
            raise
        if (path := self.output_path(".log")).is_file():
            step["output"] = str(path)
        self.end(step, "done")

    def output_path(self, suffix: str) -> pathlib.Path:
        return self.directory / f"{len(self.steps):02}-{self.steps[-1]['step']}{suffix}"

    def check_quota(self, name: str) -> None:
        if self.override is not None and self.override not in self.data["quota_overrides"]:
            self.data["quota_overrides"].append(self.override)
        # 起動済みのレーンの続きの工程と、理由を渡した起動は、着手済みの作業を仕上げる起動に数える。  pyfltr: allow-comment
        if (reason := self.blocked_reason(self.launched or self.override is not None)) is None:
            return
        # 仕上げの起動なら通る時は、上限到達ではなくペース保護が新しい作業を止めている。  pyfltr: allow-comment
        if not self.launched and self.override is None and self.blocked_reason(True) is None:
            # 理由に続く共用の「次の操作」はリセット待ちだけを示すため、この入口の操作へ置き換える。  pyfltr: allow-comment
            raise _Refused(
                f"Claudeの週の利用枠のペース保護が起動を止めている: {reason.partition(_NEXT_ACTION)[0]}{_NEXT_ACTION}"
                "着手済みの作業の仕上げなら、同じコマンドに`--quota-override <理由>`を付けて再実行する。"
                "新しい作業は枠のリセット後へ回す"
            )
        if not self.launched:
            raise _Refused(Check.AUTHORITY.explain(f"Claudeの利用枠の保護が起動を止めている: {reason}"))
        raise _Blocked(name, "environment", Check.AUTHORITY.explain(f"Claudeの利用枠の保護が起動を止めた: {reason}"))

    def claude(
        self,
        name: str,
        model: str,
        prompt: str,
        *,
        resume: str | None = None,
        check: Callable[[str], _Blocked | None] = lambda _text: None,
    ) -> dict[str, typing.Any]:
        self.check_quota(name)
        session_id = resume or str(uuid.uuid4())
        writes = name in _WRITES
        tools = _WRITE_TOOLS if writes else _READ_TOOLS
        step = self.begin(name, model, session_id)
        prompt_path = self.output_path(".prompt.md")
        prompt_path.write_text(prompt, encoding="utf-8")
        raw, errors = self.output_path(".json"), self.output_path(".stderr")
        argv = [
            shutil.which("claude") or "claude",
            *("-p", "--model", model, "--effort", "medium", "--output-format", "json"),
            *("--tools", tools, "--allowedTools", tools, "--disallowedTools", *_DENIED),
            *("--setting-sources", "project", "--strict-mcp-config"),
            # commitのhookがプロジェクトのスキルの起動を求めるため、書き込む工程では無効にしない。  pyfltr: allow-comment
            *(() if writes else ("--disable-slash-commands",)),
            *("--max-budget-usd", str(_BUDGETS[name]), "--resume" if resume else "--session-id", session_id),
        ]
        with prompt_path.open("rb") as stdin, raw.open("wb") as stdout, errors.open("wb") as stderr:
            returncode = subprocess.run(
                argv,
                cwd=self.worktree,
                env=_child_environment(name),
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                check=False,
                pass_fds=(self.lock,) if os.name == "posix" else (),
            ).returncode
        try:
            result = json.loads(raw.read_text(encoding="utf-8"))
        except ValueError:
            result = {}
        text = result.get("result") or ""
        output = self.output_path(".md")
        output.write_text(text, encoding="utf-8")
        total = result.get("total_cost_usd")
        if total is not None:
            # 再開した会話の`total_cost_usd`は前の工程の分を含む累計で返る。  # pyfltr: allow-comment
            total -= sum(past["cost_usd"] or 0 for past in self.steps if past["session_id"] == session_id)
        step.update(output=str(output), cost_usd=total)
        failure: _Blocked | None
        if result.get("subtype") == "error_max_budget_usd":
            failure = _Blocked(name, "other", f"費用の上限（{_BUDGETS[name]}ドル）に達した")
        elif returncode or result.get("is_error") or not text:
            detail = text or errors.read_text(encoding="utf-8", errors="replace").strip()[-500:] or "結果がない"
            failure = _Blocked(name, "environment", f"claudeが終了{returncode}で失敗した: {detail}")
        else:
            failure = check(text)
        self.end(step, "done" if failure is None else "failed")
        if failure is not None:
            raise failure
        return step

    def manual(self, name: str) -> str:
        text = (_MANUALS / f"{name}.md").read_text(encoding="utf-8")
        return f"{text}\n# 作業項目: {self.wi}\n\n{self.wi_text()}\n"

    def check_written(self, name: str, text: str) -> _Blocked | None:
        if _SKILL_UNAVAILABLE.match(text.strip()):
            handoff = _SKILL_HANDOFF.format(worktree=self.worktree, wi=self.wi)
            return _Blocked(name, "environment", text.strip(), handoff=handoff)
        if _CANNOT_CONTINUE.match(text.strip()):
            return _Blocked(name, "question", text.strip())
        if changes := self.git("status", "--porcelain"):
            return _Blocked(name, "other", f"未commitの変更が残っている:\n{changes}")
        if self.wi not in self.git("log", "--format=%(trailers:key=WI,valueonly)", f"{self.target}..HEAD").splitlines():
            return _Blocked(name, "other", f"最後の段落に`WI: {self.wi}`を書いたcommitがない")
        return None

    def write(self, name: str, model: str, session_id: str | None = None, request: str = "") -> dict[str, typing.Any]:
        """実装か直しを1回行う。会話の記録があれば続け、なければ手順と下調べから新しく始める。  pyfltr: allow-comment"""
        last = self.steps[-1]
        if last["step"] == name and last["status"] == "failed":
            session_id = last["session_id"]
            request = f"{_RESUME}\n\n{self.stopped}\n\n{request}"
        resume = session_id if _has_conversation(session_id) else None
        if resume is None:
            research = self.completed("read")
            assert research is not None
            request = f"{self.manual('worker')}\n# 下調べ\n\n{_text(research)}\n\n{request}"
        return self.claude(name, model, request, resume=resume, check=lambda text: self.check_written(name, text))

    def judge(self, name: str, written: dict[str, typing.Any], base: str, session_id: str | None) -> dict[str, typing.Any]:
        """レビューか直しの確認を1回行い、判定を読む。  pyfltr: allow-comment"""
        diff = self.git("diff", base, written["head"])
        material = f"# 差分（{base}..{written['head']}）\n\n{diff}\n\n# 実装の担当の返却\n\n{_text(written)}\n"
        if command := self.verification().argv:
            material += f"\n# 検証\n\n`{shlex.join(command)}`はこのHEADで成功した。同じ範囲の試験を実行し直さない。\n"
        resume = session_id if _has_conversation(session_id) else None
        if name == "check":
            material = (
                "レビューの指摘を直した差分を渡す。指摘がすべて直り、新しい不具合がないかを確かめ、同じ形で返す。\n\n"
                + material
            )
        prompt = material if resume else f"{self.manual('reviewer')}\n{material}"

        def check(text: str) -> _Blocked | None:
            return None if _VERDICT.search(text) else _Blocked(name, "other", "`判定:`の行がない")

        return self.claude(name, "sonnet", prompt, resume=resume, check=check)

    def verification(self, *, integrating: bool = False) -> _Verification:
        """プロジェクトが統合の前に求める検証のargvを返す。定めがなければ空。

        `integrating`では、統合先を取り込んだ後の検証（`integration-verification`、なければ`verification`）を返す。
        pyfltr: allow-comment
        """
        path = self.worktree / "pyproject.toml"
        if not path.is_file():
            return _Verification([], None)
        tool = tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {})
        settings = tool.get("agent-toolkit", {}).get("lane-run", {})
        name = "integration-verification" if integrating and "integration-verification" in settings else "verification"
        argv = settings.get(name, [])
        retry_code = settings.get("verification-retry-exit-code")
        if retry_code is not None and (type(retry_code) is not int or not 1 <= retry_code <= 125):
            raise ValueError(Check.MISTAKE.explain("verification-retry-exit-codeは1〜125の整数で指定する"))
        if not isinstance(argv, list) or not all(isinstance(value, str) and value for value in argv):
            raise ValueError(
                Check.MISTAKE.explain(f"[tool.agent-toolkit.lane-run]の{name}は空でない文字列のargv配列で指定する")
            )
        command = [self.target.removeprefix("refs/heads/") if value == "{target_branch}" else value for value in argv]
        return _Verification([*command, self.git("merge-base", self.target, "HEAD")] if command else [], retry_code)

    def run_verification(self, *, integrating: bool = False) -> _VerificationFailure | None:
        """今のHEADで検証を実行し、失敗した時だけ出力の末尾と全文の所在を返す。  pyfltr: allow-comment"""
        command, retry_code = self.verification(integrating=integrating)
        if not command:
            return None
        path = self.output_path(".log")
        with path.open("a", encoding="utf-8") as log:
            log.write(f"$ {shlex.join(command)}\n")
            log.flush()
            returncode = subprocess.run(
                command,
                cwd=self.worktree,
                env=_child_environment("verify"),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                pass_fds=(self.lock,) if os.name == "posix" else (),
            ).returncode
        if not returncode:
            return None
        tail = path.read_text(encoding="utf-8", errors="replace")[-_FAILURE_LENGTH:]
        if returncode == retry_code:
            return _VerificationFailure(
                f"検証は終了{returncode}で判定待ち。次の操作は下の出力に従い、示されていなければ同じHEADで再実行する。"
                f"出力の全文: {path}\n{tail}",
                True,
            )
        return _VerificationFailure(f"`{shlex.join(command)}`が終了{returncode}で失敗した。出力の全文: {path}\n{tail}", False)

    def verify(self) -> str | None:
        head = self.git("rev-parse", "HEAD")
        passed = any(step["step"] == "verify" and step["status"] == "done" and step["head"] == head for step in self.steps)
        if passed or not self.verification().argv:
            return None
        step = self.begin("verify", None, None)
        failure = self.run_verification()
        step["output"] = str(self.output_path(".log"))
        self.end(step, "done" if failure is None else "failed")
        if failure is not None and failure.retry_same_head:
            raise _Blocked("verify", "other", failure.detail)
        return failure.detail if failure is not None else None

    def verified(self, written: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """実装か直しの結果を検証に通し、失敗は同じ会話が1回だけ直す。合格した書き込みの工程を返す。  pyfltr: allow-comment"""
        following = self.steps[self.steps.index(written) + 1 :]
        own = list(itertools.takewhile(lambda step: step["step"] in {"verify", "repair"}, following))
        repairs = [step for step in own if step["step"] == "repair"]
        repaired = next((step for step in repairs if step["status"] == "done"), None)
        # 次の工程へ進んだ後の再開では、作業ツリーは後の直しか取り込みの状態なので、合格を取り直さない。  pyfltr: allow-comment
        if len(own) < len(following):
            return repaired or written
        # 直しの途中で止まった時は、残った変更があるため検証せずに直しを続ける。  pyfltr: allow-comment
        failure = "" if repairs and repaired is None else self.verify()
        if failure is None:
            return repaired or written
        if repaired is None:
            request = (
                "統合の前の検証が失敗した。原因を直し、試し、commitして、手順の「返すもの」を変更の全体について返す。"
                f"\n\n# 検証の結果\n\n{failure or self.last_failure()}\n"
            )
            repaired = self.write("repair", written["model"], written["session_id"], request)
            failure = self.verify()
            if failure is None:
                return repaired
        raise _Blocked("verify", "other", failure)

    def last_failure(self) -> str:
        step = next(step for step in reversed(self.steps) if step["step"] == "verify")
        return f"出力の全文: {step['output']}\n{_text(step)[-_FAILURE_LENGTH:]}"

    def develop(self) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
        """下調べからレビューの合格まで進め、最後の実装の工程と、合格を出した工程を返す。  pyfltr: allow-comment"""
        model = self.data["model"]
        if self.completed("read") is None:
            self.claude("read", "haiku", self.manual("reader"))
        written = self.verified(self.completed("work") or self.write("work", model))
        base = self.git("merge-base", self.target, written["head"])
        verdict = review = self.completed("review") or self.judge("review", written, base, None)
        # Sonnetの直しで修正要が残った時だけ、Opusが同じ会話を引き継いでもう1回直す。  pyfltr: allow-comment
        for index, fixer in enumerate([model, "opus"] if model == "sonnet" else [model]):
            if _passed(verdict):
                break
            before = written["head"]
            request = (
                f"レビューの指摘を直し、試し、commitして、手順の「返すもの」を返す。\n\n# レビューの結果\n\n{_text(verdict)}\n"
            )
            written = self.verified(self.completed("fix", index) or self.write("fix", fixer, written["session_id"], request))
            verdict = self.completed("check", index) or self.judge("check", written, before, review["session_id"])
        if not _passed(verdict):
            raise _Blocked(verdict["step"], "other", Check.MISTAKE.explain(f"直した後も修正要が残った:\n{_text(verdict)}"))
        return written, verdict

    def implementation_note(self, verdict: dict[str, typing.Any]) -> str:
        written = [step for step in self.steps if step["step"] in _WRITES and step["status"] == "done"]
        span = f"{self.registration['initial_head']}..{written[-1]['head']}"
        trailer = ("--fixed-strings", f"--grep=WI: {self.wi}")
        subjects = self.git("log", "--first-parent", "--no-merges", "--reverse", "--format=%s", *trailer, span)
        returns = "\n\n".join(_text(step).strip() for step in written)
        sections = [
            f"lane-runで実装し、レビューに合格した。\n変更の要点:\n{subjects}",
            f"実装の担当の返却:\n{returns}",
            f"レビューの判定:\n{_text(verdict).strip()}",
        ]
        # 作業項目の節の構造を変えないよう、返却の見出し記号を外す。  pyfltr: allow-comment
        note = re.sub(r"^#+ +", "", "\n\n".join(sections), flags=re.MULTILINE)
        if sources := list(dict.fromkeys(source for found in _WATCH.findall(returns) for source in found.split(","))):
            note = "\n".join(line for line in note.splitlines() if not _WATCH.search(line))
            note += f"\n監視: source={','.join(sources)}"
        return note

    def write_manifest(self, target: pathlib.Path, notes: dict[str, str]) -> pathlib.Path:
        """採用メモのある項目を採用し、割当の残りを処置せずに残すmanifestを書く。  pyfltr: allow-comment"""
        rows = []
        for wi in self.wis:
            commands = []
            if wi in notes:
                path = self.directory / f"note-{wi}"
                path.write_text(notes[wi] + "\n", encoding="utf-8")
                adopt = ("wi", "adopt", wi, "--target-repo", str(target), "--note-file", str(path))
                commands.append(lane_integration_steps.atk_script(*adopt))
            rows.append({"name": wi, "commands": commands})
        manifest = self.directory / "manifest.json"
        content = {"plans": [], "wis": rows, "processed_wis": [wi for wi in self.wis if wi in notes]}
        manifest.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        return manifest

    def atk(self, cwd: pathlib.Path, *arguments: str) -> str:
        completed = subprocess.run(
            lane_integration_steps.atk_script(*arguments),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            pass_fds=(self.lock,) if os.name == "posix" else (),
        )
        with self.output_path(".log").open("a", encoding="utf-8") as log:
            log.write(f"$ atk {' '.join(arguments)}\n{completed.stdout}{completed.stderr}\n")
        if completed.returncode:
            with contextlib.suppress(json.JSONDecodeError):
                if "target_advanced" in json.loads(completed.stdout):
                    raise _TargetAdvanced
            raise ValueError(completed.stderr.strip()[-1500:] or f"終了{completed.returncode}")
        return completed.stdout

    def integration(self, adopting: set[str]) -> dict[str, typing.Any]:
        """所有登録の統合の状態のうち、`adopting`だけを採用するものを返す。  pyfltr: allow-comment"""
        state = json.loads(self.record_path.read_text(encoding="utf-8")).get("integration")
        if state is None or {row["name"] for row in state["input"]["manifest"]["wis"] if row["commands"]} != adopting:
            return {}
        return state

    def merge(self, step: str, revision: str, label: str) -> None:
        try:
            self.git("-c", "submodule.recurse=false", "merge", "--no-edit", revision)
        except ValueError as error:
            files = self.git("diff", "--name-only", "--diff-filter=U")
            self.abort_merge()
            raise _Blocked(step, "conflict", f"{label}の取り込みが競合した: {files or error}") from error

    def abort_merge(self) -> bool:
        if not pathlib.Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")).exists():
            return False
        self.git("merge", "--abort")
        return True

    def take_in(self) -> str:
        """マージ用の項目を選んで取り込み、検証に合格したHEADを返す。  pyfltr: allow-comment"""
        if verified := self.completed("verify"):
            return verified["head"]
        self.abort_merge()
        selection: lane_run_merge.Selection = self.data["merge"]
        if self.completed("select") is None:
            if not self.verification().argv:
                raise _Blocked(
                    "select",
                    "other",
                    Check.MISTAKE.explain("pyproject.tomlの[tool.agent-toolkit.lane-run]にverificationの定めがない"),
                )
            with self.command_step("select"):
                repo = pathlib.Path(self.registration["repo"])
                selection = self.data["merge"] = lane_run_merge.select(
                    {wi: lane_integration_steps.local_wi_text(wi) for wi in self.wis},
                    self.worktree,
                    self.registration["base_branch"],
                    lambda wi, head: self.atk(repo, "wi", "verify-merge", wi, "--head", head),
                )
                if not selection["included"]:
                    raise _Blocked(
                        "select",
                        "other",
                        Check.MISTAKE.explain("取り込める項目がない。" + lane_run_merge.excluded_text(selection)),
                    )
        if self.completed("merge") is None or not lane_records.is_ancestor(self.worktree, self.target, "HEAD"):
            with self.command_step("merge"):
                if changes := self.git("status", "--porcelain"):
                    raise _Blocked("merge", "other", Check.DATA.explain(f"未commitの変更が残っている:\n{changes}"))
                self.merge("merge", self.target, "統合先")
                for item in {row["branch"]: row for row in selection["included"]}.values():
                    self.merge("merge", item["head"], f"{item['wi']}（{item['branch']}）")
        if (failure := self.verify()) is not None:
            raise _Blocked("verify", "other", failure)
        return self.git("rev-parse", "HEAD")

    def integrate(self, approved: str, notes: dict[str, str]) -> dict[str, typing.Any]:
        """合格したHEADへ統合先を取り込み、`atk lane integrate`で採用まで終えた統合の状態を返す。  pyfltr: allow-comment"""
        self.abort_merge()
        target = lane_integration_input.default_target_worktree(
            pathlib.Path(self.registration["repo"]), self.registration["base_branch"]
        )
        command = ["lane", "integrate", "--record", str(self.record_path)]
        command += ["--manifest", str(self.write_manifest(target, notes))]
        for _ in range(_TARGET_ADVANCE_LIMIT):
            state = self.integration(set(notes))
            if state.get("phase") == "finalized":
                return state
            if state.get("phase") == "git-integrated":
                self.atk(target, *command, "--reviewed-head", state["input"]["reviewed_head"], "--run-verification")
                continue
            if changes := self.git("status", "--porcelain"):
                raise _Blocked("integrate", "other", Check.DATA.explain(f"未commitの変更が残っている:\n{changes}"))
            if self.git("rev-list", "--first-parent", "--no-merges", f"{approved}..HEAD") or not lane_records.is_ancestor(
                self.worktree, approved, "HEAD"
            ):
                raise _Blocked("integrate", "other", Check.MISTAKE.explain(f"合格したHEAD（{approved}）の後に変更がある"))
            if not lane_records.is_ancestor(self.worktree, self.target, "HEAD"):
                self.merge("integrate", self.target, "統合先")
            head = self.git("rev-parse", "HEAD")
            # 専用の検証は、レビューの前に確かめていない内容を含むため、合格したHEADのままでも実行する。  pyfltr: allow-comment
            unverified = head != approved or self.verification(integrating=True) != self.verification()
            if unverified and (failure := self.run_verification(integrating=True)):
                # 順番を待つ検証の間に統合先が進んだ時は、取り込み直して検証する。  pyfltr: allow-comment
                if failure.retry_same_head and not lane_records.is_ancestor(self.worktree, self.target, "HEAD"):
                    continue
                status = "は判定待ち" if failure.retry_same_head else "が失敗した"
                raise _Blocked("integrate", "other", f"統合先を取り込んだ後の検証{status}: {failure.detail}")
            reviewed = ["--reviewed-head", head]
            if state and state.get("new_head", state["old_head"]) == head:
                reviewed = ["--reviewed-head", state["input"]["reviewed_head"]]
            else:
                if state:
                    reviewed.append("--restart-review")
                self.atk(target, *command, *reviewed, "--check-only", "--omit-check-names")
            try:
                if self.data["merge"]:
                    lane_merge_groups.require_complete(
                        private_notes.default_private_notes(), {wi: lane_integration_steps.local_wi_text(wi) for wi in notes}
                    )
                self.atk(target, *command, *reviewed, "--run-verification")
            except _TargetAdvanced:
                continue
            except ValueError as error:
                conflicted = self.abort_merge()
                # 取り込んだ後に統合先が進むと、統合の入力の検査がmerge後の検証を求めて拒否する。  pyfltr: allow-comment
                if not conflicted and not lane_records.is_ancestor(self.worktree, self.target, "HEAD"):
                    continue
                kind: _BlockerKind = "conflict" if conflicted else "other"
                raise _Blocked("integrate", kind, f"`atk lane integrate`が失敗した: {error}") from error
        raise _Blocked("integrate", "other", "統合先が進み続けて統合できない")

    def report(self, values: dict[str, typing.Any]) -> pathlib.Path:
        """`atk lane report`と同じ検査で報告を保存する。委譲元への通知は送らない。  pyfltr: allow-comment"""
        branch = f"refs/heads/{self.registration['branch']}"
        values = {"lane_id": self.registration["lane"], "head": self.git("rev-parse", branch), "wis": self.handled(), **values}
        draft = self.directory / "report.json"
        draft.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
        args = argparse.Namespace(record=self.record_path, file=str(draft), schema=False, force=False, reason=None)
        with contextlib.redirect_stdout(io.StringIO()) as saved, contextlib.redirect_stderr(io.StringIO()) as problems:
            code = lane_report.dispatch(args)
        if code:
            raise ValueError(f"報告を保存できない: {problems.getvalue().strip()}")
        path = pathlib.Path(json.loads(saved.getvalue())["report"])
        self.data["outcome"] = {"phase": values["phase"], "report": str(path)}
        self.save()
        return path

    def handled(self) -> list[str]:
        """このコマンドが取り込む項目。選ぶ前と全件を外した時は、割当の全件。  pyfltr: allow-comment"""
        included = [item["wi"] for item in self.data["merge"]["included"]] if self.data["merge"] else []
        return included or self.wis

    def summary(self, result: str) -> str:
        """要約の上限を超えた分は、記録の`merge.excluded`で読める。  pyfltr: allow-comment"""
        handled = self.handled()
        subject = handled[0] if len(handled) == 1 else f"{len(handled)}件"
        excluded = lane_run_merge.excluded_text(self.data["merge"]) if self.data["merge"] else ""
        return f"{subject}を{result}。記録: {self.directory / 'record.json'}。{excluded}"[:_SUMMARY_LENGTH]

    def finish(self) -> pathlib.Path:
        values: dict[str, typing.Any] = {}
        if self.data["merge"] is None:
            written, verdict = self.develop()
            approved = written["head"]
            notes = {self.wi: self.implementation_note(verdict)}
            values["review"] = {"verdict": "pass", "record": verdict["output"], "head": approved}
        else:
            approved = self.take_in()
            notes = {
                item["wi"]: lane_run_merge.adoption_note(item, lane_integration_steps.local_wi_text(item["wi"]))
                for item in self.data["merge"]["included"]
            }
        with self.command_step("integrate"):
            state = self.integrate(approved, notes)
            documents = json.loads(
                self.atk(
                    pathlib.Path(self.registration["repo"]),
                    *("run-script", "agent-doc-changes", "--", state["new_base"], state["integrated_head"]),
                )
            )
        return self.report(
            {
                **values,
                "phase": "integrated",
                "summary": self.summary("lane-runで統合した"),
                "integrated_head": state["integrated_head"],
                "merge": True,
                "outcome": {
                    "plans": [],
                    "adopted": list(notes),
                    "rejected": [],
                    "deferred": [],
                    "agent_docs": documents,
                },
            }
        )

    def report_blocked(self, error: Exception) -> pathlib.Path:
        step = error.step if isinstance(error, _Blocked) else self.steps[-1]["step"]
        kind = error.kind if isinstance(error, _Blocked) else "other"
        handoff = error.handoff if isinstance(error, _Blocked) else ""
        location = f"工程: {step}。記録: {self.directory / 'record.json'}。"
        return self.report(
            {
                "phase": "blocked",
                "summary": self.summary(f"lane-runで進め、工程{step}で統合せずに止まった"),
                "blocker": {"kind": kind, "detail": f"{handoff}{location}理由: {error}"[:2000]},
            }
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script lane-run",
        description=(
            "レーンに割り当てた通常AWI1件を、下調べ・実装・検証・レビュー・直し・統合の順に終わりまで進める。"
            "割当の全件がmerge_branchを持つマージ用AWIなら、モデルを使わずに、選ぶ・取り込む・検証・統合の順に進める。"
            "そのまま取り込めない項目は、理由を報告に載せて外す。"
            "検証は、作業ツリーのpyproject.tomlの[tool.agent-toolkit.lane-run]のverification（argv配列）の末尾に"
            "統合先との分岐点のOIDを付けて実行する。{target_branch}は統合先に展開する。"
            "integration-verificationがあれば、統合先を取り込んだ後はverificationの代わりにそれを実行する。"
            "verification-retry-exit-codeに指定した終了値は判定待ちとして同じHEADを再検証する。"
            "検証の定めがなければ、通常AWIでは省き、マージ用AWIでは取り込まずに止まる。"
            "止まった後に同じコマンドを実行すると、終えた工程を繰り返さずに続ける。"
            "標準出力の最後の行は、報告を保存した時は`報告: <JSONの絶対パス>`、"
            "何も起動せずに断った時は`続行できない区分: 未起動（<理由>）`になる。"
        ),
    )
    parser.add_argument(
        "--record", type=pathlib.Path, metavar="PATH", required=True, help="atk lane createが返した所有登録の絶対パス。"
    )
    parser.add_argument(
        "--model",
        choices=("opus", "sonnet"),
        metavar="MODEL",
        help="実装に使うモデル（opusかsonnet）。通常AWIでは必須で、マージ用AWIでは指定できない。",
    )
    parser.add_argument(
        "--quota-override",
        metavar="REASON",
        help="着手済みの作業を仕上げるため、Claudeの利用枠の保護を越えて起動する理由。"
        "基準は`agents_server`の`claude_quota_override`と同じ。",
    )
    return parser


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _start(args: argparse.Namespace, blocked_reason: Callable[[bool], str | None]) -> int:
    record_path = args.record.resolve()
    registration = dict(lane_report.read_record(record_path))
    directory = _run_directory(record_path, registration)
    directory.mkdir(parents=True, exist_ok=True)
    with _exclusive(directory) as lock, _sole_worker(record_path, registration):
        _sweep(directory)
        run = _Run(record_path, registration, directory, args, lock, blocked_reason)
        run.check_startable()
        try:
            path = run.finish()
        except _STOPS as error:
            if not run.launched and not isinstance(error, _Blocked):
                raise
            try:
                path = run.report_blocked(error)
            except _STOPS as unsaved:
                raise _Unreported(f"{error}。{unsaved}") from error
        print(f"報告: {path}")
        return 0 if run.data["outcome"]["phase"] == "integrated" else 1


def main(argv: Sequence[str] | None = None, *, blocked_reason: Callable[[bool], str | None]) -> int:
    """`blocked_reason`はClaudeの利用枠の保護が起動を止める理由を返し、層をまたぐため入口が渡す。  pyfltr: allow-comment

    引数は、着手済みの作業を仕上げる起動か。
    """
    args = _build_parser().parse_args(argv)
    try:
        return _start(args, blocked_reason)
    except (_Refused, _Unreported, *lane_records.record_errors()) as error:
        label = "停止" if isinstance(error, _Unreported) else "未起動"
        print(f"続行できない区分: {label}（{_one_line(error)}）")
        return 1
