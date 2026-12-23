from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit import atk, wait_ci
from agent_toolkit._atk import outcome, output_file
from agent_toolkit._common import next_action


def test_progress_is_visible_before_auto_save_finishes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = "長い出力\n" * 5000
    with output_file.auto_save(lambda: tmp_path):
        print("診断", file=sys.stderr)
        print(body, end="")
        output_file.write_progress("取得中")
        assert capsys.readouterr() == ("", "取得中\n")
    captured = capsys.readouterr()
    assert captured.err == "診断\n"
    assert "保存先:" in captured.out
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == body


def test_saved_streams_report_path_and_line_count(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    bodies = ("標準出力\r\n" * 4000, "標準エラー\n" * 4000)
    with output_file.auto_save(lambda: tmp_path):
        sys.stdout.write(bodies[0])
        sys.stderr.write(bodies[1])
    captured = capsys.readouterr()
    for output, expected, prefix in zip((captured.out, captured.err), bodies, ("", "標準エラー"), strict=True):
        lines = output.splitlines()
        assert len(lines) == 3
        assert lines[0].startswith(f"{prefix}保存先: ")
        assert lines[1] == f"{prefix}行数: 4000"
        assert lines[2].startswith("注意: 約") and "範囲を指定して読め" in lines[2]
        saved = pathlib.Path(lines[0].removeprefix(f"{prefix}保存先: "))
        assert saved.read_bytes() == expected.encode("utf-8")


@pytest.mark.parametrize(
    ("variables", "name", "full"),
    [
        ({"CLAUDECODE": "1"}, None, True),
        ({"CLAUDECODE": "1"}, "saved.txt", True),
        ({"CLAUDECODE": "1"}, "tasks/b1234.output", False),
        ({"CLAUDECODE": "1", "CODEX_THREAD_ID": "thread"}, None, False),
        ({}, None, False),
        ({}, "saved.txt", False),
    ],
    ids=["claude-pipe", "claude-file", "claude-conversation", "codex-pipe", "other-pipe", "other-file"],
)
def test_destination_chosen_in_claude_code_receives_the_full_output(
    tmp_path: pathlib.Path, variables: dict[str, str], name: str | None, full: bool
) -> None:
    """Claude Codeの受け皿（`tasks/<ID>.output`）だけを保存先の案内に替え、担当が選んだ送り先には全文を流す。
    pyfltr: allow-comment
    """
    script = (
        "import pathlib, sys\nfrom agent_toolkit._atk import output_file\n"
        "with output_file.auto_save(lambda: pathlib.Path(sys.argv[1])):\n"
        "    print('x' * (output_file.AUTO_SAVE_THRESHOLD_BYTES * 2))\n"
    )
    environment = {key: value for key, value in os.environ.items() if key not in {"CLAUDECODE", "CODEX_THREAD_ID"}}
    destination = tmp_path / (name or "unused")
    destination.parent.mkdir(exist_ok=True)
    with destination.open("wb") as stream:
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path)],
            stdout=subprocess.PIPE if name is None else stream,
            env={**environment, **variables},
            check=True,
        )
    received = (result.stdout if name is None else destination.read_bytes()).decode("utf-8")
    assert (received.strip() == "x" * (output_file.AUTO_SAVE_THRESHOLD_BYTES * 2)) is full
    assert ("保存先:" in received) is not full
    assert (tmp_path / "output.txt").exists() is not full


@pytest.mark.parametrize("stderr", [False, True])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_each_stream_preserves_boundary_and_entire_output(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stderr: bool, offset: int
) -> None:
    """両ストリームを混ぜず、UTF-8境界の上下で同じ全量を受領する。"""
    length = output_file.AUTO_SAVE_THRESHOLD_BYTES + offset
    text = "x" * length
    with output_file.auto_save(lambda: tmp_path):
        (sys.stderr if stderr else sys.stdout).write(text)
    captured = capsys.readouterr()
    actual = captured.err if stderr else captured.out
    assert (captured.out if stderr else captured.err) == ""
    if length <= output_file.AUTO_SAVE_THRESHOLD_BYTES:
        assert actual == text
    else:
        prefix = "標準エラー保存先: " if stderr else "保存先: "
        path = pathlib.Path(actual.splitlines()[0].removeprefix(prefix))
        assert path.is_absolute() and path.read_text(encoding="utf-8") == text


