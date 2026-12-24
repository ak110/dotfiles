import io
import subprocess
import sys

import pytest

from agent_toolkit._common import next_action


@pytest.mark.parametrize("value", ["", "  ", "\n"])
def test_blank_next_action_is_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="次の操作"):
        next_action.next_action_line(value)
    with pytest.raises(ValueError, match="次の操作"):
        _ = next_action.ActionableError("理由", next_action=value)
    with pytest.raises(ValueError, match="次の操作"):
        next_action.report("理由", next_action=value, stream=io.StringIO())


def test_actionable_error_keeps_reason_as_str_and_formats_two_lines() -> None:
    error = next_action.ActionableError("対象が無い", next_action="`atk wi list`で名前を確かめる")

    assert str(error) == "対象が無い"
    assert isinstance(error, ValueError)
    assert error.message.splitlines() == ["対象が無い", "次の操作: `atk wi list`で名前を確かめる"]


def test_report_writes_reason_then_next_action_line() -> None:
    stream = io.StringIO()

    next_action.report("取得に失敗した", next_action="同じ引数で再実行する", stream=stream)

    assert stream.getvalue().splitlines() == ["取得に失敗した", "次の操作: 同じ引数で再実行する"]


def test_recover_from_failure_orders_recovery_before_retry_and_reporting() -> None:
    guide = next_action.recover_from_failure(
        component="試験対象",
        evidence="記録A",
        first_step="記録Aを読む",
        retry="未適用と分かる場合に限り操作Bを再試行する",
    )
    positions = [
        guide.index(step)
        for step in (
            "記録Aを読む",
            "未適用と分かる場合に限り操作Bを再試行する",
            "本題は続け",
            "「作業中の不具合の登録区分」",
        )
    ]
    assert positions == sorted(positions)


def test_action_chosen_by_the_lower_layer_is_never_replaced() -> None:
    cause = next_action.ActionableError("理由", next_action="`atk lane list`で確かめる")
    wrapped = RuntimeError("包んだ失敗")
    wrapped.__cause__ = cause
    for error in (cause, wrapped):
        assert next_action.for_error(error, known="固定の案内") == "`atk lane list`で確かめる"
        assert next_action.for_error(error, hint="手掛かり") == "`atk lane list`で確かめる"


def test_same_entry_point_gives_an_action_that_fits_each_cause(tmp_path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(OSError) as unreadable:
        missing.read_text(encoding="utf-8")
    script = "import sys; print('fatal: 参照がない', file=sys.stderr); sys.exit(3)"
    with pytest.raises(subprocess.CalledProcessError) as command:
        subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, env={"PYTHONUTF8": "1"})
    errors = {
        "argument": (ValueError("書式が違う"), "理由に示した所を直して"),
        "file": (unreadable.value, str(missing)),
        "command": (command.value, "fatal: 参照がない"),
        "timeout": (subprocess.TimeoutExpired(["git", "fetch", "origin"], 30), "`git fetch`"),
        "connection": (ConnectionRefusedError(), "接続"),
    }
    actions = {
        name: next_action.for_error(error, hint="登録は`atk lane list`で確かめる") for name, (error, _) in errors.items()
    }
    for name, (_, expected) in errors.items():
        assert expected in actions[name]
        assert actions[name].endswith("登録は`atk lane list`で確かめる")
    assert len(set(actions.values())) == len(errors)
