from __future__ import annotations

import datetime
import json
import pathlib
import sys

import pytest
import weekly_metrics as metrics
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._common import host_homes, private_notes

_PREVIOUS = "2026-01-01T00:00:00Z"
_START = "2026-01-08T00:00:00Z"
_END = "2026-01-15T00:00:00Z"


@pytest.mark.parametrize("product", ["claude", "codex"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/clear", False),
        ("<command-name>/test</command-name><command-args> </command-args>", False),
        ("<command-name>/test</command-name><command-args>依頼</command-args>", True),
        ("This session is being continued from a previous conversation", False),
        ("動作確認です。返答不要", False),
        ("<atk-auto>起動</atk-auto>", False),
        ("確認してください", True),
    ],
)
def test_human_input(product: str, text: str, expected: bool) -> None:
    message = {"role": "user", "content": [{"type": "text", "text": text}]}
    row = {"type": "user", "message": message} if product == "claude" else {"type": "response_item", "payload": message}
    assert metrics.human_input(row, product) is expected


def test_weekly_metrics(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["weekly-metrics", "--previous", _PREVIOUS, "--start", _START, "--end", _END, "--host", "local"]
    claude = host_homes.claude_config_dir() / "projects" / "example" / "session.jsonl"
    codex = host_homes.codex_home() / "sessions" / "2026/01/08/rollout-example.jsonl"
    claude.parent.mkdir(parents=True, exist_ok=True)
    codex.parent.mkdir(parents=True, exist_ok=True)
    claude.write_text(
        "".join(
            json.dumps({"timestamp": _PREVIOUS, "type": "user", "message": {"content": "依頼"}, **identity}) + "\n"
            for identity in ({"uuid": "original"}, {"uuid": "copy", "copyOf": "original"})
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", [*args, "--sessions-only"])
    metrics.main()
    assert "対象週" in json.loads(capsys.readouterr().out)["error"]
    payload = {"role": "user", "content": [{"type": "input_text", "text": "追加"}]}
    codex.write_text(
        "".join(
            json.dumps({"timestamp": stamp, "type": "response_item", "payload": payload}) + "\n"
            for stamp in (_START, _START, _END)
        ),
        encoding="utf-8",
    )
    metrics.main()
    remote = json.loads(capsys.readouterr().out)
    assert remote["counts"] == [{"claude": 1, "codex": 0}, {"claude": 0, "codex": 1}]
    remote["host"] = "peer"
    root = private_notes.default_private_notes() / "2026" / "01"
    root.mkdir(parents=True, exist_ok=True)
    start = datetime.datetime.fromisoformat(_START)
    created = start.astimezone().strftime("%Y%m%d-%H%M%S")
    thread = uwi_thread.Thread(
        "報告",
        (
            uwi_thread.Post("a", "agent", "report", _PREVIOUS, "報告"),
            uwi_thread.user_post("回答", now=start),
            uwi_thread.user_post("次週", now=datetime.datetime.fromisoformat(_END)),
        ),
    )
    (root / f"{created}-001.md").write_text("---\ntype: uwi\nstate: rejected\n---\n" + thread.render(), encoding="utf-8")
    for number, source in enumerate(
        ("", "source: implement\nmerge_branch: solo\n", f"source: session-review\ndepends_on: [{created}-005.md]\n"), 2
    ):
        at = (start + datetime.timedelta(hours=number)).isoformat()
        result = f"## 処理結果\n\n- 採否: adopted\n- 処理日時: {at}\n"
        stamp = "" if number == 2 else f"adopted_at: '{at}'\n"
        (root / f"{created}-{number:03d}.md").write_text(
            f"---\ntype: awi\nstate: adopted\n{source}{stamp}---\n# 依頼\n\n{result}", encoding="utf-8"
        )
    at = (start + datetime.timedelta(hours=9)).isoformat()
    (root / f"{created}-005.md").write_text(
        f"---\ntype: awi\nstate: adopted\nsource: implement\nmerge_branch: work\nadopted_at: '{at}'\n---\n# 束ねた代表\n",
        encoding="utf-8",
    )
    (root / f"{created}-006.md").write_text(
        f"---\ntype: awi\nstate: adopted\nobserves: 20261201-000000-001.md\nadopted_at: '{at}'\n---\n# 公開後の確認\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", [*args, "--remote", json.dumps(remote), "--exclude", "offline", "接続不可"])
    metrics.main()
    report = json.loads(capsys.readouterr().out)
    assert report["除外"] == {"offline": "接続不可"}
    assert report["前週"]["採用1件あたりの発話数"] == "該当なし"
    assert report["対象週"]["採用1件あたりの発話数"] == 1
    assert report["対象週"]["採用AWI"] == 3
    assert report["対象週"]["ユーザー起点"] == 2
    assert report["対象週"]["採用までの中央値（時間）"] == 2.5
    assert report["対象週"]["UWIユーザー投稿"] == 1
    metrics.main()
    assert json.loads(capsys.readouterr().out) == report


def test_missing_wi(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="保存先"):
        metrics.work_items(
            tmp_path,
            (
                datetime.datetime.fromisoformat(_PREVIOUS),
                datetime.datetime.fromisoformat(_START),
                datetime.datetime.fromisoformat(_END),
            ),
        )
