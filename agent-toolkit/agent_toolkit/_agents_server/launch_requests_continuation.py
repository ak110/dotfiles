from __future__ import annotations

import contextlib
import functools
import json
import pathlib
import re
import subprocess
from collections.abc import Callable, Mapping

from agent_toolkit._agents_server.launch_requests_inputs import (
    _PLUGIN_ROOT_VARIABLE,
    input_file_list,
    named_input_lines,
    path_lines_to_json,
)
from agent_toolkit._agents_server.launch_requests_materials import full_review_head, prepare_reader_materials
from agent_toolkit._common import delivery_class, storage_locations, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import draft_review_responses
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._review import table_inputs

_SUPPLEMENT_BOUNDARY = "\n\n## 補足\n\n"
_REVIEW_FREEFORM_WORDS = re.compile(r"再レビュー|再判定|再確認|(?<![A-Za-z])round(?![A-Za-z])", re.IGNORECASE)
_NOT_REREVIEW = "再レビューの依頼ではない"
_INSTRUCTION_LABEL = "instruction:"


def named_followup_body(prompt: str) -> str:
    return prompt.partition(_SUPPLEMENT_BOUNDARY)[0]


def _continuation_recovery(declaration: task_documents.TaskDocumentDeclaration | str | None) -> str:
    freeform = json.dumps({"prompt": "<今回の指示と新しい入力>"}, ensure_ascii=False)
    guidance = "同じsession_idのsend_messageへ渡す自由文の再実行形: " + freeform
    if isinstance(declaration, str):
        return guidance + "。役割宣言を取得できないため定型指示は確認できません: " + declaration
    if declaration is None:
        return guidance + "。起動記録に役割文書がなく、宣言された定型指示はありません"
    if not declaration.continuations:
        return guidance + "。この役割に宣言された定型指示はありません"
    forms = [
        {"instruction": item.instruction, "extra_params": {name: f"<{name}>" for name in item.required}}
        for item in declaration.continuations
    ]
    return guidance + "。定型指示の最小の再実行形: " + json.dumps(forms, ensure_ascii=False)


def _rejected_unless_marked[**P, R](build: Callable[P, R]) -> Callable[P, R]:
    """本文の構築で断った追送を、送り直せると示した拒否のほかは入力の不備（`rejected`）として返す。  pyfltr: allow-comment

    未応答の指摘が残る表のように、宛先側の状態を整えれば同じ内容を送れる拒否は、拒否を作る箇所が`resendable`を付ける。
    """

    @functools.wraps(build)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return build(*args, **kwargs)
        except ActionableError as error:
            if delivery_class.classify(error) == delivery_class.UNDETERMINED:
                delivery_class.mark(error, delivery_class.REJECTED)
            raise

    return wrapper