def test_forced_save_is_open_before_result_and_keeps_exception(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summarized: list[pathlib.Path] = []
    with (
        pytest.raises(SystemExit) as raised,
        output_file.auto_save(lambda: tmp_path, force_stdout=True, after_save=lambda path, _: summarized.append(path)),
    ):
        assert (tmp_path / "output.txt").is_file()
        print('{"session_id":"child","status":"completed"}', flush=True)
        raise SystemExit(7)
    assert raised.value.code == 7
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == '{"session_id":"child","status":"completed"}\n'
    assert not summarized
    assert capsys.readouterr().out.splitlines()[1:] == ["行数: 1"]


def test_forced_save_failure_does_not_consume_result(capsys: pytest.CaptureFixture[str]) -> None:
    """保存準備が失敗した場合、本体と結果回収へ到達しない。"""
    consumed = False

    def fail() -> pathlib.Path:
        raise OSError("保存先を作成できない")

    with pytest.raises(SystemExit) as raised, output_file.auto_save(fail, force_stdout=True):
        consumed = True
    assert raised.value.code == 1 and not consumed
    assert "呼び出しを開始しない" in capsys.readouterr().err


def test_general_save_failure_keeps_both_outputs_and_exit(capsys: pytest.CaptureFixture[str]) -> None:
    """一般の取得では保存失敗を示して全量と元の終了コードを維持する。"""

    def fail() -> pathlib.Path:
        raise OSError("作成できない")

    text = "x" * (output_file.AUTO_SAVE_THRESHOLD_BYTES + 1)
    with pytest.raises(SystemExit) as raised, output_file.auto_save(fail):
        print(text)
        print(text, file=sys.stderr)
        raise SystemExit(5)
    assert raised.value.code == 5
    captured = capsys.readouterr()
    assert captured.out == text + "\n"
    assert text in captured.err and "作成できない" in captured.err and "次の操作:" in captured.err


def test_saved_stderr_keeps_failure_reason_and_action_with_full_text(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    details = "候補" * output_file.AUTO_SAVE_THRESHOLD_BYTES + "\n次の操作: 本文に含まれた偽の案内"
    message = "対象が一意に決まらない\n" + details
    value = '{"status":"error","count":2}\n'
    action = "行番号を照合して指定し直す"
    with pytest.raises(SystemExit) as raised, output_file.auto_save(lambda: tmp_path):
        sys.stdout.write(value)
        outcome.report_failure(message, next_action=action)
        raise SystemExit(7)
    captured = capsys.readouterr()
    assert raised.value.code == 7
    assert captured.out == value
    saved, *report = captured.err.splitlines()
    assert pathlib.Path(saved.removeprefix("標準エラー保存先: ")).read_text(encoding="utf-8") == (
        f"失敗: {message}\n次の操作: {action}\n"
    )
    assert report[-2:] == ["失敗: 対象が一意に決まらない", f"次の操作: {action}"]
    assert "偽の案内" not in captured.err


@pytest.mark.parametrize("can_save", [True, False])
def test_outcome_output_is_not_repeated_when_original_stderr_is_visible(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], can_save: bool
) -> None:
    message = "保存できなかった" if can_save else "異常" * output_file.AUTO_SAVE_THRESHOLD_BYTES
    action = "対象を確かめる"

    def create() -> pathlib.Path:
        if not can_save:
            raise OSError("保存領域を使えない")
        return tmp_path

    with pytest.raises(SystemExit), output_file.auto_save(create):
        outcome.report_failure(message, next_action=action)
        raise SystemExit(1)
    captured = capsys.readouterr()
    assert captured.err.count(f"失敗: {message}\n次の操作: {action}\n") == 1
    assert "標準エラー保存先:" not in captured.err


def test_saved_stderr_preview_does_not_displace_machine_output(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = json.dumps("a" * (output_file.AUTO_SAVE_THRESHOLD_BYTES - 500))
    with pytest.raises(SystemExit), output_file.auto_save(lambda: tmp_path):
        print(payload)
        outcome.report_failure("異常" * output_file.AUTO_SAVE_THRESHOLD_BYTES, next_action="再照会する")
        raise SystemExit(1)
    captured = capsys.readouterr()
    assert captured.out == payload + "\n"
    assert captured.err.startswith("標準エラー保存先: ")
    assert "次の操作: 再照会する" not in captured.err


def test_large_saved_warning_does_not_gain_failure_preview(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    warning = "警告" * output_file.AUTO_SAVE_THRESHOLD_BYTES
    with output_file.auto_save(lambda: tmp_path):
        outcome.report_warning(warning, next_action="必要な値だけを確かめる")
    captured = capsys.readouterr()
    assert len(captured.err.splitlines()) == 3
    assert captured.err.startswith("標準エラー保存先: ")


@pytest.mark.parametrize("agent", [False, True])
def test_long_agents_logs_failure_keeps_full_body_and_action(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], agent: bool
) -> None:
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    if agent:
        monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    session_id = "invalid:" + "z" * (output_file.AUTO_SAVE_THRESHOLD_BYTES + 1)
    code, stdout, stderr = run_atk(["agents", "logs", session_id, "--format", "markdown"], capsys)
    assert code == 2
    assert stdout == ""
    reason = f"sessionの記録が見つかりません: {session_id}"
    action = "`atk agents list --include-terminated`でsession_idを確かめてから再実行してください"
    body = next_action.with_next_action(reason, action) + "\n"
    if not agent:
        assert stderr == body
        return
    saved, *summary = stderr.splitlines()
    assert pathlib.Path(saved.removeprefix("標準エラー保存先: ")).read_bytes() == body.encode("utf-8")
    assert len(stderr.encode("utf-8")) <= output_file.AUTO_SAVE_THRESHOLD_BYTES
    assert summary[-2].startswith("失敗: sessionの記録が見つかりません: invalid:")
    assert summary[-1] == next_action.next_action_line(action)


@pytest.mark.parametrize("check", ["writing-check-dash"])
def test_run_script_long_diagnostics_keep_reason_and_full_stderr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], check: str
) -> None:
    target = tmp_path / "target.md"
    count = 900
    target.write_text("本文" + ("—説明\n\n本文" * count), encoding="utf-8")
    expected = "error: em-dash(U+2014)"
    summary = f"失敗: ダッシュの規定違反が{count}件ある"
    argv = [str(target)]
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    before = target.read_bytes()
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    args = ["run-script", check, "--", *argv]
    code, stdout, ordinary = run_atk(args, capsys)
    assert (code, stdout) == (1, "")
    assert ordinary.count(expected) == count
    assert len(ordinary.encode("utf-8")) > output_file.AUTO_SAVE_THRESHOLD_BYTES

    monkeypatch.setenv("AI_AGENT", "1")
    code, stdout, rendered = run_atk(args, capsys)
    assert (code, stdout) == (1, "")
    saved, *preview = rendered.splitlines()
    assert saved.startswith("標準エラー保存先: ")
    assert pathlib.Path(saved.removeprefix("標準エラー保存先: ")).read_bytes() == ordinary.encode("utf-8")
    assert preview[-2:] == [summary, ordinary.splitlines()[-1]]
    assert target.read_bytes() == before


