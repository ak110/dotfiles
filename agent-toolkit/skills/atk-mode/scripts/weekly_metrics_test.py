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
    assert report["対象週"][metrics._MEAN] == 2.5
    assert report["対象週"][metrics._LONG] == []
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


_BOUNDS = (
    datetime.datetime.fromisoformat(_PREVIOUS),
    datetime.datetime.fromisoformat(_START),
    datetime.datetime.fromisoformat(_END),
)


def _wi(root: pathlib.Path, created: datetime.datetime, number: int, header: str, body: str = "# 依頼\n") -> str:
    directory = root / "2026" / "01"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{created.astimezone().strftime('%Y%m%d-%H%M%S')}-{number:03d}.md"
    (directory / name).write_text(f"---\n{header}---\n{body}", encoding="utf-8")
    return name


def _question(asked: datetime.datetime, answered: datetime.datetime | None) -> str:
    posts = [
        uwi_thread.Post(
            "q",
            "agent",
            uwi_thread.KIND_QUESTION,
            asked.isoformat(),
            "",
            question="どちらにするか",
            choices=(uwi_thread.Choice("前者"),),
        )
    ]
    if answered is not None:
        posts.append(uwi_thread.user_post("前者", now=answered))
    return uwi_thread.Thread("質問", tuple(posts)).render()


def test_elapsed_time_shows_every_long_request_without_waits_for_the_user(tmp_path: pathlib.Path) -> None:
    start, end = _BOUNDS[1], _BOUNDS[2]
    hour = datetime.timedelta(hours=1)

    def adopted(at: datetime.datetime) -> str:
        return f"type: awi\nstate: adopted\nadopted_at: '{at.isoformat()}'\n"

    _wi(tmp_path, start, 1, adopted(start + 2 * hour))
    slow = _wi(tmp_path, start, 2, adopted(start + 100 * hour), "# 遅い依頼\n")
    first = _wi(tmp_path, start, 3, "type: uwi\nstate: adopted\n", _question(start + hour, start + 40 * hour))
    second = _wi(tmp_path, start, 4, "type: uwi\nstate: adopted\n", _question(start + 20 * hour, start + 49 * hour))
    _wi(tmp_path, start, 5, adopted(start + 50 * hour) + f"depends_on: [{first}, {second}]\n")
    waiting = _wi(tmp_path, end - 60 * hour, 6, "type: uwi\nstate: inbox\n", _question(end - 59 * hour, None))
    _wi(tmp_path, end - 60 * hour, 7, f"type: awi\nstate: inbox\ndepends_on: [{waiting}]\n")
    upstream = _wi(tmp_path, end - hour, 8, "type: awi\nstate: inbox\nsource: process-loop\n")
    blocked = _wi(
        tmp_path,
        end - 30 * hour,
        9,
        f"type: awi\nstate: inbox\ndepends_on: [{upstream}]\ncooldown_until: '2026-02-01T00:00:00+00:00'\ncooldown_reason: 測定の終わり\n",
    )
    later = _wi(tmp_path, end - 48 * hour, 10, adopted(end + hour))
    _wi(tmp_path, end - 48 * hour, 11, f"type: awi\nstate: inbox\nobserves: {slow}\n")
    _wi(tmp_path, end + hour, 12, "type: awi\nstate: inbox\n")

    week = metrics.work_items(tmp_path, _BOUNDS)[1]

    assert week[metrics._MEAN] == round((2 + 100 + 2) / 3, 1)
    rows = {row["WI"]: row for row in week[metrics._LONG]}
    assert {name: row["所要（時間）"] for name, row in rows.items()} == {slow: 100, later: 48, blocked: 30}
    assert rows[slow]["題名"] == "遅い依頼"
    assert rows[blocked]["待っている先行"] == [upstream]
    assert "測定の終わり" in rows[blocked]["延期"]


def test_correction_replies_count_a_correction_after_the_final_reply(tmp_path: pathlib.Path) -> None:
    start = _BOUNDS[1]
    minute = datetime.timedelta(minutes=1)

    def thread(*rows: tuple[str, str]) -> str:
        posts = []
        for number, (kind, body) in enumerate(rows):
            at = start + number * minute
            if kind == "user":
                posts.append(uwi_thread.user_post(body, now=at))
            elif kind == "question":
                choices = (uwi_thread.Choice("この方針で進めて"),)
                posts.append(
                    uwi_thread.Post(str(number), "agent", kind, at.isoformat(), body, question="問い", choices=choices)
                )
            else:
                posts.append(uwi_thread.Post(str(number), "agent", kind, at.isoformat(), body))
        return uwi_thread.Thread("報告", tuple(posts)).render()

    corrected = ("reply", "## 発話の理解\n\n- 提案・是正: 直す。")
    final = ("reply", "原因を直しました。")
    accepted = [("question", "方針の案"), ("user", "この方針で進めて"), ("reply", "進めます。")]
    unclear = [("user", "続き"), ("reply", "## 発話の理解\n\n- 分類のない項目。"), final]
    first = [("report", "報告"), ("user", "違う"), ("user", "これも"), corrected, final]
    again = [("user", "まだ違う"), ("reply", "## 発話の理解\n\n分類: 質問・是正\n\n- 直す。"), final]
    _wi(tmp_path, start, 1, "type: uwi\nstate: adopted\n", thread(*first, *again, *accepted))
    _wi(tmp_path, start, 2, "type: uwi\nstate: adopted\n", thread(*first, *unclear))
    _wi(tmp_path, start, 3, "type: uwi\nstate: inbox\n", thread(("report", "報告"), ("user", "違う"), corrected))
    late = uwi_thread.Thread(
        "報告",
        (
            uwi_thread.Post("r", "agent", "report", (_BOUNDS[2] - 4 * minute).isoformat(), "報告"),
            uwi_thread.user_post("違う", now=_BOUNDS[2] - 3 * minute),
            uwi_thread.Post("a", "agent", "reply", (_BOUNDS[2] - 2 * minute).isoformat(), corrected[1]),
            uwi_thread.Post("b", "agent", "reply", (_BOUNDS[2] - minute).isoformat(), final[1]),
            uwi_thread.user_post("また違う", now=_BOUNDS[2]),
            uwi_thread.Post("c", "agent", "reply", (_BOUNDS[2] + minute).isoformat(), corrected[1]),
        ),
    )
    _wi(tmp_path, start, 4, "type: uwi\nstate: adopted\n", late.render())

    previous, week = metrics.work_items(tmp_path, _BOUNDS)

    assert week[metrics._CORRECTED] == {
        "返事をした件数": 4,
        "返事の次の投稿もまた是正": 1,
        "割合（%）": 25.0,
        "分類できない投稿": 1,
    }
    assert previous[metrics._CORRECTED]["割合（%）"] == "該当なし"
