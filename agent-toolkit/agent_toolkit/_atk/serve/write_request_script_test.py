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
let made = 0;
const newRequestId = () => `id-${made += 1}`;
const window = {addEventListener() {}};
const stored = {};
const localStorage = {getItem: key => stored[key] ?? null, setItem: (key, value) => { stored[key] = value; }};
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


_SENDS = """
const sent = [];
let answers = [];
globalThis.fetch = async (url, {headers = {}} = {}) => {
  sent.push([headers["X-Atk-Write-Id"], "X-Atk-Write-Age" in headers]);
  const status = answers.shift();
  if (!status) throw new TypeError("Failed to fetch");
  return new Response("{}", {status, headers: {"Content-Type": "application/json"}});
};
const press = async (text, results, version = 1) => {
  answers = results;
  const body = JSON.stringify({filename: "a.md", text, expected_content: `v${version}`});
  const {status} = await writeRequest("/api/entries/answer", {method: "POST", body}).catch(() => ({}));
  return status;
};
"""


def test_only_an_unanswered_write_is_sent_again_with_its_id() -> None:
    result = _run(
        _SENDS
        + """
      const statuses = [
        await press("A", [0, 200]), await press("A", [400]),
        await press("B", []), await press("B", [200], 2),
        await press("C", []), await press("D", []), await press("C", [200]),
      ];
      return {statuses, sent, left: isUnanswered("a.md")};
    """
    )
    assert result["statuses"] == [200, 400, None, 200, None, None, 200]
    assert result["sent"] == [
        ["id-1", False], ["id-1", True],
        ["id-2", False],
        ["id-3", False], *[["id-3", True]] * 4,
        ["id-4", False], *[["id-4", True]] * 3,
        ["id-5", False], *[["id-5", True]] * 3,
        ["id-4", True],
    ]  # fmt: skip
    assert result["left"] is True


def test_shutdown_preserves_the_write_until_the_server_refuses_or_answers() -> None:
    result = _run(
        """
      const sent = [];
      let now = 0;
      Date.now = () => now;
      for (const [path, payload] of [["batch", {text: "本文"}], ["answer", {filename: "a.md", answer: "はい"}]]) {
        const attempts = [];
        sent.push(attempts);
        for (const [status, code] of [[503, "shutdown"], [409, "shutdown"], [500, "git_interrupted"], [503, "busy"], [200]]) {
          globalThis.fetch = async (_url, {headers}) => {
            attempts.push([headers["X-Atk-Write-Id"], headers["X-Atk-Write-Age"]]);
            return new Response(JSON.stringify({code}), {status, headers: {"Content-Type": "application/json"}});
          };
          await writeRequest("/api/entries/" + path, {method: "POST", body: JSON.stringify(payload)});
          now += 30000;
        }
      }
      return {sent};
    """
    )
    assert len(result["sent"]) == 2
    for attempts in result["sent"]:
        first, restarted, interrupted, busy, success = attempts
        assert restarted == [first[0], "30000"]
        assert len({first[0], interrupted[0], busy[0], success[0]}) == 4
        assert all(age is None for _, age in (first, interrupted, busy, success))


def test_an_operation_done_again_after_another_one_is_not_answered_from_the_first() -> None:
    result = _run(
        _SENDS
        + """
      const move = async (action, results) => {
        answers = results;
        const body = JSON.stringify({filenames: ["a.md"]});
        await writeRequest(`/api/entries/${action}`, {method: "POST", body}).catch(() => {});
      };
      await move("hold", []);
      const waiting = isUnanswered("a.md");
      await move("unhold", [200]);
      await move("hold", [200]);
      return {waiting, sent, left: isUnanswered("a.md")};
    """
    )
    assert [ident for ident, _aged in result["sent"]] == ["id-1"] * 4 + ["id-2", "id-3"]
    assert (result["waiting"], result["left"]) == (True, False)


def test_the_same_words_to_another_post_and_an_old_press_are_new_writes() -> None:
    result = _run(
        _SENDS
        + """
      let now = 0;
      Date.now = () => now;
      const send = async (url, payload, context, results) => {
        answers = results;
        await writeRequest(url, {method: "POST", body: JSON.stringify(payload), context}).catch(() => {});
      };
      const answer = {filename: "a.md", answer: "はい"};
      await send("/api/entries/answer", answer, "post-1", []);
      await send("/api/entries/answer", answer, "post-2", [200]);
      await send("/api/entries/answer", answer, "post-1", [200]);
      await send("/api/process-loop/glatasks", {}, undefined, []);
      now = 500_000;
      await send("/api/process-loop/glatasks", {}, undefined, []);
      now = 700_000;
      await send("/api/process-loop/glatasks", {}, undefined, [200]);
      return {sent, stored: Object.values(stored)};
    """
    )
    pressed = [ident for index, (ident, _aged) in enumerate(result["sent"]) if index in {0, 4, 5, 6, 10, 14}]
    assert pressed == ["id-1", "id-2", "id-1", "id-3", "id-3", "id-4"]
    assert result["stored"] == ["{}"]


def test_an_answer_cut_off_in_its_body_is_sent_again() -> None:
    result = _run(
        _SENDS
        + """
      const complete = globalThis.fetch;
      let cut = true;
      globalThis.fetch = async (...request) => {
        const response = await complete(...request);
        if (!cut) return response;
        cut = false;
        return new Response(new ReadableStream({start: stream => stream.error(new TypeError("cut"))}), {status: 200});
      };
      return {status: await press("A", [200, 200]), sent};
    """
    )
    assert result == {"status": 200, "sent": [["id-1", False], ["id-1", True]]}


def test_a_success_without_a_body_is_an_answer() -> None:
    result = _run(
        """
      const sent = [];
      globalThis.fetch = async (_url, {headers}) => {
        sent.push(headers["X-Atk-Write-Id"]);
        return new Response(null, {status: 204});
      };
      const states = [];
      for (let count = 0; count < 2; count += 1) {
        states.push((await settleAnswer(writeRequest("/api/plans/retry-host?host=h", {method: "POST"}))).state);
      }
      return {states, sent};
    """
    )
    assert result == {"states": ["done", "done"], "sent": ["id-1", "id-2"]}


def test_asking_leaves_the_record_to_the_user_of_the_answer() -> None:
    result = _run(
        """
      let kept;
      globalThis.fetch = async url => {
        if (kept === undefined) throw new TypeError("Failed to fetch");
        const headers = {"Content-Type": "application/json", "X-Atk-Write-Answer": kept, "X-Url": url};
        return new Response("{}", {status: kept === "none" ? 404 : 401, headers});
      };
      const write = await writeRequest("/api/entries/hold", {method: "POST", body: '{"filenames":["a.md"]}'})
        .catch(error => error.write);
      const outcomes = [];
      for (kept of [undefined, "", "none", "kept"]) {
        const answer = await askWrite(write).then(found => found && found.headers.get("X-Url"), () => "failed");
        outcomes.push([answer, isUnanswered("a.md")]);
      }
      forgetWrite(write);
      outcomes.push(isUnanswered("a.md"));
      return outcomes;
    """
    )
    assert result == [["failed", True], ["failed", True], [None, True], ["/api/write-answers/id-1", True], False]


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