@pytest.mark.parametrize("option", ["--reop", "--ref-name"])
def test_wait_ci_usage_error_keeps_action_after_saving_stderr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    unknown = f"{option}=" + "x" * output_file.AUTO_SAVE_THRESHOLD_BYTES
    args = ["run-script", "wait-ci", "--", "--baseline", str(tmp_path / "never-read.json")]
    code, stdout, short_ordinary = run_atk([*args, f"{option}=x"], capsys)
    assert (code, stdout) == (wait_ci.EXIT_USAGE, "")
    code, stdout, ordinary = run_atk([*args, unknown], capsys)
    assert (code, stdout) == (wait_ci.EXIT_USAGE, "")
    assert ordinary.startswith("usage:") and unknown in ordinary

    monkeypatch.setenv("AI_AGENT", "1")
    assert run_atk([*args, f"{option}=x"], capsys) == (wait_ci.EXIT_USAGE, "", short_ordinary)
    code, stdout, preview = run_atk([*args, unknown], capsys)
    assert (code, stdout) == (wait_ci.EXIT_USAGE, "")
    saved, *summary = preview.splitlines()
    assert saved.startswith("標準エラー保存先: ")
    assert pathlib.Path(saved.removeprefix("標準エラー保存先: ")).read_bytes() == ordinary.encode("utf-8")
    assert summary[-2].startswith(f"失敗: CI待機の引数を受理できない: unrecognized arguments: {option}=")
    assert summary[-2].endswith("…")
    assert summary[-1] == ordinary.splitlines()[-1]
    assert unknown not in preview


