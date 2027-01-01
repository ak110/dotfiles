from __future__ import annotations

import functools
import json
import pathlib
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence

from agent_toolkit._agents_server import review_breakage
from agent_toolkit._agents_server.launch_requests_inputs import (
    input_file_list,
    named_input_lines,
    path_lines_to_json,
)
from agent_toolkit._agents_server.launch_requests_materials import (
    check_shown_paths,
    full_review_head,
    material_paths,
    prepare_reader_materials,
    previous_reader_targets,
)
from agent_toolkit._common import delivery_class, renamed_fields, storage_locations, task_documents
from agent_toolkit._common.next_action import ActionableError, LaunchInputError, for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._review import table_inputs

_SUPPLEMENT_BOUNDARY = "\n\n## 補足\n\n"
_REVIEW_FREEFORM_WORDS = re.compile(r"再レビュー|再判定|再確認|(?<![A-Za-z])round(?![A-Za-z])", re.IGNORECASE)
_NOT_REREVIEW = "再レビューの依頼ではない"
_INSTRUCTION_LABEL = "instruction:"


def named_followup_body(prompt: str) -> str:
    return prompt.partition(_SUPPLEMENT_BOUNDARY)[0]


def latest_inputs_with(name: str, launch_prompt: str, followups: Sequence[str], document: pathlib.Path) -> dict[str, str]:
    declaration = task_documents.read_declaration(document)
    instructions = (
        {item.instruction for item in declaration.continuations if name in item.accepted}
        if isinstance(declaration, task_documents.TaskDocumentDeclaration)
        else set()
    )
    for followup in reversed(followups):
        lines = named_followup_body(followup).strip().splitlines()
        if lines and lines[0] in instructions:
            params = task_documents.parse_named_inputs(lines[1:])
            if name in params:
                return params
    return task_documents.task_prompt_inputs(launch_prompt)


def _send_command(*given: str) -> str:
    return f"`{shlex.join(['atk', 'agents', 'send-message', '<session_id>', *given])}`"


def _instruction_command(instruction: str, params: Mapping[str, str]) -> str:
    named = [part for name, value in params.items() for part in ("--param", f"{name}={value}")]
    return _send_command("--instruction", instruction, *named)


def _continuation_recovery(declaration: task_documents.TaskDocumentDeclaration | str | None) -> str:
    guidance = "自由文の再実行形: " + _send_command("<今回の指示と新しい入力>")
    if isinstance(declaration, str):
        return guidance + "。役割宣言を取得できないため定型指示は確認できません: " + declaration
    if declaration is None:
        return guidance + "。起動記録に役割文書がなく、宣言された定型指示はありません"
    if not declaration.continuations:
        return guidance + "。この役割に宣言された定型指示はありません"
    forms = [
        _instruction_command(item.instruction, {name: f"<{name}>" for name in item.required})
        for item in declaration.continuations
    ]
    return guidance + "。定型指示の最小の再実行形: " + " / ".join(forms)


