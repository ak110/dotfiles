"""役割宣言と既存の起動・セッション記録から組み込み委譲用の最小本文を生成する。"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Literal

import pydantic
from agent_toolkit._agents_server import launch_requests
from agent_toolkit._common import agents_server_tools, session_registry
from agent_toolkit._common.next_action import ActionableError


class PromptRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    kind: Literal["inputs", "initial", "continuation"]
    role: str | None = pydantic.Field(None, validation_alias=pydantic.AliasChoices("role", "subagent_md_path"))
    session_id: str | None = None
    history_file: str | None = None
    cwd: str | None = None
    instruction: str | None = None
    params: dict[str, Any] | None = pydantic.Field(None, validation_alias=pydantic.AliasChoices("params", "extra_params"))
    prompt: str | None = None


def _named_inputs(request: PromptRequest) -> dict[str, str] | None:
    return agents_server_tools.canonical_arguments({"params": request.params}).get("extra_params")


def generate(request: PromptRequest) -> dict[str, Any]:
    if request.kind == "inputs":
        if not request.role or request.model_fields_set - {"kind", "role"}:
            raise ValueError("入力案内はkindにinputsを指定し、roleへ役割名か役割文書の絶対パスだけを渡す")
        return {"kind": request.kind, **launch_requests.task_document_inputs(request.role)}
    if request.kind == "initial":
        if not request.role or any((request.session_id, request.history_file, request.instruction, request.prompt)):
            raise ValueError("初回はroleとparams、作業場所が確定していればcwdを指定する")
        prompt = launch_requests.builtin_task_prompt(request.role, _named_inputs(request) or {}, cwd=request.cwd)
    else:
        if request.cwd is not None:
            raise ValueError("cwdは初回の起動の本文を作る時だけ指定する")
        if request.session_id and request.history_file:
            raise ValueError("session_idとhistory_fileは排他的に指定する")
        history = session_registry.LaunchInfo()
        cwd = ""
        if request.session_id:
            resolution = session_registry.resolve_conversation(request.session_id)
            info = resolution.resume_info or resolution.handoff_info
            if info is None:
                raise ValueError("session_idの起動記録を解決できない。役割文書か既存記録を指定する")
            history = info.launch_info
            cwd = info.cwd
        elif request.history_file:
            path = pathlib.Path(request.history_file)
            if not path.is_absolute():
                raise ValueError("history_fileは既存の起動・セッション記録JSONの絶対パスを指定する")
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("history_fileはpromptとfollowup_promptsを保持するJSONオブジェクトが必要")
            history = session_registry.LaunchInfo.from_record(payload)
            cwd = payload.get("cwd", "")
        if request.role:
            if history.prompt:
                raise ValueError("保持済みの役割とroleは同時に指定しない")
            document = launch_requests.resolve_task_document_path(request.role)
            history = session_registry.LaunchInfo(prompt=f"{document}の手順を実行せよ。")
        prompt = launch_requests.continuation_prompt(
            history.prompt,
            prompt=request.prompt,
            instruction=request.instruction,
            extra_params=_named_inputs(request),
            cwd=cwd,
        )
    return {"kind": request.kind, "prompt": prompt}


def _request(parser: argparse.ArgumentParser, args: argparse.Namespace) -> PromptRequest:
    guidance = "入力名の照会は --kind inputs <役割名>、要求JSONは --input <絶対パス> で渡す"
    for option, values in (("--input", args.input), ("--kind", args.kind), ("--role", args.role)):
        if values and len(values) != 1:
            parser.error(f"{option}は1回指定する。{guidance}")
    input_path = args.input[0] if args.input else None
    kind = args.kind[0] if args.kind else None
    named_role = args.role[0] if args.role else None
    if input_path is not None:
        if any(value is not None for value in (kind, named_role, args.positional_role)):
            parser.error(f"--input と照会の引数は一方の形式を選ぶ。{guidance}")
        if not input_path.is_absolute():
            raise ValueError("--inputへ絶対パスを指定する")
        return PromptRequest.model_validate_json(input_path.read_text(encoding="utf-8"))
    if kind != "inputs":
        parser.error(guidance)
    if (named_role is None) == (args.positional_role is None):
        parser.error(f"役割は位置引数か --role の一方に指定する。{guidance}")
    return PromptRequest(kind="inputs", role=named_role if named_role is not None else args.positional_role)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description=(
            (__doc__ or "") + " 入力名と説明の所在は --kind inputs <役割名> か --role <役割名> --kind inputs で確認する。"
            "役割名の代わりに役割文書の絶対パスも使える。要求JSONではkindをinputs、initial、continuationから選ぶ。"
            "要求JSONのinputsはroleに役割名か役割文書の絶対パスを指定する。"
            "initialはroleと任意のparamsを指定する。"
            "continuationはsession_idまたはhistory_fileの一方を指定し、instructionとparams、またはpromptを指定する。"
            "session_idとhistory_fileは併用できず、保持済みの役割があるcontinuationへroleは指定できない。"
            "CI表の検索ではhistory_fileに保存された絶対cwdを使う。cwdを持たないか空の記録は対象作業ツリーから呼び出す。"
            "このCLIは委譲先を起動しない。initialとcontinuationはstartまたは既存の委譲手段へ渡す本文を返す。"
        ),
    )
    parser.add_argument("--input", action="append", type=pathlib.Path, metavar="PATH", help="要求JSONの絶対パス")
    parser.add_argument("--kind", action="append", metavar="inputs", help="引数で入力名を照会する")
    parser.add_argument("--role", action="append", metavar="ROLE", help="入力名を調べる役割名か役割文書の絶対パス")
    parser.add_argument("positional_role", metavar="ROLE", nargs="?", help="--role の代わりに指定する役割")
    args = parser.parse_args(argv)
    try:
        result = generate(_request(parser, args))
    except (OSError, ValueError) as error:
        print(
            json.dumps(
                {
                    "error": str(error),
                    "next_action": error.next_action
                    if isinstance(error, ActionableError)
                    else "違反した入力を直し、同じ生成CLIを再実行する",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