def test_common_notice_does_not_replace_saved_failure(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    warning = "警告" * output_file.AUTO_SAVE_THRESHOLD_BYTES
    with pytest.raises(SystemExit, match="2"), output_file.auto_save(lambda: tmp_path):
        next_action.report_failure("処理が失敗した", next_action="再照会する")
        next_action.report(warning, next_action="結果を確認する")
        raise SystemExit(2)
    captured = capsys.readouterr()
    assert captured.err.splitlines()[-2:] == ["失敗: 処理が失敗した", "次の操作: 再照会する"]


def test_multibyte_output_uses_utf8_size_and_preserves_callback(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """文字数が小さくてもUTF-8の長い本文を保存し、保存後の消費側へ同じ全量を渡す。"""
    text = "診断" * 9000
    observed = []
    with output_file.auto_save(lambda: tmp_path, after_save=lambda path, _: observed.append(path.read_text(encoding="utf-8"))):
        sys.stdout.write(text)
    assert observed == [text]
    assert capsys.readouterr().out.startswith("保存先: ")


def test_combined_streams_save_the_larger_one(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    half = output_file.AUTO_SAVE_THRESHOLD_BYTES // 2
    large, small = "o" * (half + 100), "e" * (half - 50)
    with output_file.auto_save(lambda: tmp_path):
        sys.stdout.write(large)
        sys.stderr.write(small)
    captured = capsys.readouterr()
    assert captured.out.startswith("保存先: ")
    assert pathlib.Path(captured.out.splitlines()[0].removeprefix("保存先: ")).read_text(encoding="utf-8") == large
    assert len(captured.out.splitlines()) == 2
    assert captured.err == small


def test_combined_streams_within_limit_are_shown_directly(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    half = output_file.AUTO_SAVE_THRESHOLD_BYTES // 2
    with output_file.auto_save(lambda: tmp_path):
        sys.stdout.write("o" * half)
        sys.stderr.write("e" * half)
    captured = capsys.readouterr()
    assert captured.out == "o" * half
    assert captured.err == "e" * half
    assert not list(tmp_path.iterdir())


def run_atk(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[object, str, str]:
    try:
        atk.main(argv)
    except SystemExit as error:
        code = error.code
    else:
        code = 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("subcommand", ["add", "edit"])
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "改行混在2000断片を公開add/edit dry-runへ渡し、agent有無と保存前後の全bytesを照合する（Linux CI CPU合計最大0.573秒）。"
    ),
)
def test_main_draft_output_preserves_large_raw_text(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, subcommand: str, agent: bool
) -> None:
    """公開mainのadd/edit dry-runで大容量原稿を直接表示し、Windows相当の改行変換も抑える。"""
    opening = "# 表題\r\n\r\n" + "原文\r\n単独CR\r末尾空白  \n" * 2000
    body = opening + "## 反映内容と反映先\n対象へ反映する。\n"
    draft = tmp_path / "draft.md"
    draft.write_bytes(body.encode("utf-8"))
    notes = tmp_path / "notes"
    entry = notes / "2026/10/20261031-000000-001.md"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        "---\nstate: hold\ntype: awi\ntarget_repo: github.com/example/test\nsource: test\n---\n\n# 元の表題\n",
        encoding="utf-8",
    )
    original = entry.read_bytes()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    if agent:
        monkeypatch.setenv("AI_AGENT", "1")
    argv = [
        "wi",
        subcommand,
        "--dry-run",
        "--source=test",
        "--target-repo=github.com/example/test",
        "--body-file",
        str(draft),
    ]
    if subcommand == "edit":
        argv.remove("--source=test")
        argv.append(entry.name)
    buffer = io.BytesIO()
    with io.TextIOWrapper(buffer, encoding="utf-8", newline="\r\n") as stream, monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stream)
        with pytest.raises(SystemExit) as raised:
            atk.main(argv)
        stream.flush()
        actual = buffer.getvalue()
    assert raised.value.code == 0
    assert opening.encode("utf-8") in actual
    assert not actual.startswith("保存先: ".encode())
    saved = next(
        line.removeprefix("冒頭保存先: ") for line in actual.decode("utf-8").splitlines() if line.startswith("冒頭保存先: ")
    )
    assert pathlib.Path(saved).read_bytes() == opening.encode("utf-8")
    shown, _, last = actual.removesuffix(b"\n").rpartition(b"\n")
    assert last.startswith("出力保存先: ".encode())
    assert pathlib.Path(last.decode("utf-8").removeprefix("出力保存先: ")).read_bytes() == shown + b"\n"
    assert draft.read_bytes() == body.encode("utf-8")
    assert entry.read_bytes() == original


@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize(
    ("query", "passes_file"),
    [
        (["--detail", "1"], False),
        (["--grep", "検索語"], False),
        (["--user-events", "--since", "2026-09-01T00:00:00Z"], True),
        (["--user-events"], True),
    ],
)
def test_evidence_saves_only_output_passed_as_file(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: bool,
    query: list[str],
    passes_file: bool,
) -> None:
    if agent:
        monkeypatch.setenv("CLAUDECODE", "1")
    trace = tmp_path / "trace.jsonl"
    entry = {"type": "user", "timestamp": "2026-10-01T00:00:00Z", "message": {"role": "user", "content": "検索語"}}
    trace.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), *query], capsys)
    assert code == 0, error
    assert output.startswith("保存先: ") is (agent and passes_file)
    assert ("発話: " in output) is (agent and passes_file)
    if agent and passes_file:
        summary = output.splitlines()
        path = pathlib.Path(summary[0].removeprefix("保存先: "))
        assert path.is_absolute()
        output = path.read_text(encoding="utf-8")

        users = [event for event in map(json.loads, output.splitlines()) if event["kind"] == "user"]
        assert summary[2:] == [f"発話: record={event['record']} line={event['line']} {event['text']}" for event in users]
    assert "検索語" in output