def _rejected_unless_marked[**P, R](build: Callable[P, R]) -> Callable[P, R]:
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
    *,
    prompt: str | None = None,
    instruction: str | None = None,
    extra_params: Mapping[str, str] | None = None,
    supplement: str | None = None,
    cwd: object = "",
    followups: Sequence[str] = (),
    include_review_list: bool = True,
) -> str:
    first_line = launch_prompt.split("\n", 1)[0]
    documents = task_documents.find_task_documents(first_line)
    declaration = task_documents.read_declaration(documents[0]) if documents else None
    if declaration is None and ".subagent.md" in first_line:
        declaration = "起動記録の役割文書へ到達できません"
    if supplement is not None and (instruction is None or prompt is not None):
        raise LaunchInputError(
            Check.MISTAKE.explain("補足は宣言された定型の指示にだけ添えられます。追送は未配送です。"),
            next_action="定型の指示と名前付き入力に補足を添えるか、自由な指示なら補足も本文に入れる",
        )
    if (prompt is None) == (instruction is None) or (prompt is not None and extra_params is not None):
        raise LaunchInputError(
            Check.MISTAKE.explain("本文か定型の指示（`--instruction`）のどちらかが必要です。"),
            next_action=_continuation_recovery(declaration),
        )
    text = prompt if prompt is not None else instruction
    assert text is not None
    lines = text.strip().splitlines()
    first = lines[0].strip().removesuffix("。") if lines else ""
    continuations = declaration.continuations if isinstance(declaration, task_documents.TaskDocumentDeclaration) else ()
    declared = first.removeprefix(_INSTRUCTION_LABEL).strip() if prompt is not None else first
    contract = next((item for item in continuations if item.instruction == declared), None)
    if contract is None:
        if instruction is not None:
            raise LaunchInputError(
                Check.MISTAKE.explain(f"宣言された継続指示ではありません: {instruction}"),
                next_action=_continuation_recovery(declaration),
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
        named, boundary, attached = text.partition(_SUPPLEMENT_BOUNDARY)
        if boundary:
            lines, supplement = named.strip().splitlines(), attached
    minimal_form = _instruction_command(contract.instruction, {name: f"<{name}>" for name in contract.required})
    optional = sorted(set(contract.accepted) - set(contract.required))
    guidance = f"。任意で渡せる項目: {', '.join(optional) or 'なし'}。説明は`<session_id>`の次の引数に本文として書く"
    if instruction is not None and len(lines) != 1:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"instructionに説明行が混在しています: {instruction}"),
            next_action="最小の再実行形: " + minimal_form + guidance,
        )
    if instruction is None:
        explanation: list[str] = []
        params = task_documents.parse_named_inputs(lines[1:], rest=explanation)
        if explanation:
            supplement = "\n".join([*explanation, *([supplement] if supplement else [])])
    else:
        params = dict(extra_params or {})
    params = renamed_fields.with_accepted_names(params, contract.accepted)
    missing = [name for name in contract.required if not params.get(name)]
    if documents[0].name == "reader-fit-review.subagent.md" and not params.get("成果物"):
        try:
            previous = previous_reader_targets(latest_inputs_with("成果物", launch_prompt, followups, documents[0]))
        except ActionableError, KeyError, ValueError:
            missing.append("成果物")
        else:
            params = {**params, "成果物": previous}
    minimal = {name: params.get(name) or f"<{name}>" for name in dict.fromkeys([*contract.required, *missing])}
    if missing and prompt is not None:
        if documents[0].name == "exec-review.subagent.md":
            _check_review_responses(launch_prompt, documents[0], None, cwd)
        return prompt
    if missing:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"定型の指示に要る入力がありません: {'、'.join(missing)}"),
            next_action="最小の再実行形: " + _instruction_command(contract.instruction, minimal) + guidance,
        )
    review_round = (
        _review_round(params["round"])
        if contract.instruction == "再レビューせよ" and documents[0].name == "exec-review.subagent.md"
        else None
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
            raise LaunchInputError(
                Check.MISTAKE.explain(str(error)),
                next_action="実在するファイルの絶対パス1件か、重複の無いその非空JSON配列を渡す。最小の再実行形: "
                + _instruction_command(contract.instruction, corrected),
            ) from error
        if contract.instruction == "レビュー指摘の対応をせよ" and name == "レビュー指摘管理表":
            for path in paths:
                table_inputs.require_repair_decisions(path)
    for name in contract.paths:
        if name in params:
            material_paths(name, params[name])
    for name in contract.references:
        check_shown_paths(name, params.get(name, ""))
    if review_round is not None:
        _check_review_responses(launch_prompt, documents[0], review_round, cwd)
        if params.get("対象HEAD", "").strip():
            params["対象HEAD"] = full_review_head(
                params["対象HEAD"], cwd if isinstance(cwd, str) else None, undelivered="再レビューは未配送。"
            )
    inputs = (
        prepare_reader_materials(params, continuation=True) if documents[0].name == "reader-fit-review.subagent.md" else params
    )
    body = "\n".join([contract.instruction, *named_input_lines(inputs)])
    breakage = ""
    if review_round is not None and include_review_list:
        given = {**_launch_inputs(launch_prompt, documents[0]), **params}
        breakage = review_breakage.section(documents[0].name, given, cwd, shown=launch_prompt)
    attached = "\n\n".join(filter(None, (supplement, breakage)))
    return f"{body}{_SUPPLEMENT_BOUNDARY}{attached}" if attached else body


def _review_round(value: str) -> int:
    try:
        review_round = int(value)
        if review_round < 1:
            raise ValueError
    except ValueError as error:
        raise LaunchInputError(
            Check.MISTAKE.explain("roundは1以上の整数で指定する。再レビューは未配送"),
            next_action=for_error(error, known="今回のラウンド番号をroundに指定して再レビューを送り直す"),
        ) from error
    return review_round


def _check_review_responses(launch_prompt: str, document: pathlib.Path, review_round: int | None, cwd: object) -> None:
    inputs = _launch_inputs(launch_prompt, document)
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
    table_inputs.require_recheck_responses(table, review_round)


def _launch_inputs(launch_prompt: str, document: pathlib.Path) -> dict[str, str]:
    first_line, _, remainder = launch_prompt.partition("\n")
    if task_documents.is_builtin_task_prompt_header(first_line, document) and "\n入力:\n" not in launch_prompt:
        return task_documents.parse_named_inputs(remainder.splitlines())
    if task_documents.launched_task_document(launch_prompt) is not None or _starts_with_task_heading(first_line, document):
        return task_documents.task_prompt_inputs(launch_prompt)
    return _freeform_named_inputs(launch_prompt)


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
        raise LaunchInputError(
            Check.MISTAKE.explain("修正系列の開始時のHEADは7桁以上のコミットOIDで指定する。再レビューは未配送"),
            next_action=next_action,
        )
    if not isinstance(cwd, str) or (cwd and not pathlib.Path(cwd).is_absolute()):
        raise LaunchInputError(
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
        raise LaunchInputError(
            Check.MISTAKE.explain(
                f"修正系列の開始時のHEADを解決できないため再レビューは未配送: {oid}: {result.stderr.strip()}"
            ),
            next_action=next_action,
        )
    short = result.stdout.strip()
    if not short or not oid.startswith(short):
        raise LaunchInputError(
            Check.MISTAKE.explain(f"修正系列の開始時のHEADを一意なコミットOIDへ解決できないため再レビューは未配送: {oid}"),
            next_action=next_action,
        )
    return short