@_rejected_unless_marked
def continuation_prompt(
    launch_prompt: str,
    followup_prompts: tuple[str, ...],
    *,
    prompt: str | None = None,
    instruction: str | None = None,
    extra_params: Mapping[str, str] | None = None,
    supplement: str | None = None,
    cwd: object = "",
) -> str:
    first_line = launch_prompt.split("\n", 1)[0]
    documents = task_documents.find_task_documents(first_line)
    declaration = task_documents.read_declaration(documents[0]) if documents else None
    if declaration is None and ".subagent.md" in first_line:
        declaration = "起動記録の役割文書へ到達できません"
    if supplement is not None and (instruction is None or prompt is not None):
        raise ActionableError(
            Check.MISTAKE.explain("supplementは宣言されたinstructionにだけ添えられます。追送は未配送です。"),
            next_action="定型指示と名前付き入力にsupplementを添えるか、自由な指示なら補足もpromptに入れる",
        )
    if (prompt is None) == (instruction is None) or (prompt is not None and extra_params is not None):
        raise ActionableError(
            Check.MISTAKE.explain("promptとinstruction/extra_paramsは排他的です。どちらか一方が必要です。"),
            next_action=_continuation_recovery(declaration),
        )
    text = prompt if prompt is not None else instruction
    assert text is not None
    lines = text.strip().splitlines()
    first = lines[0].strip().removesuffix("。") if lines else ""
    continuations = declaration.continuations if isinstance(declaration, task_documents.TaskDocumentDeclaration) else ()
    # 引数名を付けて本文に書いた定型指示も同じ検査へ通し、返却検査が新しい入力を読めるようにする。  pyfltr: allow-comment
    declared = first.removeprefix(_INSTRUCTION_LABEL).strip() if prompt is not None else first
    contract = next((item for item in continuations if item.instruction == declared), None)
    if contract is None:
        if instruction is not None:
            raise ActionableError(
                Check.MISTAKE.explain(f"宣言された継続指示ではありません: {instruction}"),
                next_action=_continuation_recovery(declaration),
            )
        if isinstance(declaration, task_documents.TaskDocumentDeclaration):
            known_lines = set(launch_prompt.splitlines())
            for followup in followup_prompts:
                first_line = followup.partition("\n")[0]
                body = (
                    named_followup_body(followup) if any(item.instruction == first_line for item in continuations) else followup
                )
                known_lines.update(body.splitlines())
            controls = frozenset(name for item in continuations for name in item.accepted)
            for line in text.splitlines():
                name, separator, value = line.partition(": ")
                if (
                    separator
                    and name in declaration.accepted - controls
                    and line in known_lines
                    and not pathlib.Path(value).is_file()
                ):
                    raise ActionableError(
                        Check.MISTAKE.explain(f"保持済みの初回入力が再掲されています: {name}"),
                        next_action="新しい要求と変更した入力だけをpromptへ渡す。参照先の更新は定型継続の名前付き入力で指定する",
                    )

        if documents and text.lstrip().startswith(("#", "---")):
            with contextlib.suppress(OSError, UnicodeError):
                root = str(task_documents.document_plugin_root(documents[0]))
                body = documents[0].read_text(encoding="utf-8").replace(_PLUGIN_ROOT_VARIABLE, root)
                candidate = text.replace(_PLUGIN_ROOT_VARIABLE, root)
                if candidate.strip() == body.strip() and body in launch_prompt:
                    raise ActionableError(
                        Check.MISTAKE.explain("保持済みの役割文書が全文再掲されています。配送していません。"),
                        next_action="今回の指示と新しい入力だけをpromptへ渡す",
                    )
        if (
            documents
            and documents[0].name == "exec-review.subagent.md"
            and first != _NOT_REREVIEW
            and _REVIEW_FREEFORM_WORDS.search(text)
        ):
            _check_review_responses(launch_prompt, documents[0], None, cwd)
        return text
    if prompt is not None:
        # 呼び出し側で組み立てた本文を、担当のプロセスがもう一度確かめる。補足は入力の行でない。  # pyfltr: allow-comment
        named, boundary, attached = text.partition(_SUPPLEMENT_BOUNDARY)
        if boundary:
            lines, supplement = named.strip().splitlines(), attached
    minimal_form = json.dumps(
        {"instruction": contract.instruction, "extra_params": {name: f"<{name}>" for name in contract.required}},
        ensure_ascii=False,
    )
    optional = sorted(set(contract.accepted) - set(contract.required))
    guidance = f"。任意で渡せる項目: {', '.join(optional) or 'なし'}。説明文は同じ呼び出しのsupplementに入れる"
    try:
        if instruction is not None and len(lines) != 1:
            raise ValueError(Check.MISTAKE.explain(f"instructionに説明行が混在しています: {instruction}"))
        params = dict(extra_params or {}) if instruction is not None else task_documents.parse_named_inputs(lines[1:])
    except ValueError as error:
        raise ActionableError(
            Check.MISTAKE.explain(str(error)), next_action="最小の再実行形: " + minimal_form + guidance
        ) from error
    missing = [name for name in contract.required if not params.get(name)]
    undeclared = [name for name in params if name not in contract.accepted]
    minimal = {name: params.get(name, f"<{name}>") for name in contract.required}
    if missing or undeclared:
        raise ActionableError(
            Check.MISTAKE.explain(f"継続入力の違反: 必須欠落={missing}; 宣言外の項目・行={undeclared}"),
            next_action="最小の再実行形: "
            + json.dumps({"instruction": contract.instruction, "extra_params": minimal}, ensure_ascii=False)
            + guidance,
        )
    for name in contract.path_lists:
        if name not in params:
            continue
        params[name] = path_lines_to_json(params[name])
        try:
            paths = input_file_list(name, params[name])
        except ActionableError as error:
            corrected = {
                **minimal,
                name: json.dumps([f"<{name}の実在するファイルの絶対パス>"], ensure_ascii=False),
            }
            raise ActionableError(
                Check.MISTAKE.explain(str(error)),
                next_action="実在するファイルの絶対パス1件か、重複の無いその非空JSON配列を渡す。最小の再実行形: "
                + json.dumps({"instruction": contract.instruction, "extra_params": corrected}, ensure_ascii=False),
            ) from error
        if contract.instruction == "レビュー指摘の対応をせよ" and name == "レビュー指摘管理表":
            for path in paths:
                table_inputs.require_repair_decisions(path)
    for name in (*contract.paths, *contract.references):
        if name not in params:
            continue
        value = params[name]
        path = pathlib.Path(value)
        if name in contract.references and not (path.is_absolute() or pathlib.PureWindowsPath(value).is_absolute()):
            continue
        if not path.is_absolute() or not path.is_file():
            raise ActionableError(
                Check.MISTAKE.explain(f"パス入力{name}を受理できません: {value}"),
                next_action=f"{name}へ実在するファイルの絶対パスだけを渡す。空白を含むファイル名はそのまま指定する",
            )
    if contract.instruction == "再判定せよ" and documents[0].name == "wi-draft-review.subagent.md":
        draft_review_responses.require_draft_responses(pathlib.Path(params["指摘の扱い"]))
    if contract.instruction == "再レビューせよ" and documents[0].name == "exec-review.subagent.md":
        _check_review_responses(launch_prompt, documents[0], params["round"], cwd)
        if params.get("対象HEAD", "").strip():
            params["対象HEAD"] = full_review_head(
                params["対象HEAD"], cwd if isinstance(cwd, str) else None, undelivered="再レビューは未配送。"
            )
    inputs = (
        prepare_reader_materials(params, continuation=True)
        if documents[0].name == "reader-fit-review.subagent.md" and "成果物" in params
        else params
    )
    body = "\n".join([contract.instruction, *named_input_lines(inputs)])
    return body if supplement is None else f"{body}{_SUPPLEMENT_BOUNDARY}{supplement}"