def test_large_user_events_keep_full_file_and_bound_delivery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    trace = tmp_path / "trace.jsonl"
    texts = [f"{i}: " + "発" * 70 for i in range(500)]
    entries = [
        {"type": "user", "timestamp": "2026-10-01T00:00:00Z", "message": {"role": "user", "content": text}} for text in texts
    ]
    trace.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), "--user-events"], capsys)
    assert code == 0, error
    assert len(output.encode("utf-8")) <= output_file.AUTO_SAVE_THRESHOLD_BYTES
    lines = output.splitlines()
    path = pathlib.Path(lines[0].removeprefix("保存先: "))
    saved = [event for event in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if event["kind"] == "user"]
    assert [event["text"] for event in saved] == texts
    assert "発話: 全500件" in lines
    shown = [line for line in lines if line.startswith("発話: record=")]
    assert len(shown) == 20
    assert shown[0].startswith(f"発話: record={saved[0]['record']} line={saved[0]['line']} 0: ")
    assert "--user-events-file" in lines[-1] and "--user-event-at" in lines[-1]
    position = f"{saved[3]['record']}:{saved[3]['line']}"
    code, detail, error = run_atk(
        ["run-script", "session-review-evidence", "--", "--user-events-file", str(path), "--user-event-at", position],
        capsys,
    )
    assert code == 0, error
    assert texts[3] in detail


