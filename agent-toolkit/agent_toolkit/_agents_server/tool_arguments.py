"""`atk`の起動を遅くしないため、pydanticを読み込まない。
`hidden`の引数は、以前のバージョンの担当と内部の呼び出しのために受け付けるが、スキーマと一覧には出さない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import pathlib
import shlex
import types
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, get_args, get_origin

from agent_toolkit._agents_server import delivery_uncertainty
from agent_toolkit._agents_server.tool_descriptions import (
    HANDOFF_MODEL_INPUTS,
    WRITE_USE_POLICY,
)
from agent_toolkit._common import agents_server_tools
from agent_toolkit._common.next_action import ActionableError, with_next_action
from agent_toolkit._common.rejection import Check

REQUIRED = object()


@dataclasses.dataclass(frozen=True, slots=True)
class Argument:
    name: str
    annotation: Any
    text: str
    default: Any = None
    hidden: bool = False
    flags: tuple[str, ...] = ()
    metavar: str | None = None
    limits: Mapping[str, Any] = dataclasses.field(default_factory=dict)


_INPUT_NAMES = "`atk run-script delegation-prompt -- --kind inputs <役割名>`"
_NAMED_VALUE_FORM = (
    "入力ごとに`名前=値`の形で繰り返し渡す。例: `--param round=2`。"
    "同じ名前を繰り返すと配列になる。値は文字列で届くため、オブジェクトはJSONで書く。"
)

_START_VISIBLE = (
    Argument(
        "prompt",
        str | None,
        "委譲先へ渡す依頼本文。どの役割でもそのまま届く。役割の必須の入力が足りない時も、本文があれば起動して応答の`warnings`で知らせる。"
        "`shell`では実行するコマンドを書く。"
        "委譲先が他から得られない情報だけを書き、役割文書や渡した資料の手順は書かない。"
        "`--handoff-from`と使うと、前任の終了後に分かった事実と依頼として後任へ届く。",
    ),
    Argument(
        "role",
        str | None,
        "担当の役割。省くと、本文だけで頼む通常の委譲になる。\n"
        "- `exec-review`・`add-wi`などの役割名: 手順・権限・返却の形を役割文書が定める定型作業。\n"
        "- `explore`: 1つの対象を読み取りだけで調べる。ファイルは変えない。複数の独立した対象の網羅は、役割を省いて頼む。\n"
        "- `write`: 決まった内容の文章の起草と小さな書き込み。\n"
        "- `shell`: 本文のコマンドを実行し、結果を要約して返す。\n"
        "`explore`・`write`・`shell`へは本文と最小限の決まりだけが届き、"
        "共通の手順・`AGENTS.md`・スキルは届かないため、要る前提は本文に書く。",
        flags=("--role",),
        metavar="explore|write|shell|<役割名>",
    ),
    Argument(
        "params",
        dict[str, Any] | None,
        f"役割が決めた名前付きの入力。入力の名前は{_INPUT_NAMES}で確かめる。{_NAMED_VALUE_FORM}"
        "役割が決めていない名前もそのまま届き、応答の`warnings`で知らせる。"
        "`引き継ぎ記録先`は省く（サーバーが用意し、応答の`handoff_record_path`で返す）。",
        flags=("--param",),
        metavar="NAME=VALUE",
    ),
    Argument(
        "step",
        str | None,
        "モデルを選ぶ工程（`execute`・`review`・`review_fast`・`chores`・`chores_fast`・`write`）。"
        "省くと役割の工程を使い、役割のない委譲は`execute`になる。画像や画面のレビューも`review`か`review_fast`を選ぶ。"
        "候補はその工程の`atk config`の設定を先頭から試す。"
        "ユーザーか手順書がモデルを指定した時は、`<claude|codex|agy>:<model>[/<effort>]`か"
        "`opencode:<provider>/<model>[@<effort>]`の候補をカンマで並べる。"
        "その工程の設定にない候補には`--model-override`を添える。" + WRITE_USE_POLICY,
        flags=("--step",),
        metavar="STEP",
    ),
    Argument(
        "lane",
        str | None,
        "作業するレーン（例: `lane-03`）。所有登録の作業ツリーを作業ディレクトリにする。`-C`を渡せば要らない。",
        flags=("--lane",),
        metavar="LANE",
    ),
    Argument(
        "cwd",
        str | None,
        "委譲先の作業ディレクトリ。省くと呼出元の作業ディレクトリを使い、応答の`defaults`に示す。"
        "`--handoff-from`では前任と別の場所で続ける時だけ渡す。",
        flags=("-C", "--cwd"),
        metavar="DIR",
    ),
    Argument(
        "label",
        str | None,
        "人が見分けるための32文字以内の短い名前（英小文字・数字・日本語の語をハイフンでつなぐ）。"
        "省くと役割名・レーン・コマンド名などから作る。"
        "レビューの担当は`-review`で終える（完了結果に、指摘の採否を確定する手順の`next_action`が付く）。",
        flags=("--label",),
        metavar="LABEL",
    ),
    Argument(
        "handoff_from",
        str | None,
        "終了した前任のsession_id。役割・作業場・起動時の依頼と進捗を引き継いだ後任を起動する。"
        "ほかに渡せるのは、本文（`--prompt-file`も可）・`-C`・`--lane`・`--step`・`--model-override`・`--model-override-evidence`・"
        "`--subscription-only`だけで、`-C`・`--lane`・`--step`は変える時だけ渡す。"
        "実行中の前任は、終了を待つか`atk agents kill`してから指定する。応答の`session_id`は後任である。"
        + HANDOFF_MODEL_INPUTS,
        flags=("--handoff-from",),
        metavar="SESSION_ID",
    ),
    Argument(
        "model_override",
        Literal["user_instruction", "observation", "fallback_failure"] | None,
        "設定にない候補を使う理由。ユーザーの指定は`user_instruction`、全候補の週間上限による代替は`fallback_failure`。",
        flags=("--model-override",),
    ),
    Argument(
        "model_override_evidence",
        str | None,
        "週間上限による代替の時だけ`phase:<起動した工程名>`を渡す。上限はサーバーが確かめる。",
        flags=("--model-override-evidence",),
        metavar="TEXT",
    ),
    Argument(
        "whole_contract_path",
        str | None,
        "担当へ示す全体作業契約（`work-contract.md`）の絶対パス。"
        "省くと、委譲元が受け取った契約、委譲元のmanaged-tempの`work-contract.md`の順に探す。"
        "`explore`・`write`・`shell`では使わない。",
        flags=("--whole-contract-path",),
        metavar="PATH",
    ),
    Argument(
        "subscription_only",
        Literal["claude", "codex", "agy"] | None,
        "指定した製品のサブスクリプションの枠だけで動かす。従量課金・APIクレジット・Codexのリセット権は使わず、"
        "枠が尽きたらリセットまで待つ（agyは待たずに失敗で終わる）。担当が起動する子と孫、再開、後任にも効き、後から外せない。",
        flags=("--subscription-only",),
    ),
)

_INTERNAL = "process-loopのスーパーバイザーなど、内部の呼び出しだけが使う。"
_FORMER = "以前のバージョンの引数。"

START = (
    *_START_VISIBLE,
    Argument("mode", str | None, f"{_FORMER}`role`を使う。", hidden=True, flags=("--mode",)),
    Argument("subagent_md_path", str | None, f"{_FORMER}`role`を使う。", hidden=True, flags=("--subagent-md-path",)),
    Argument("extra_params", dict[str, Any] | None, f"{_FORMER}`params`を使う。", hidden=True, flags=("--extra-params",)),
    Argument("model_type", str | None, f"{_FORMER}`step`を使う。", hidden=True, flags=("--model-type",)),
    Argument("command", str | None, f"{_FORMER}`shell`の`prompt`を使う。", hidden=True, flags=("--command",)),
    Argument("summary_policy", str | None, f"{_FORMER}`shell`の要約方針。", hidden=True, flags=("--summary-policy",)),
    Argument(
        "handoff_record_only",
        bool,
        "既存の引き継ぎ記録かセッション記録から起動し、会話の全文を生成しない。",
        default=False,
        hidden=True,
        flags=("--handoff-record-only",),
    ),
    Argument(
        "handoff_retry_failed",
        str | None,
        "同じ前任の起動失敗を`atk agents start-status`で確定した後、再試行する要求のID。",
        hidden=True,
        flags=("--handoff-retry-failed",),
    ),
    Argument(
        "startup_profile", Literal["lightweight", "default", "full"] | None, f"起動時の追加機能。{_INTERNAL}", hidden=True
    ),
    Argument(
        "claude_quota_override",
        str | None,
        "process-loopのオーケストレーターが、着手済みの作業の仕上げか`high`の仕事を起動する理由。利用枠に余裕があっても毎回渡す。"
        "渡した起動は、Claudeの週の利用枠の保護でもホストの負荷でも断らない。ほかの新しい作業には使わない。",
        hidden=True,
        flags=("--claude-quota-override",),
    ),
    Argument("excluded_engines", list[str] | None, f"新規起動で試さないエンジン。{_INTERNAL}", hidden=True),
    Argument("payg_only_engines", list[str] | None, f"従量課金の接続だけを試すエンジン。{_INTERNAL}", hidden=True),
)

SESSION_ID = Argument(
    "session_id",
    str,
    "対象の担当のID。`atk agents start`の応答か`atk agents list`が返した`session_id`。",
    default=REQUIRED,
    metavar="SESSION_ID",
)

SEND = (
    SESSION_ID,
    Argument(
        "prompt",
        str | None,
        "担当へ渡す追加の指示か、次の依頼の本文。`--instruction`と一緒に渡すと、その補足として届く。"
        "担当が他から得られない情報だけを書き、役割文書や渡した資料の手順は書かない。",
    ),
    Argument(
        "instruction",
        str | None,
        f"役割が決めた定型の指示（例: `再レビューせよ`）。指示と入力の名前は{_INPUT_NAMES}で確かめる。",
        flags=("--instruction",),
        metavar="TEXT",
    ),
    Argument(
        "params",
        dict[str, Any] | None,
        f"定型の指示の名前付きの入力。{_NAMED_VALUE_FORM}入力の名前は{_INPUT_NAMES}で確かめる。",
        flags=("--param",),
        metavar="NAME=VALUE",
    ),
    Argument(
        "contract_changes",
        dict[str, Any] | None,
        "担当が圧縮後に読み直す起動依頼へ残す、実際の要求の変更。終了済みの担当へ別の依頼を送る時は必ず指定する。"
        "今の依頼に1か所だけある原文をキー、新しい文を値にする。値が空なら取消、キーが空なら末尾への追加。"
        "本文でも同じ変更を伝える。状況の照会では省く。配送に失敗した時は起動依頼を変えない。",
        flags=("--contract-changes",),
        metavar="JSON",
    ),
    Argument(
        "new_assignment",
        bool,
        "終了済みの担当の会話を続けず、別の仕事を後任へ渡すなら真。前任には届けず、記録からの引き継ぎを案内する。",
        default=False,
        flags=("--new-assignment",),
    ),
    Argument(
        "delivery_id",
        str | None,
        "再送しても一度だけ届けるための配送ID。届いたことのあるIDでは送らず、最初の追送の結果を返す。"
        "未知のIDでは新しく送るため、照会のために出し直さない。",
        flags=("--delivery-id",),
        metavar="ID",
        limits={"min_length": 1, "max_length": 200},
    ),
    Argument("extra_params", dict[str, Any] | None, f"{_FORMER}`params`を使う。", hidden=True, flags=("--extra-params",)),
    Argument("message", str | None, "`prompt`の別名。", hidden=True, flags=("--message",)),
    Argument("supplement", str | None, f"{_FORMER}`prompt`を使う。", hidden=True, flags=("--supplement",)),
    Argument(
        "timeout",
        float,
        "配送の結果を待つ上限の秒数。省略時は270秒。",
        default=delivery_uncertainty.DEFAULT_SEND_MESSAGE_TIMEOUT,
        hidden=True,
        flags=("--timeout",),
    ),
)

KILL = (
    SESSION_ID,
    Argument(
        "timeout",
        float,
        "中断を頼んでから終了を待つ上限の秒数。省略時は270秒。0なら、中断を頼んだ直後の状態を返す。",
        default=delivery_uncertainty.DEFAULT_KILL_TIMEOUT,
        flags=("--timeout",),
        metavar="SECONDS",
    ),
    Argument(
        "stop",
        bool,
        "中断を確かめて担当を破棄する。残った本文は`atk agents wait`で受け取る。",
        default=False,
        flags=("--stop",),
    ),
    Argument(
        "force",
        bool,
        "委譲先のCLIとその子プロセスをすぐに止め、終了を確かめる。委譲先が起動した担当は止まらない。",
        default=False,
        flags=("--force",),
    ),
)

STOP = (SESSION_ID,)

TRANSFER = (
    Argument(
        "predecessor_session_id",
        str | None,
        "前任の会話ID。省略して`--session-id`を渡すと孫を引き取る。",
        flags=("--predecessor-session-id",),
        metavar="SESSION_ID",
    ),
    Argument(
        "session_id",
        str | None,
        "対象の担当のID。前任だけを指定すると、その子をすべて引き取る。",
        flags=("--session-id",),
        metavar="SESSION_ID",
    ),
)

REQUEST_ID = Argument(
    "request_id",
    str,
    "呼出元が起動の前に作って持つUUID v4（標準形式）。引き継ぎでも同じ",
    default=REQUIRED,
    metavar="REQUEST_ID",
)

START_STATUS = (
    dataclasses.replace(
        REQUEST_ID, text="`atk agents start-submit`で使ったUUID v4か、前任の`atk agents show`が返した`handoff_request_id`"
    ),
)


OPERATIONS: Mapping[str, tuple[Argument, ...]] = {
    "start": START,
    "start_submit": (REQUEST_ID, *START),
    "start_status": START_STATUS,
    "send_message": SEND,
    "kill": KILL,
    "stop": STOP,
    "transfer_ownership": TRANSFER,
}


@functools.cache
def _model(operation: str) -> Any:
    from pydantic import BeforeValidator, Field, create_model

    fields: dict[str, Any] = {}
    for item in OPERATIONS[operation]:
        extra = (BeforeValidator(agents_server_tools.text_value_or_none),) if item.name == "prompt" else ()
        default = {} if item.default is REQUIRED else {"default": item.default}
        fields[item.name] = (Annotated[item.annotation, *extra, Field(**item.limits)], Field(**default))
    return create_model(operation, **fields)


def validated(operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    from pydantic import ValidationError

    try:
        accepted = _model(operation).model_validate(dict(arguments))
    except ValidationError as error:
        reasons = "、".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors())
        raise ActionableError(
            Check.MISTAKE.explain(f"引数を受け付けられません: {reasons}"),
            next_action=f"`atk agents {operation.replace('_', '-')} --help`で引数の形を確かめて出し直す",
        ) from error
    return {name: getattr(accepted, name) for name in type(accepted).model_fields}


_DESTINATION = "tool_"


def add_flags(parser: argparse.ArgumentParser, arguments: Sequence[Argument]) -> None:
    for item in arguments:
        options: dict[str, Any] = {"help": argparse.SUPPRESS if item.hidden else item.text.replace("%", "%%")}
        if not item.flags:
            if item.hidden:
                continue
            parser.add_argument(_DESTINATION + item.name, nargs="?", metavar=item.metavar or item.name.upper(), **options)
            continue
        options |= {"dest": _DESTINATION + item.name, "default": None}
        if item.annotation is bool:
            parser.add_argument(*item.flags, action="store_const", const=True, **options)
            continue
        choices = next((get_args(kind) for kind in _members(item.annotation) if get_origin(kind) is Literal), None)
        if item.name == "params":
            options |= {"action": "append", "type": _named_value}
        elif any(get_origin(kind) is dict for kind in _members(item.annotation)):
            options["type"] = _json_object
        elif item.annotation is float:
            options["type"] = float
        parser.add_argument(*item.flags, metavar=None if choices else item.metavar, choices=choices, **options)


def given(args: argparse.Namespace, arguments: Sequence[Argument]) -> dict[str, Any]:
    values = {item.name: value for item in arguments if (value := getattr(args, _DESTINATION + item.name, None)) is not None}
    if named := values.get("params"):
        values["params"] = {
            name: found[0] if len(found := [value for key, value in named if key == name]) == 1 else found
            for name in dict(named)
        }
    return values


def start_command(arguments: Mapping[str, Any]) -> str:
    words = ["atk", "agents", "start"]
    for item in START:
        if not item.flags or not (value := arguments.get(item.name)):
            continue
        flag = item.flags[0]
        if item.name == "params":
            for name, given_value in value.items():
                for entry in given_value if isinstance(given_value, list) else [given_value]:
                    text = entry if isinstance(entry, str) else json.dumps(entry, ensure_ascii=False)
                    words += [flag, f"{name}={text}"]
        elif value is True:
            words.append(flag)
        else:
            words += [flag, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)]
    if prompt := arguments.get("prompt"):
        words += ["--", prompt]
    return shlex.join(words)


def undecodable(value: Any) -> str | None:
    """OSから受け取った引数のうちUTF-8として読めないバイトは、Pythonでは単独のサロゲートになる。
    pyfltr: allow-comment(外部制約)
    """
    if isinstance(value, pathlib.PurePath):
        value = str(value)
    if isinstance(value, str):
        return value if any("\ud800" <= char <= "\udfff" for char in value) else None
    if isinstance(value, Mapping):
        value = [item for pair in value.items() for item in pair]
    if isinstance(value, (list, tuple)):
        return next((found for item in value if (found := undecodable(item)) is not None), None)
    return None


def undecodable_error(name: str, value: str) -> str:
    position = next(index for index, char in enumerate(value) if "\ud800" <= char <= "\udfff")
    around = value[max(0, position - 20) : position + 21].encode("utf-8", "backslashreplace").decode("utf-8")
    return with_next_action(
        f"{name}の値にUTF-8として読めない文字がある: {around}",
        "値を作ったコマンドが文字の途中で切ったり区切ったりしていないかを確かめ、出力を直してから出し直す",
    )


def check_text(arguments: Mapping[str, Any], declared: Sequence[Argument]) -> str | None:
    flags = {item.name: item.flags[0] for item in declared if item.flags}
    for name, value in arguments.items():
        label = flags.get(name, name)
        entries = value.items() if isinstance(value, Mapping) else ((None, value),)
        for key, item in entries:
            if (broken := undecodable(key)) is not None or (broken := undecodable(item)) is not None:
                shown = "" if key is None else f" {str(key).encode('utf-8', 'backslashreplace').decode('utf-8')}"
                return undecodable_error(f"`{label}{shown}`", broken)
    return None


def _members(annotation: Any) -> tuple[Any, ...]:
    return get_args(annotation) if isinstance(annotation, types.UnionType) else (annotation,)


def _named_value(text: str) -> tuple[str, str]:
    name, separator, value = text.partition("=")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"`名前=値`の形で渡す: {text}"))
    return name.strip(), value


def _json_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"JSONとして読めない: {error}")) from error
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain(f"JSONオブジェクトで渡す: {text}"))
    return value
