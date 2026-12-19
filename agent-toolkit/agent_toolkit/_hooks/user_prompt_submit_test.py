"""agent-toolkit/agent_toolkit/_hooks/user_prompt_submit.py のテスト。

subprocessで起動しexit code・状態ファイルの内容を検証する。
スラッシュコマンド起動時のセッション状態フラグ書き込みを網羅検証する。

"""

import io
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable

import pytest

from agent_toolkit import hook
from agent_toolkit._atk import run_skill_batch_hook
from agent_toolkit._common import automated_prompt, session_state, skill_modes
from agent_toolkit._hooks import progress_self_check
from agent_toolkit._hooks.notice_text import VERIFICATION_NOTICE_BODY
from agent_toolkit._testing import fork_runner as _fork_runner
from agent_toolkit._testing.helpers import _read_state as _read_full_state

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _SCRIPTS_DIR / "hook.py"
_NOTICE_PATTERN = re.compile(
    r"<atk-auto"
    r'(?=[^>]*\ssource="user_prompt_submit")'
    r'(?=[^>]*\skind="notice")[^>]*>\n',
)
_NOTICE_BOUNDARY_PATTERN = re.compile(r"</?atk-auto\b[^>]*>")


@pytest.fixture(autouse=True)
def _local_plugin_root(monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT", raising=False)


def _read_state(state_dir: pathlib.Path, session_id: str) -> dict:
    """進捗のセルフチェックの時刻を除いたセッション状態を返す。

    セルフチェックは発話の種類によらず全てのUserPromptSubmitで時刻を記録する。
    本モジュールは発話の種類ごとの状態の違いを検証するため、その記録を比較の対象から外す。
    セルフチェック自体の記録は`progress_self_check_test.py`が検証する。
    """
    state = _read_full_state(state_dir, session_id)
    state.pop(progress_self_check.STATE_KEY, None)
    return state


def _write_state(session_id: str, state: dict) -> None:
    assert session_state.update_state(session_id, lambda _previous: state)


def _notice_bodies(context: str) -> list[str]:
    bodies: list[str] = []
    depth = 0
    body_start = 0
    for boundary in _NOTICE_BOUNDARY_PATTERN.finditer(context):
        if boundary.group().startswith("</"):
            assert depth > 0
            depth -= 1
            if depth == 0:
                assert context[boundary.start() - 1] == "\n"
                bodies.append(context[body_start : boundary.start() - 1])
            continue
        if depth == 0:
            opening = _NOTICE_PATTERN.match(context, boundary.start())
            assert opening is not None and opening.end() == boundary.end() + 1
            body_start = opening.end()
        depth += 1
    assert depth == 0 and bodies
    return bodies


def _session_title(result: subprocess.CompletedProcess[str]) -> str | None:
    if not result.stdout:
        return None
    return json.loads(result.stdout)["hookSpecificOutput"].get("sessionTitle")


def _run(
    payload: dict | str,
    *,
    state_dir: pathlib.Path,
    home_dir: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return _run_subcommand("user_prompt_submit", payload, state_dir=state_dir, home_dir=home_dir)


def _run_subcommand(
    subcommand: str,
    payload: dict | str,
    *,
    state_dir: pathlib.Path,
    home_dir: pathlib.Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    env = os.environ.copy()
    env["TMPDIR"] = str(state_dir)
    env["TEMP"] = str(state_dir)
    env["TMP"] = str(state_dir)
    if home_dir is not None:
        env["HOME"] = str(home_dir)
    env.update(extra_env or {})
    return _fork_runner.run_script(_SCRIPT, argv=(subcommand,), input=text, env=env)


def test_usage_limit_resume_prompt_is_machine_injected(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    module = _SCRIPTS_DIR.parent / "hooks" / "usage_limit_resume.ts"
    script = tmp_path / "usage-limit-prompt.mjs"
    script.write_text(
        "const {usageLimitResumePrompt} = await import(process.argv[2]);\n"
        "process.stdout.write(usageLimitResumePrompt(process.argv[3]));\n",
        encoding="utf-8",
    )
    generated = subprocess.run(
        ["node", str(script), module.as_uri(), str(_SCRIPTS_DIR.parent)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=host_environ(),
        check=False,
    )
    assert generated.returncode == 0, generated.stderr
    assert generated.stdout.startswith('<atk-auto source="usage-limit-resume" kind="notice">\n')
    document = _SCRIPTS_DIR.parent / "skills/report-to-user/references/usage-limit.md"
    assert document.is_file()
    assert json.dumps(str(document), ensure_ascii=False) in generated.stdout
    result = _run({"session_id": "usage-limit", "prompt": generated.stdout}, state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "発話の理解" not in result.stdout


class TestMachineInjectedTurn:
    @staticmethod
    @pytest.mark.parametrize(
        ("payload_extra", "prompt"),
        [
            ({"source": "system"}, "状況を確認する。"),
            (
                {},
                '<agent-toolkit-auto-inserted source="agent-toolkit/periodic-recheck" kind="periodic-recheck">\n確認する。',
            ),
            ({}, "<task-notification>完了</task-notification>"),
            (
                {},
                '<agent-toolkit-auto-inserted source="agent-toolkit/process-loop" kind="goal">'
                "継続</agent-toolkit-auto-inserted>",
            ),
            (
                {},
                '<agent-toolkit-auto-inserted source="agent-toolkit/agents-server" kind="agent-delivery">'
                "委譲指示</agent-toolkit-auto-inserted>",
            ),
        ],
    )
    def test_no_notice_and_no_timestamp(
        payload_extra: dict,
        prompt: str,
        tmp_path: pathlib.Path,
    ) -> None:
        sid = "machine-injected"
        result = _run({"session_id": sid, "prompt": prompt, **payload_extra}, state_dir=tmp_path)

        assert result.returncode == 0
        context = ""
        if result.stdout:
            context = json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")
        assert VERIFICATION_NOTICE_BODY not in context
        assert "発話の理解" not in context

    @staticmethod
    def test_source_user_keeps_current_behavior(tmp_path: pathlib.Path) -> None:
        sid = "source-user"
        result = _run({"session_id": sid, "prompt": "通常の入力", "source": "user"}, state_dir=tmp_path)

        assert result.returncode == 0
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert context.count("<atk-auto ") == 1 and "発話の理解" in context
        evidence = _read_state(tmp_path, sid)["termination_evidence"]
        assert evidence["inputs"][evidence["last_input"]]["text"] == "通常の入力"

    @staticmethod
    def test_normal_prompt_after_machine_turn_keeps_context_notice(tmp_path: pathlib.Path) -> None:
        sid = "machine-then-user"
        _run(
            {"session_id": sid, "prompt": '<atk-auto source="progress-self-check" kind="notice">\n確認する。'},
            state_dir=tmp_path,
        )
        result = _run({"session_id": sid, "prompt": "実際の依頼"}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"] if result.stdout else ""
        assert "confirm-with-user/SKILL.md" not in context
        assert "cat --" not in context and "Get-Content" not in context
        assert VERIFICATION_NOTICE_BODY not in context


class TestSlashCommandDetection:
    @pytest.mark.parametrize(
        ("prompt", "codex"),
        [
            ("/agent-toolkit:write-plan", False),
            ("/write-plan", False),
            ("/atk-mode write-plan", False),
            ("$agent-toolkit:write-plan", True),
            ("$write-plan", True),
            ("$atk-mode write-plan", True),
        ],
    )
    def test_plan_command_does_not_record_plan_start(self, tmp_path: pathlib.Path, prompt: str, *, codex: bool) -> None:
        sid = "manual-write-plan"
        payload = {"session_id": sid, "prompt": prompt, **({"model": "gpt-5"} if codex else {})}
        result = _run(payload, state_dir=tmp_path)

        assert result.returncode == 0
        assert _read_state(tmp_path, sid).get("plan_mode_skill_invoked") is None

    @pytest.mark.parametrize(
        ("prompt", "autonomous"),
        [
            ("/atk-mode process-wi", True),
            ("/agent-toolkit:atk-mode process-wi all-repos", True),
            (f"/{skill_modes.PROCESS_WI}", True),
            ("/atk-mode process-loop", True),
            ("/agent-toolkit:process-loop", True),
            ("/agent-toolkit:process-loop all-repos 急ぎから", True),
            ("$atk-mode process-loop", True),
            ("$agent-toolkit:process-loop", True),
            (f"${skill_modes.PROCESS_WI}", True),
            ("/atk-mode process-wi-extra", False),
            ("/atk-mode process-loop-extra", False),
            ("/atk-mode implement process-loopを直して", False),
        ],
    )
    def test_user_naming_autonomous_work_starts_it(self, tmp_path: pathlib.Path, prompt: str, autonomous: bool):
        sid = "entry-autonomous"
        host_fields = {"model": "gpt-5"} if prompt.startswith("$") else {}
        result = _run(
            {"session_id": sid, "prompt": prompt, **host_fields},
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        assert bool(_read_state(tmp_path, sid).get("process_wi_skill_invoked")) is autonomous


@pytest.mark.parametrize(
    ("prompt", "host_fields", "work", "mode"),
    [
        ("/atk-mode implement 前にclaude <=> codexのバランスを作ってもらったけど", {}, "implement", None),
        ("$atk-mode implement 前に作った案を見直したい", {"model": "gpt-5"}, "implement", None),
        ("/agent-toolkit:atk-mode process-wi all-repos", {}, "process-wi", "all-repos"),
        ("/atk-mode", {}, None, None),
        ("/atk-mode 前に作った案を見直したい", {}, None, None),
    ],
)
def test_entry_work_notice(tmp_path, prompt, host_fields, work, mode):
    result = _run({"session_id": "entry-work", "prompt": prompt, **host_fields}, state_dir=tmp_path)
    assert result.returncode == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    notices = [body for body in _notice_bodies(context) if "起動入力の先頭の語" in body]
    if work is None:
        assert not notices
        return
    (notice,) = notices
    assert f"`{work}`" in notice
    assert f"スキル`agent-toolkit:{work}`を起動" in notice
    if mode is not None:
        assert f"`{mode}`" in notice
    assert "前に" not in notice


@pytest.mark.parametrize(("command", "host_fields"), [("/atk-mode", {}), ("$atk-mode", {"model": "gpt-5"})])
def test_entry_work_notice_repeats_in_same_session(tmp_path, command, host_fields):
    for arguments in ("前に作った案を見直したい", "次は試験も確認したい"):
        result = _run(
            {"session_id": "repeat-work", "prompt": f"{command} implement {arguments}", **host_fields},
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert any("スキル`agent-toolkit:implement`を起動" in body for body in _notice_bodies(context))


class TestNonMatchingPrompts:
    @staticmethod
    def _assert_no_notice(result: subprocess.CompletedProcess[str]) -> None:

        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert context.count("<atk-auto ") == 1 and "発話の理解" in context

    def test_ignores_non_skill_prompt(self, tmp_path: pathlib.Path):
        sid = "non-skill"
        result = _run(
            {"session_id": sid, "prompt": "通常のユーザー発話です。"},
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        self._assert_no_notice(result)
        state = _read_state(tmp_path, sid)
        assert set(state) == {"termination_evidence", "work_contract_input_sequence", "notice_fingerprints"}
        evidence = state["termination_evidence"]
        assert not evidence["works"]
        assert evidence["inputs"][evidence["last_input"]] == {"text": "通常のユーザー発話です。", "human": True, "offset": 0}

    @pytest.mark.parametrize(("preface", "human"), [("", False), ("この例を確認して:\n", True)])
    def test_hand_back_frame_does_not_consume_human_prompt_notifications(self, tmp_path, preface, human):
        sid = "hand-back"
        prompt = preface + '<agent-message from="reviewer">[Subagent hand-back]\n20261211-100837-001.md\n</agent-message>'
        result = _run({"session_id": sid, "prompt": prompt}, state_dir=tmp_path)
        assert result.returncode == 0 and not result.stderr
        assert ("発話の理解" in result.stdout) is human
        assert ("発話にWIのファイル名がある" in result.stdout) is human
        state = _read_state(tmp_path, sid)
        assert ("work_contract_input_sequence" in state) is human
        assert ("termination_evidence" in state) is human

    @pytest.mark.parametrize(
        ("prompt", "expected_keys"),
        [
            ("<cross-session-message>継続</cross-session-message>", set()),
            (
                "<automated-prompt>継続</automated-prompt>",
                {"termination_evidence"},
            ),
        ],
    )
    def test_old_wrappers_are_not_machine_turns(self, tmp_path: pathlib.Path, prompt: str, expected_keys: set[str]):
        sid = "old-wrapper"
        result = _run({"session_id": sid, "prompt": prompt}, state_dir=tmp_path)

        assert result.returncode == 0
        assert set(_read_state(tmp_path, sid)) == expected_keys | {"work_contract_input_sequence", "notice_fingerprints"}

    def test_unrelated_slash_is_treated_as_user_utterance(self, tmp_path: pathlib.Path):
        sid = "unrelated-slash"
        result = _run(
            {"session_id": sid, "prompt": "/help"},
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        self._assert_no_notice(result)
        assert set(_read_state(tmp_path, sid)) == {
            "termination_evidence",
            "work_contract_input_sequence",
            "notice_fingerprints",
        }

    def test_automated_prompt_receives_no_notice(self, tmp_path: pathlib.Path):
        sid = "automated-prompt"
        goal = automated_prompt.wrap(
            f"`{skill_modes.PROCESS_WI}`を完遂してください。",
            source=automated_prompt.SOURCE_PROCESS_LOOP,
            kind=automated_prompt.KIND_GOAL,
        )
        result = _run(
            {"session_id": sid, "prompt": f"/goal {goal}"},
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        assert result.stdout == ""
        assert _read_state(tmp_path, sid) == {}

    def test_claude_treats_codex_skill_command_as_normal_prompt(self, tmp_path: pathlib.Path):
        sid = "claude-dollar-command"
        result = _run(
            {"session_id": sid, "prompt": f"${skill_modes.PROCESS_WI}"},
            state_dir=tmp_path,
        )

        assert result.returncode == 0
        self._assert_no_notice(result)
        state = _read_state(tmp_path, sid)
        assert set(state) == {"termination_evidence", "work_contract_input_sequence", "notice_fingerprints"}

    def test_codex_treats_claude_skill_command_as_normal_prompt(self, tmp_path: pathlib.Path):
        sid = "codex-slash-command"
        result = _run(
            {
                "session_id": sid,
                "prompt": f"/{skill_modes.PROCESS_WI}",
                "model": "gpt-5",
            },
            state_dir=tmp_path,
        )

        assert result.returncode == 0
        self._assert_no_notice(result)
        state = _read_state(tmp_path, sid)
        assert set(state) == {"termination_evidence", "work_contract_input_sequence", "notice_fingerprints"}

    def test_handles_empty_payload(self, tmp_path: pathlib.Path):
        result = _run("", state_dir=tmp_path)
        assert result.returncode == 0
        sid = "no-prompt"
        result = _run({"session_id": sid}, state_dir=tmp_path)
        assert result.returncode == 0
        assert _read_state(tmp_path, sid) == {}

    def test_ignores_slash_in_middle_of_prompt(self, tmp_path: pathlib.Path):
        sid = "slash-middle"
        result = _run(
            {
                "session_id": sid,
                "prompt": "この会話について書きます。\n/write-plan\n(参考: 上のようにも書けます)",
            },
            state_dir=tmp_path,
        )
        assert result.returncode == 0
        assert _read_state(tmp_path, sid).get("plan_mode_skill_invoked") is None

    def test_codex_normal_prompt_keeps_unrelated_state(self, tmp_path: pathlib.Path):
        sid = "codex-normal-keeps-unrelated"
        _write_state(sid, {"plan_mode_skill_invoked": True})

        result = _run(
            {"session_id": sid, "prompt": "通常のユーザー発話です。", "model": "gpt-5"},
            state_dir=tmp_path,
        )

        assert result.returncode == 0
        assert _read_state(tmp_path, sid)["plan_mode_skill_invoked"] is True

    def test_codex_process_wi_command_keeps_unrelated_state(self, tmp_path: pathlib.Path):
        sid = "codex-process-wi-keeps-unrelated"
        _write_state(sid, {"plan_mode_skill_invoked": True})

        result = _run(
            {"session_id": sid, "prompt": "$atk-mode process-wi", "model": "gpt-5"},
            state_dir=tmp_path,
        )

        state = _read_state(tmp_path, sid)
        assert result.returncode == 0
        assert state["process_wi_skill_invoked"] is True
        assert state["plan_mode_skill_invoked"] is True


# test-copy-contract: 同じコンテキストの最初の入力に、条件の付かない案内を1回だけ配送する契約（再配送は会話の圧縮の後）。
@pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
def test_feedback_rule_is_delivered_once_per_context(tmp_path: pathlib.Path, host_fields: dict) -> None:
    for index, prompt in enumerate(
        (
            "現行契約の規範はどこに書いてある？ AWIへ移した項目は全部消したら？ 別件の検証は続けて。",
            "手戻り多すぎない？品質が悪いのでは？",
            "なんでこれ自分で気付けなかったの？",
        )
    ):
        result = _run({"session_id": "feedback", "prompt": prompt, **host_fields}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        context = json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "") if result.stdout else ""
        if index:
            assert "発話の理解" not in context
            continue
        assert "場合だけ" not in context
        assert "調査より先に" in context
        assert "伝えてください" in context and "`agent-toolkit:confirm-with-user`「手段の選択」" in context
        assert "調査より先に「発話の理解」を伝えてください。" in context
        assert prompt not in context


# test-copy-contract: 発言ごとの案内へ時刻を入れない契約（時刻は要る時に受領側が観測する）。
@pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
def test_human_prompt_notice_carries_no_clock(tmp_path: pathlib.Path, host_fields: dict) -> None:
    result = _run({"session_id": "no-clock", "prompt": "作業を続けて", **host_fields}, state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "受付時刻" not in context
    assert re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", context) is None


class TestExclamationDoesNotTriggerNotice:
    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    @pytest.mark.parametrize("prompt", ["！！直してほしい", "理解が違う！！", "確認\nここです！！", "直してほしい!!"])
    def test_exclamation_alone_adds_no_notice(self, tmp_path: pathlib.Path, host_fields: dict, prompt: str) -> None:
        result = _run({"session_id": "exclamation", "prompt": prompt, **host_fields}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "認識合わせ" not in result.stdout
        output = json.loads(result.stdout)["hookSpecificOutput"]
        bodies = _notice_bodies(output["additionalContext"])
        assert len(bodies) == 1
        assert "発話の理解" in bodies[0]


class TestExampleScopeNotice:
    _PROMPT = (
        "チャット画面の消費CRのバッジの数値とクレジット詳細の数値が一致しないという報告があった。"
        "何か計上されないものがあるバグとか無いか確認して。\n"
        "例えばアプリ呼び出しの分がチャット画面の消費CRのバッジに表示されないとか？\n"
        "（報告者の勘違いの可能性もあるのでそれも含めて調査して。）"
    )
    _UTTERANCE = "resolve-user-input/SKILL.md"

    @classmethod
    def _example_bodies(cls, result: subprocess.CompletedProcess[str]) -> list[str]:
        assert result.returncode == 0, result.stderr
        if not result.stdout:
            return []
        context = json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "")
        return [body for body in _notice_bodies(context) if cls._UTTERANCE in body] if context else []

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    def test_each_example_sentence(self, tmp_path: pathlib.Path, host_fields: dict) -> None:
        lines = ["例えば役割が足りない。", "- QAは例えば`a。b`を使う？", "- 運用者は例えばログとか通知とかを点検する？"]
        prompt = lines[0] + "背景です。\n> 例えば引用\n" + "\n".join(lines)
        result = _run({"session_id": "examples", "prompt": prompt, **host_fields}, state_dir=tmp_path)
        [body] = self._example_bodies(result)
        assert "\n".join(lines) in body
        assert body.count(lines[-1]) == 1
        assert "引用" not in body and "背景です" not in body
        assert "原文・該当例・追加・除外" in body

    @pytest.mark.parametrize(
        ("material", "candidate"),
        [
            ("\n".join(f"https://example.org/{n}" for n in range(12)), "URL（1〜12行目）"),
            ("> 例えば変更前の資料\n> 変更後の資料", "貼り付け資料など（1〜2行目）"),
            ("ログ前半\nログ後半", "貼り付け資料など（1〜2行目）"),
        ],
    )
    def test_example_material(self, tmp_path: pathlib.Path, material: str, candidate: str) -> None:
        prompt = material + "\n\n例えば最近バグが多すぎない？ 形式検証は使えないの？"
        [body] = self._example_bodies(_run({"session_id": "materials", "prompt": prompt}, state_dir=tmp_path))
        assert candidate in body and material not in body
        assert "対象の候補" in body and "資料についての問いの一例" in body

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    def test_example_with_investigation_request_receives_notice(self, tmp_path: pathlib.Path, host_fields: dict) -> None:
        result = _run({"session_id": "example-notice", "prompt": self._PROMPT, **host_fields}, state_dir=tmp_path)
        bodies = self._example_bodies(result)
        assert len(bodies) == 1
        assert "`explore`へ分担する案" in bodies[0]
        assert "「原文の保持と取り込み」" in bodies[0]
        assert "調査へ着手する前" in bodies[0]

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    @pytest.mark.parametrize(
        "prompt",
        [
            pytest.param(
                ".github/workflows/ci.yaml が複雑になり過ぎでは？ "
                "例えばpytestのところはmark使うとかもっとシンプルにすることを考えるべきでしょ",
                id="observed-utterance",
            ),
            pytest.param("全体が分かりにくい。例えば表示順を簡潔にすべき", id="proposal-without-investigation"),
            pytest.param("例えば見出しを太字にして", id="example-only"),
            pytest.param("例えば`make test`を実行して", id="execution-instruction"),
            pytest.param(
                "コマンド実行機能って、ghコマンドとかglabコマンドとかazコマンドとかある？ "
                "その手の便利なコマンドある程度インストール済みの状態にしておきたい。",
                id="open-enumeration",
            ),
            pytest.param("ログとか設定とかを整理して", id="repeated-toka"),
            pytest.param("外部入力に限らず、エージェント基盤のトラブル全般が対象", id="broader-target"),
            pytest.param("フックメッセージの注意点は冗長さだけじゃないよ", id="open-review-criteria"),
        ],
    )
    def test_example_without_investigation_receives_scope_notice(
        self, tmp_path: pathlib.Path, host_fields: dict, prompt: str
    ) -> None:
        result = _run({"session_id": "example-scope", "prompt": prompt, **host_fields}, state_dir=tmp_path)
        bodies = self._example_bodies(result)
        assert len(bodies) == 1
        assert "「原文の保持と取り込み」" in bodies[0]
        assert "原文の対象と例示の関係を判断してください" in bodies[0]
        assert "依頼の理由として挙げた具体例か" in bodies[0]
        assert "範囲を仮定する前に例示以外の候補を「発話の理解」へ挙げてください" in bodies[0]
        assert "`explore`へ分担する案" not in bodies[0]
        assert "自ら調査へ着手する前に" not in bodies[0]

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    @pytest.mark.parametrize("word_form", ["洗い出して", "洗い出せるか", "洗い出そう", "探して"])
    def test_investigation_word_stems_cover_inflections(
        self, tmp_path: pathlib.Path, host_fields: dict, word_form: str
    ) -> None:
        result = _run(
            {"session_id": "example-inflections", "prompt": f"例えば通信経路を{word_form}", **host_fields},
            state_dir=tmp_path,
        )
        bodies = self._example_bodies(result)
        assert len(bodies) == 1
        assert "`explore`へ分担する案" in bodies[0]

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    @pytest.mark.parametrize(
        "prompt",
        [
            pytest.param("何か計上されないものが無いか確認して", id="investigation-only"),
            pytest.param("このエラーを確認して\n```text\n例えば次のように表示される\n```", id="fenced-code"),
            pytest.param("`例えば`という語の扱いを確認して", id="inline-code"),
            pytest.param("> 例えば旧版ではこう書いていた\n上の引用の出典を確認して", id="quote"),
            pytest.param("> ghとかglabとか\n上の引用の出典を確認して", id="quoted-enumeration"),
            pytest.param("今日とか忙しいので後で確認して", id="single-toka"),
            pytest.param("公開前ゲートの新着WI通知だけを対象にして。進捗点検は変えないで。", id="explicit-limitation"),
        ],
    )
    def test_other_prompts_do_not_receive_notice(self, tmp_path: pathlib.Path, host_fields: dict, prompt: str) -> None:
        result = _run({"session_id": "example-negative", "prompt": prompt, **host_fields}, state_dir=tmp_path)
        assert not self._example_bodies(result)

    @pytest.mark.parametrize(
        ("extra", "prompt_prefix", "env"),
        [
            pytest.param({"source": "system"}, "", {}, id="source"),
            pytest.param({}, "", {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, id="delegated"),
            pytest.param({}, "<task-notification>", {}, id="task-notification"),
            pytest.param({}, '<atk-auto source="test" kind="goal">\n', {}, id="automated-prompt"),
        ],
    )
    def test_machine_injected_turn_does_not_receive_notice(
        self, tmp_path: pathlib.Path, extra: dict, prompt_prefix: str, env: dict[str, str]
    ) -> None:
        payload = {"session_id": "example-machine", "prompt": prompt_prefix + self._PROMPT, **extra}
        result = _run_subcommand("user_prompt_submit", payload, state_dir=tmp_path, extra_env=env)
        assert not self._example_bodies(result)

    @pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
    def test_other_notices_share_one_json(self, tmp_path: pathlib.Path, host_fields: dict) -> None:
        sid = "example-combined"
        result = _run({"session_id": sid, "prompt": self._PROMPT, **host_fields}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        bodies = _notice_bodies(output["hookSpecificOutput"]["additionalContext"])
        assert len(bodies) == 2
        assert self._UTTERANCE in bodies[0]
        assert "発話の理解" in bodies[1]


@pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}])
@pytest.mark.parametrize("legacy_time", [None, 0.0, 20.0])
def test_ordinary_prompts_keep_input_observation_without_reinjecting_procedure(tmp_path, host_fields, legacy_time):
    sid = "no-timed-procedure"
    if legacy_time is not None:
        _write_state(sid, {"last_user_prompt_at": legacy_time})
    for index, prompt in enumerate(("最初の依頼", "同じ条件で続ける", "次の依頼")):
        result = _run({"session_id": sid, "prompt": prompt, **host_fields}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        context = json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "") if result.stdout else ""
        bodies = _notice_bodies(context) if context else []
        # 同じ案内の繰り返しは読まれずに見過ごされるため、最初の入力にだけ届ける。 pyfltr: allow-comment
        if index:
            assert not bodies
        else:
            assert len(bodies) == 1 and "発話の理解" in bodies[0]
        state = _read_state(tmp_path, sid)
        assert state.get("last_user_prompt_at") == legacy_time
        evidence = state["termination_evidence"]
        assert evidence["inputs"][evidence["last_input"]]["text"] == prompt


@pytest.mark.parametrize("source", ["compact", "clear", "startup"])
def test_utterance_notice_returns_after_context_loss(tmp_path, source):
    """コンテキストを失うSessionStartの後は、発話の理解の案内を再び1回届ける。 pyfltr: allow-comment"""
    sid = "utterance-after-compact"

    def utterance_count() -> int:
        result = _run({"session_id": sid, "prompt": "依頼"}, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        context = json.loads(result.stdout)["hookSpecificOutput"].get("additionalContext", "") if result.stdout else ""
        return sum("発話の理解" in body for body in (_notice_bodies(context) if context else []))

    assert utterance_count() == 1
    assert utterance_count() == 0
    started = _run_subcommand(
        "rules_context", {"hook_event_name": "SessionStart", "source": source, "session_id": sid}, state_dir=tmp_path
    )
    assert started.returncode == 0, started.stderr
    assert utterance_count() == 1
    assert utterance_count() == 0


def test_plan_state_names_session_without_procedure_injection(tmp_path):
    sid = "plan-title-no-procedure"
    home = tmp_path / "home"
    plan = home / ".claude" / "plans" / "current-plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("# 計画\n", encoding="utf-8")
    _write_state(sid, {"current_plan_file_path": str(plan)})
    result = _run({"session_id": sid, "prompt": "通常の入力"}, state_dir=tmp_path, home_dir=home)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["sessionTitle"] == "current-plan"
    bodies = _notice_bodies(output["additionalContext"])
    assert len(bodies) == 1 and "発話の理解" in bodies[0]


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize("prompt", ["通常の入力", "/agent-toolkit:atk-mode process-wi", "/atk-mode process-wi"])
def test_python_hook_names_only_claude_session(tmp_path: pathlib.Path, codex: bool, prompt: str) -> None:
    """Claude CodeはPythonのcommand hookが種別と計画名を設定し、Codexはホストの命名を保つ。"""
    sid = "python-title"
    _write_state(sid, {"current_plan_file_path": "/plans/18-1921_計画.md"})
    payload = {"session_id": sid, "prompt": prompt, **({"model": "gpt-5"} if codex else {})}
    result = _run(payload, state_dir=tmp_path)
    assert result.returncode == 0
    expected = None if codex else "計画" if prompt == "通常の入力" else "process-wi 計画"
    assert _session_title(result) == expected
    assert _read_state(tmp_path, sid).get("last_hook_session_title") == expected
    assert not (tmp_path / "claude-agent-toolkit-session-title").exists()


# test-copy-contract: 包みの有無が異なる完了通知入力を機械通知と識別し、人間発話向け案内を混入させない契約。
@pytest.mark.parametrize("prefix", ["", "[SYSTEM NOTIFICATION - NOT USER INPUT]\n"])
def test_task_completion_notice_has_japanese_automated_boundary(tmp_path: pathlib.Path, prefix: str) -> None:
    result = _run(
        {"session_id": "completion-notice", "prompt": prefix + "<task-notification>Task complete</task-notification>"},
        state_dir=tmp_path,
    )
    assert result.returncode == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "<atk-auto" in context
    assert "ユーザーの発話ではない" in context
    assert "通知が示す保存出力と終了状態を回収" in context
    assert "この発話を受けた時点で" not in context


def test_unchanged_progress_notice_reaches_posttooluse_every_cycle(monkeypatch, capsys):
    sid = "progress-posttooluse-cycles"
    opening = '<atk-auto source="progress-self-check" kind="notice">'
    started_at = 2000000.0
    contexts = []
    for minute in (0, 30, 60, 90):
        monkeypatch.setattr(progress_self_check.time, "time", lambda minute=minute: started_at + minute * 60)
        payload = {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {},
            "tool_response": {},
        }
        with io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8"))) as stdin:
            monkeypatch.setattr("sys.stdin", stdin)
            assert hook.main(["posttooluse"]) == 0
        captured = capsys.readouterr()
        output = json.loads(captured.out) if captured.out else {}
        contexts.append(output.get("hookSpecificOutput", {}).get("additionalContext", ""))
    assert opening not in contexts[0]
    assert all(opening in context for context in contexts[1:])
    assert contexts[2] == contexts[3]


@pytest.mark.parametrize("host_fields", [{}, {"model": "gpt-test", "turn_id": "turn-test"}], ids=["claude", "codex"])
def test_progress_notice_keeps_thirty_minute_cycles_during_user_prompts(monkeypatch, capsys, record_property, host_fields):

    monkeypatch.setattr(run_skill_batch_hook, "hook_request", lambda *_args, **_kwargs: None)
    sid = "progress-prompt-cycles"
    opening = '<atk-auto source="progress-self-check" kind="notice">'
    started_at = 1000000.0
    observations = []
    last_notified_minute = 0
    # 既存hook試験と同じホスト入力を使い、時計だけを制御して実時間の待機を省く。
    for minute in [*range(0, 91, 10), 26 * 60, 26 * 60 + 30]:
        current = started_at + minute * 60
        monkeypatch.setattr(progress_self_check.time, "time", lambda current=current: current)
        # 30分ごとの期日には、前回と同じ補足を省いても手順の参照を届ける。  # pyfltr: allow-comment
        expected = minute in (30, 60, 90, 26 * 60, 26 * 60 + 30)
        if expected:
            last_notified_minute = minute
        for subcommand, fields in (
            ("user_prompt_submit", {"hook_event_name": "UserPromptSubmit", "prompt": "続けて"}),
            (
                "posttooluse",
                {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {}, "tool_response": {}},
            ),
        ):
            payload = {"session_id": sid, **host_fields, **fields}
            with io.TextIOWrapper(io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))) as stdin:
                monkeypatch.setattr("sys.stdin", stdin)
                rc = hook.main([subcommand])
            captured = capsys.readouterr()
            assert rc == 0 and not captured.err, captured.err
            output = json.loads(captured.out) if captured.out else {}
            context = output.get("hookSpecificOutput", {}).get("additionalContext", "")
            assert "想定外のエラーが起きた" not in context
            notified = opening in context
            assert notified == (expected and subcommand == "user_prompt_submit"), (minute, subcommand, output)
            if notified:
                assert context.count(opening) == 1
            observations.append({"経過分": minute, "入力": payload, "出力": output, "通知": notified, "終了": rc})
        entry = session_state.read_state(sid)[progress_self_check.STATE_KEY]["main"]
        assert entry["started_at"] == started_at
        assert entry["last_notified_at"] == started_at + last_notified_minute * 60
        assert "last_checked_at" not in entry
        assert "reservation" not in entry
    record_property("hook_observations", json.dumps(observations, ensure_ascii=False))