def _check_review_responses(launch_prompt: str, document: pathlib.Path, round_input: str | None, cwd: object) -> None:
    first_line, _, remainder = launch_prompt.partition("\n")
    if task_documents.is_builtin_task_prompt_header(first_line, document) and "\n入力:\n" not in launch_prompt:
        inputs = task_documents.parse_named_inputs(remainder.splitlines())
    elif task_documents.launched_task_document(launch_prompt) is not None or _starts_with_task_heading(first_line, document):
        inputs = task_documents.task_prompt_inputs(launch_prompt)
    else:
        # 自由本文の起動は補足や通知を含むため、名前付き入力の形の行だけを読む。  pyfltr: allow-comment
        inputs = _freeform_named_inputs(launch_prompt)
    if plan := inputs.get("計画"):
        try:
            first = pathlib.Path(json.loads(plan)[0] if plan.lstrip().startswith("[") else plan)
        except ValueError, TypeError, IndexError, KeyError:
            return
        if not first.is_absolute():
            return
        table = first.with_suffix(".exec-review.tsv")
        try:
            table.stat()
        except FileNotFoundError:
            return
    elif inputs.get("CI記録"):
        oid = _review_series_oid(inputs.get("修正系列の開始時のHEAD", ""), cwd)
        table = table_inputs.find_ci_review_table(oid, home=storage_locations.home())
        if table is None:
            return
    else:
        return
    if round_input is None:
        table_inputs.require_recheck_responses(table, None)
        return
    try:
        round_value = int(round_input)
        if round_value < 1:
            raise ValueError
    except ValueError as error:
        raise ActionableError(
            Check.MISTAKE.explain("roundは1以上の整数で指定する。再レビューは未配送"),
            next_action="今回のラウンド番号をroundに指定して再レビューを送り直す",
        ) from error
    table_inputs.require_recheck_responses(table, round_value)


def _starts_with_task_heading(first_line: str, document: pathlib.Path) -> bool:
    return re.match(rf"`?{re.escape(str(document))}`?\s*の手順を実行せよ", first_line.strip()) is not None


def _freeform_named_inputs(launch_prompt: str) -> dict[str, str]:
    inputs: dict[str, str] = {}
    for line in launch_prompt.rpartition("\n入力:\n")[2].splitlines():
        name, separator, value = line.partition(":")
        if separator and value.startswith(" ") and task_documents.INPUT_NAME_PATTERN.fullmatch(name):
            inputs.setdefault(name, value.strip())
    return inputs


def _review_series_oid(oid: str, cwd: object) -> str:
    next_action = "対象のGit作業ツリーで修正系列の開始時のHEADを確認し、再レビューを送り直す"
    if not re.fullmatch("[0-9a-f]{7,64}", oid):
        raise ActionableError(
            Check.MISTAKE.explain("修正系列の開始時のHEADは7桁以上のコミットOIDで指定する。再レビューは未配送"),
            next_action=next_action,
        )
    if not isinstance(cwd, str) or (cwd and not pathlib.Path(cwd).is_absolute()):
        raise ActionableError(
            Check.MISTAKE.explain("記録のcwdには対象作業ツリーの絶対パスを指定する。再レビューは未配送"),
            next_action=next_action,
        )
    try:
        result = git_command.run(
            ["rev-parse", "--verify", "--short=7", "--end-of-options", f"{oid}^{{commit}}"],
            cwd=cwd or None,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ActionableError(
            f"修正系列の開始時のHEADを解決できないため再レビューは未配送: {oid}: {error}", next_action=next_action
        ) from error
    if result.returncode:
        raise ActionableError(
            Check.MISTAKE.explain(
                f"修正系列の開始時のHEADを解決できないため再レビューは未配送: {oid}: {result.stderr.strip()}"
            ),
            next_action=next_action,
        )
    short = result.stdout.strip()
    if not short or not oid.startswith(short):
        raise ActionableError(
            Check.MISTAKE.explain(f"修正系列の開始時のHEADを一意なコミットOIDへ解決できないため再レビューは未配送: {oid}"),
            next_action=next_action,
        )
    return short