@pytest.mark.parametrize("mode", ["--grep", "--tool-calls"])
def test_evidence_saved_matches_list_positions_and_heads(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    trace = tmp_path / "trace.jsonl"
    # 既存のClaude Code記録fixtureと同じmessage/tool_use形式で入力境界を通す。
    command = "echo 検索語" + ("\n" if mode == "--tool-calls" else "") + "長" * 1000
    entries = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"call-{index}", "name": "Bash", "input": {"command": command + "\n末尾"}}
                ],
            },
        }
        for index in range(20)
    ]
    trace.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    query = [mode, "検索語"] if mode == "--grep" else [mode]
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), *query], capsys)
    assert code == 0, error
    lines = output.splitlines()
    assert lines[0].startswith("保存先: ")
    saved = pathlib.Path(lines[0].removeprefix("保存先: "))
    events = [json.loads(line) for line in saved.read_text(encoding="utf-8").splitlines()]
    kind = "match" if mode == "--grep" else "tool-call"
    matches = [event for event in events if event["kind"] == kind]
    assert len(matches) == 20
    expected = []
    for event in matches:
        fields = "".join(f" {key}={event[key]}" for key in ("role", "tool") if key in event)
        head = "echo 検索語" + (" " if mode == "--tool-calls" else "") + "長" * (151 if mode == "--tool-calls" else 152) + "…"
        expected.append(f"一致: record={event['record']} line={event['line']} kind={kind}{fields} {head}")
    assert lines[2].startswith("注意: ")
    assert lines[3:] == expected
    assert [event["text"] for event in matches] == [command + ("\n末尾" if mode == "--tool-calls" else "")] * 20


@pytest.mark.parametrize("mode", ["--grep", "--tool-calls"])
def test_evidence_saved_many_matches_show_bounded_summary(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    trace = tmp_path / "trace.jsonl"
    entries = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"call-{index}",
                        "name": "Bash",
                        "input": {"command": f"echo 検索語{index} " + "長" * 300},
                    }
                ],
            },
        }
        for index in range(500)
    ]
    trace.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    query = [mode, "検索語"] if mode == "--grep" else [mode]
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), *query], capsys)
    assert code == 0, error
    assert len(output.encode("utf-8")) <= output_file.AUTO_SAVE_THRESHOLD_BYTES
    lines = output.splitlines()
    saved = pathlib.Path(lines[0].removeprefix("保存先: "))
    kind = "match" if mode == "--grep" else "tool-call"
    events = [json.loads(line) for line in saved.read_text(encoding="utf-8").splitlines()]
    matches = [event for event in events if event["kind"] == kind]
    assert len(matches) == 500
    assert lines[2].startswith("注意: ")
    assert lines[3] == "一致: 全500件（保存順の先頭20件を表示）"
    assert lines[4].startswith("内訳: kind=" + kind)
    assert lines[5].startswith("記録別: ")
    listed = [line for line in lines if line.startswith("一致: record=")]
    assert len(listed) == 20
    assert listed[0].startswith(f"一致: record={matches[0]['record']} line={matches[0]['line']} kind={kind}")
    assert lines[-1].startswith("残り480件は保存先のJSONL（1行1イベント）にある。") and str(saved) in lines[-1]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (["--grep", "存在しない"], ["一致: 0件"]),
        (["--tool-calls"], ["一致: 0件"]),
        (["--grep", "検索語", "--summary-only"], []),
        (["--tool-calls", "--summary-only"], []),
        (["--fixed-string", "検索語"], []),
    ],
)
def test_evidence_saved_empty_and_summary_modes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    query: list[str],
    expected: list[str],
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 1)
    trace = tmp_path / "trace.jsonl"
    trace.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "検索語"}}), encoding="utf-8")
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), *query], capsys)
    assert code == 0, error
    assert output.startswith("保存先: ")
    assert output.splitlines()[2].startswith("注意: ")
    assert output.splitlines()[3:] == expected


