from __future__ import annotations

import json
import re
import subprocess
import typing

import pytest

from agent_toolkit._atk.serve import assets, runtime
from agent_toolkit._testing import isolation
from agent_toolkit._testing.serve_support import _module_body

_STUBS = """
const BASE_PATH = "";
const interruptedByShutdown = payload => payload?.code === "shutdown";
const newRequestId = () => "id";
const pause = () => Promise.resolve();
const recoveryDelay = () => 0;
"""
_ACTION = '{action: "取り込みを始められ", check: "もう一度押してください。"}'
_UNKNOWN = "取り込みを始められたか確かめられません。serve-hostから応答がありませんでした。もう一度押してください。"
_SHUTDOWN = json.loads(runtime.SHUTDOWN_RESPONSE_BODY)


def _answer(status: int, body: object, content_type: str = "application/json") -> str:
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    options = {"status": status, "headers": {"Content-Type": content_type}}
    return f"new Response({json.dumps(text)}, {json.dumps(options)})"


_CASES: dict[str, tuple[str, str, str | None]] = {
    "成功": (_answer(202, {"id": "1"}), "done", None),
    "理由だけの拒否": (
        _answer(401, {"error": "ログインが必要です。"}),
        "refused",
        "取り込みを始められませんでした: ログインが必要です。",
    ),
    "次の操作つきの拒否": (
        _answer(502, {"error": "接続できません。", "next_action": "SSHの接続を確かめる"}),
        "refused",
        "取り込みを始められませんでした: 接続できません。次の操作: SSHの接続を確かめる",
    ),
    "理由のない拒否": (
        _answer(500, "<h1>error</h1>", "text/html"),
        "refused",
        "取り込みを始められませんでした: サーバーが処理できませんでした（HTTP 500）。",
    ),
    "中継の502": (_answer(502, "<h1>Bad Gateway</h1>", "text/html"), "unknown", _UNKNOWN),
    "停止中": (_answer(503, _SHUTDOWN), "unknown", _SHUTDOWN["error"]),
    "応答なし": ('Promise.reject(new TypeError("Failed to fetch"))', "unknown", _UNKNOWN),
    "読めない成功応答": (_answer(200, "<html>", "text/html"), "unknown", _UNKNOWN),
}


def _run(script: str) -> dict[str, typing.Any]:
    read_status = _module_body(assets.SCRIPTS["read_status.js"])
    shared = [
        found[0]
        for name in ("unansweredText", "withNextAction", "requireAnswer")
        if (found := re.search(rf"^function {name}\(.*?^}}$", read_status, re.MULTILINE | re.DOTALL))
    ]
    assert len(shared) == 3
    completed = subprocess.run(
        ["node", "--input-type=commonjs"],
        input='const SERVE_HOST = "serve-host";\n'
        + _STUBS
        + "\n".join(shared)
        + _module_body(assets.SCRIPTS["write_request.js"])
        + f"\n(async () => {{\n{script}\n}})().then(result => process.stdout.write(JSON.stringify(result)));\n",
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        env=isolation.build_host_environ(),
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.mark.parametrize("name", _CASES)
def test_every_answer_is_done_refused_or_unknown(name: str) -> None:
    sending, state, message = _CASES[name]
    result = _run(f"return settleAnswer((async () => {sending})(), {_ACTION});")
    assert (result["state"], result.get("message")) == (state, message)


def _fetches(source: str) -> list[str]:
    calls = []
    for found in re.finditer(r"(?<![\w.])fetch\(", source):
        depth, end = 1, found.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(source[end], 0)
            end += 1
        calls.append(source[found.end() : end - 1])
    return calls


def test_screens_write_only_through_the_shared_request() -> None:
    writes = {
        name: count
        for name, source in assets.SCRIPTS.items()
        if (count := sum(bool(re.search(r"\bmethod:(?! \"HEAD\")", call)) for call in _fetches(source)))
    }
    assert writes == {
        "common.js": 1,  # 計測の送信。離脱の時にも送り、結果を画面に出さない。 pyfltr: allow-comment(判断の理由)
        "passkey.js": 1,  # ログイン画面は共通部品に依存しない。 pyfltr: allow-comment(判断の理由)
        "usage.js": 1,  # 利用枠の再取得は読み取りのやり直しである。 pyfltr: allow-comment(判断の理由)
    }, "書き込みは`write_request.js`の`writeRequest`と`settleAnswer`を通す"