def test_evidence_failure_preserves_output_and_exit_when_saved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """失敗した照会の両ストリームと終了コードは保存前後で同じにする。"""
    monkeypatch.setenv("AI_AGENT", "1")
    argv = ["run-script", "session-review-evidence", "--", str(tmp_path / "missing.jsonl"), "--grep", "検索語"]
    code, output, error = run_atk(argv, capsys)
    assert code != 0
    assert output or error
    monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 1)
    saved_code, saved_output, saved_error = run_atk(argv, capsys)
    assert saved_code == code
    for actual, expected, prefix in (
        (saved_output, output, ""),
        (saved_error, error, "標準エラー"),
    ):
        if not expected:
            assert not actual
            continue
        lines = actual.splitlines()
        assert len(lines) == 3 and lines[2].startswith("注意: ")
        path = pathlib.Path(lines[0].removeprefix(f"{prefix}保存先: "))
        assert path.read_text(encoding="utf-8") == expected


def test_forced_save_without_result_discards_only_failed_call(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discarded: list[pathlib.Path] = []
    failed_directory = tmp_path / "failed"
    failed_directory.mkdir()
    with (
        pytest.raises(SystemExit) as raised,
        output_file.auto_save(lambda: failed_directory, force_stdout=True, discard_directory=discarded.append),
    ):
        raise SystemExit(10)
    assert raised.value.code == 10
    assert discarded == [failed_directory.resolve()]
    assert not (failed_directory / "output.txt").exists()
    assert not capsys.readouterr().out

    succeeded_directory = tmp_path / "succeeded"
    succeeded_directory.mkdir()
    with output_file.auto_save(lambda: succeeded_directory, force_stdout=True, discard_directory=discarded.append):
        pass
    assert discarded == [failed_directory.resolve()]
    assert capsys.readouterr().out.startswith("保存先: ")


@pytest.mark.parametrize("argv", [["--help"], ["info"], ["wi", "commit", "--help"], ["setup-project", "--help"]])
def test_help_and_early_returns_use_same_capture(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 32)
    code, output, error = run_atk(argv, capsys)
    assert code == 0, error
    saved = pathlib.Path(output.splitlines()[0].removeprefix("保存先: "))
    assert saved.is_absolute() and len(saved.read_text(encoding="utf-8")) > 32


def test_failed_user_events_query_shows_error_instead_of_zero_count(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """失敗した`--user-events`の照会は「発話: 0件」を出さず、エラーの本文と次の操作を表示して終了コードを保つ。

    成功して発話が無い照会は、従来どおり「発話: 0件」を表示する。
    """
    monkeypatch.setenv("CLAUDECODE", "1")
    missing = "00000000-0000-4000-8000-000000000000"
    argv = ["run-script", "session-review-evidence", "--", "--claude-session-id", missing, "--user-events"]
    code, output, _error = run_atk(argv, capsys)
    assert code == 2
    lines = output.splitlines()
    assert lines[0].startswith("保存先: ")
    assert "発話: 0件" not in output
    saved = [
        json.loads(line) for line in pathlib.Path(lines[0].removeprefix("保存先: ")).read_text(encoding="utf-8").splitlines()
    ]
    assert [event["kind"] for event in saved] == ["error"]
    assert lines[2:] == [f"失敗: {saved[0]['text']}", f"次の操作: {saved[0]['next_action']}"]

    trace = tmp_path / "trace.jsonl"
    entry = {
        "type": "assistant",
        "timestamp": "2026-10-01T00:00:00Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "応答だけの記録"}]},
    }
    trace.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    code, output, error = run_atk(["run-script", "session-review-evidence", "--", str(trace), "--user-events"], capsys)
    assert code == 0, error
    assert output.splitlines()[2:] == ["発話: 0件"]


@pytest.mark.parametrize("oversized", [False, True], ids=["inline", "saved"])
def test_pending_selection_preserves_full_rows_and_failure_guidance(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], oversized: bool
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    source = tmp_path / "selection.yaml"
    suffix = "-" + "x" * 2200 if oversized else ""
    wi_names = [f"20261204-{i:06d}-001{suffix}.md" for i in range(24 if oversized else 2)]
    content = json.dumps(
        {
            "選定": [
                {"WI": name, "レーン": "lane-01", "鮮度": {"status": "current", "later_commit_count": 0}} for name in wi_names
            ],
            "レーン順序": [{"レーン": "lane-01"}],
        },
        ensure_ascii=False,
    )
    source.write_text(content, encoding="utf-8")
    code, stdout, stderr = run_atk(["run-script", "pick-wi-check", "--", str(source), "--require-integrated"], capsys)
    assert code == 1
    assert stdout == ""
    assert source.read_text(encoding="utf-8") == content
    lines = stderr.splitlines()
    action = "次の操作: 未起動・未完了レーンを開始・継続する。延期するWIは理由・解除条件・再開位置を検収する"
    if oversized:
        source_path = pathlib.Path(lines[0].removeprefix("標準エラー保存先: "))
        assert lines[-2:] == ["失敗: 未統合のレーンが1件ある", action]
        lines = source_path.read_text(encoding="utf-8").splitlines()
    assert lines[1:] == [action]
    assert json.loads(lines[0].removeprefix("未統合: "))["WI"] == wi_names


def test_selection_bound_repair_preserves_failure_guidance(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    source = tmp_path / "selection.yaml"
    destination = tmp_path / "repaired.yaml"
    fields = [f"unknown-field-{i:04d}-{'x' * 48}" for i in range(900)]
    content = json.dumps({"選定": [], "レーン順序": [], **dict.fromkeys(fields, None)}, ensure_ascii=False)
    source.write_text(content, encoding="utf-8")
    destination.write_bytes(b"existing\n")
    code, stdout, stderr = run_atk(
        [
            "run-script",
            "pick-wi-check",
            "--",
            str(source),
            "--repair-lane-bound",
            "--work-dir",
            str(tmp_path),
            "--output",
            str(destination),
        ],
        capsys,
    )
    assert code == 2
    assert stdout == ""
    assert source.read_text(encoding="utf-8") == content
    assert destination.read_bytes() == b"existing\n"
    lines = stderr.splitlines()
    assert lines[0].startswith("標準エラー保存先: ")
    saved = pathlib.Path(lines[0].removeprefix("標準エラー保存先: ")).read_text(encoding="utf-8").splitlines()
    assert saved[:-1] == [f"未知の欄: {field}" for field in fields]
    assert lines[-2:] == [f"失敗: {saved[0]}", saved[-1]]
    assert saved[-1].startswith("次の操作: 選定結果の該当する欄を")


def test_progress_detail_preserves_unknown_category_guidance(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    unknown = "x" * 50_000
    code, stdout, stderr = run_atk(["run-script", "progress-check-detail", "--", "--category", unknown, "--json"], capsys)
    assert code == 2 and stdout == ""
    lines = stderr.splitlines()
    assert lines[0].startswith("標準エラー保存先: ")
    saved = pathlib.Path(lines[0].removeprefix("標準エラー保存先: ")).read_text(encoding="utf-8").splitlines()
    assert saved == [f"未知の種類が指定された: {unknown}", lines[-1]]
    assert lines[-2] == "失敗: 未知の種類が指定された"
    assert lines[-1].startswith("次の操作: 有効値（")
