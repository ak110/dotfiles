from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._agents_server.launch_requests_preflight import PREFLIGHT_TIMEOUT
from agent_toolkit._agents_server.session_errors import LaunchInputError, ReviewFormatError
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._common import private_notes, storage_locations, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import related_wis, review_contract
lazy from agent_toolkit._atk import managed_temp


def _material_error(name: str, reason: str, *, invalid_input: bool = True, malformed: bool = False) -> ActionableError:
    error_type = LaunchInputError if invalid_input else ActionableError
    if name == "未解決事項" and malformed:
        error_type = ReviewFormatError
    if name == "根拠の所在":
        return error_type(
            f"探索資料の入力が不成立です: {name}: {reason}。委譲先は起動していない。",
            next_action=(
                "読取可能なUTF-8の通常ファイルの絶対パスか、取得先を添えた識別子を指定する。"
                "複数は各要素を絶対パスか取得先を添えた識別子とするJSON配列で渡し、`start`を再発行する"
            ),
        )
    if name == "review_contract":
        return error_type(
            f"探索資料の入力が不成立です: {name}: {reason}。委譲先は起動していない。",
            next_action=(
                "`atk run-script review-contract-table -- <対象WI名>... --output <絶対パス>`で条件表を書き出し"
                "（固定した`評価用WI原本`を渡す起動では`--originals <一覧の絶対パス>`も渡す）、"
                "原文照合と追記の行を書き換えて計画外の条項を足した表の絶対パスを`review_contract`へ渡して`start`を再発行する"
            ),
        )
    return error_type(
        f"探索資料の入力が不成立です: {name}: {reason}。委譲先は起動していない。",
        next_action=(
            f"`{name}`に必要な本文・差分・証拠をUTF-8の読取可能な通常ファイルへ保存し、"
            "絶対パスで補完して`start`を再発行する。reader-fit-reviewの`比較資料`は、Git管理の有無を問わず"
            '`{"比較元本文":"/保存先/旧本文.md","今回差分":"/保存先/差分.patch","現行本文":"/成果物.md"}`'
            "とし、複数成果物では同じ3項目のオブジェクト配列を渡す。計画別の範囲は`判定範囲差分`に別の保存先を渡す。"
            "成果物が全てGit管理下でcommit済みなら、"
            '`{"repository":"<作業ツリーの絶対パス>","base":"<比較元OID>","head":"<現行OID>","paths":["<相対パス>",...]}`'
            "の1つのオブジェクトで全成果物を渡せる（pathsは成果物と同じ集合）。"
            "新規成果物だけ比較元本文へ`新規`、今回差分へ`全文`を指定できる。"
            "再レビューの`未解決事項`は保存ファイルの絶対パス、その絶対パスのJSON配列か`なし`だけを渡し、説明は保存物へ書く"
        ),
    )


def _material_paths(name: str, value: str, *, allow_identifiers: bool = False) -> list[pathlib.Path]:
    value = value.strip()
    if value.startswith("["):
        try:
            items = json.loads(value)
        except json.JSONDecodeError as error:
            raise _material_error(name, Check.MISTAKE.explain("パス配列のJSONを読めない"), malformed=True) from error
        if not isinstance(items, list) or not items or any(not isinstance(item, str) or not item.strip() for item in items):
            raise _material_error(
                name, Check.MISTAKE.explain("空でない文字列を要素とする空でないJSON配列が必要"), malformed=True
            )
        if allow_identifiers:
            items = [item for item in items if item.startswith("/") or pathlib.PureWindowsPath(item).is_absolute()]
            if not items:
                return []
    else:
        if pathlib.Path(value).is_absolute() and pathlib.Path(value).is_file():
            items = [value]
        else:
            tokens = re.findall(r"`(/[^`]+)`|(/[^\s`（）()「」、。，,；;]+)", value)
            items = [quoted or bare for quoted, bare in tokens]
    if not items:
        raise _material_error(name, Check.MISTAKE.explain("保存ファイルの絶対パスが無い"))
    paths = [pathlib.Path(item) for item in items]
    errors: list[str] = []
    for path in paths:
        if not path.is_absolute() or not path.is_file():
            errors.append(f"通常ファイルを参照できない: {path}")
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                for _line in stream:
                    pass
        except (OSError, UnicodeError) as error:
            errors.append(f"UTF-8で読めない: {path}: {error}")
    if errors:
        raise _material_error(name, Check.MISTAKE.explain("\n".join(errors)))
    return paths


def _check_reader_unresolved(
    params: Mapping[str, str], review_kind: Literal["初回レビュー", "再レビュー", "引き継ぎ再レビュー"]
) -> None:
    unresolved = params.get("未解決事項", "なし" if review_kind == "初回レビュー" else "").strip()
    if unresolved == "なし":
        return
    if not unresolved.startswith("[") and not (pathlib.Path(unresolved).is_absolute() and pathlib.Path(unresolved).is_file()):
        raise _material_error(
            "未解決事項",
            Check.MISTAKE.explain("値は保存ファイルの絶対パス、その絶対パスのJSON配列か`なし`だけにし、説明は保存物へ書く"),
            malformed=not pathlib.Path(unresolved).is_absolute(),
        )
    _material_paths("未解決事項", unresolved)


CARRIED_SCOPE = "前回の修正範囲の影響先を引き継ぐ"

_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _apply_unified_diff(before: str, patch: str) -> str | None:
    lines = patch.splitlines(keepends=True)
    if sum(1 for line in lines if line.startswith("+++ ")) > 1:
        return None
    entries: list[tuple[str, str]] = []
    for line in lines:
        if line.startswith("\\"):
            if not entries:
                return None
            tag, text = entries[-1]
            entries[-1] = (tag, text.removesuffix("\n"))
        else:
            entries.append((line[:1], line[1:]))
    source = before.splitlines(keepends=True)
    result: list[str] = []
    position = 0
    index = 0
    while index < len(entries) and not (entries[index][0] == "@" and entries[index][1].startswith("@ ")):
        if entries[index][0] == "@":
            return None
        index += 1
    while index < len(entries):
        header = _HUNK_HEADER.match("@" + entries[index][1])
        if header is None:
            return None
        old_start, old_count = int(header[1]), int(header[2] if header[2] is not None else 1)
        new_count = int(header[4] if header[4] is not None else 1)
        anchor = old_start if old_count == 0 else old_start - 1
        if anchor < position or anchor > len(source):
            return None
        result.extend(source[position:anchor])
        position = anchor
        index += 1
        while old_count or new_count:
            if index >= len(entries):
                return None
            tag, text = entries[index]
            if tag in {" ", "-"}:
                if position >= len(source) or source[position] != text or old_count == 0:
                    return None
                position += 1
                old_count -= 1
            if tag in {" ", "+"}:
                if new_count == 0:
                    return None
                result.append(text)
                new_count -= 1
            if tag not in {" ", "-", "+"}:
                return None
            index += 1
    result.extend(source[position:])
    return "".join(result)


def _patch_target_error(patch: str, current: pathlib.Path) -> str | None:
    for line in patch.splitlines():
        if not line.startswith("+++ "):
            continue
        target = line[4:].split("\t", 1)[0].strip()
        if target == "/dev/null":
            return None
        relative = target.removeprefix("b/") if not pathlib.Path(target).is_absolute() else target
        if pathlib.Path(relative).is_absolute():
            matched = pathlib.Path(relative) == current
        else:
            matched = current.as_posix().endswith("/" + relative.lstrip("/"))
        return None if matched else f"差分の対象`{target}`が現行本文`{current}`と異なる成果物を指す"
    return None


def _check_patch_consistency(name: str, before: str, patch_path: pathlib.Path, current: pathlib.Path) -> None:
    patch = patch_path.read_text(encoding="utf-8")
    if error := _patch_target_error(patch, current):
        raise _material_error(name, Check.MISTAKE.explain(error))
    expected = current.read_text(encoding="utf-8")
    applied = _apply_unified_diff(before, patch) if patch else before
    if applied != expected:
        raise _material_error(
            name,
            Check.MISTAKE.explain(
                "比較元本文へ今回差分を適用した結果が現行本文と一致しない。今回差分は比較元と現行本文の本文間の完全な差分にし、"
                "計画別の差分は`判定範囲差分`へ分ける。現行本文はレビューHEADの本文を渡す"
            ),
        )


def _check_reader_materials(params: Mapping[str, str], *, continuation: bool = False) -> None:
    current = _material_paths("成果物", params["成果物"])
    if len(set(current)) != len(current):
        raise _material_error("成果物", Check.MISTAKE.explain("現行本文のパスが重複している"))
    review_kind = params.get("レビュー種別", "初回レビュー")
    if review_kind not in {"初回レビュー", "再レビュー", "引き継ぎ再レビュー"}:
        raise _material_error(
            "レビュー種別", Check.MISTAKE.explain("初回レビュー・再レビュー・引き継ぎ再レビューのいずれかが必要")
        )
    if not continuation or "未解決事項" in params:
        _check_reader_unresolved(params, review_kind)
    if "比較資料" in params:
        try:
            materials = json.loads(params["比較資料"])
        except json.JSONDecodeError as error:
            raise _material_error("比較資料", Check.MISTAKE.explain("JSONオブジェクトまたはその配列を読めない")) from error
        if isinstance(materials, dict) and set(materials) - {"判定範囲差分"} == {"repository", "base", "head", "paths"}:
            _check_git_reader_materials(materials, current)
            return
        if isinstance(materials, dict) and len(current) == 1:
            materials = [materials]
        if not isinstance(materials, list) or not materials:
            raise _material_error("比較資料", Check.MISTAKE.explain("成果物ごとの比較資料の空でない配列が必要"))
        keys = {"比較元本文", "今回差分", "現行本文"}
        covered: set[pathlib.Path] = set()
        for material in materials:
            if (
                not isinstance(material, dict)
                or set(material) - {"判定範囲差分"} != keys
                or any(not isinstance(value, str) for value in material.values())
            ):
                raise _material_error(
                    "比較資料", Check.MISTAKE.explain("比較元本文・今回差分・現行本文の3項目（任意で判定範囲差分）が必要")
                )
            actual = _material_paths("現行本文", material["現行本文"])
            if len(actual) != 1 or actual[0] not in current:
                raise _material_error("現行本文", Check.MISTAKE.explain("成果物のいずれか1件と同じパスが必要"))
            if actual[0] in covered:
                raise _material_error("比較資料", Check.MISTAKE.explain(f"現行本文の対応が重複している: {actual[0]}"))
            covered.add(actual[0])
            is_new = material["比較元本文"] == "新規"
            if review_kind != "初回レビュー" and is_new:
                raise _material_error("比較元本文", Check.MISTAKE.explain("再レビューでは前回確認した本文が必要"))
            before = ""
            if not is_new:
                before = _material_paths("比較元本文", material["比較元本文"])[0].read_text(encoding="utf-8")
            if not (is_new and material["今回差分"] == "全文"):
                patch_paths = _material_paths("今回差分", material["今回差分"])
                if len(patch_paths) != 1:
                    raise _material_error("今回差分", Check.MISTAKE.explain("成果物ごとに1件の差分ファイルが必要"))
                _check_patch_consistency("今回差分", before, patch_paths[0], actual[0])
            if "判定範囲差分" in material:
                scope_paths = _material_paths("判定範囲差分", material["判定範囲差分"])
                if len(scope_paths) != 1:
                    raise _material_error("判定範囲差分", Check.MISTAKE.explain("成果物ごとに1件の差分ファイルが必要"))
                if error := _patch_target_error(scope_paths[0].read_text(encoding="utf-8"), actual[0]):
                    raise _material_error("判定範囲差分", Check.MISTAKE.explain(error))
        if covered != set(current):
            raise _material_error("比較資料", Check.MISTAKE.explain("全成果物に比較資料を1件ずつ対応付ける必要がある"))
    else:
        if len(current) != 1:
            raise _material_error("比較資料", Check.MISTAKE.explain("複数成果物には比較資料の配列が必要"))

        scope = params["修正範囲"]
        is_new = scope.startswith("新規") and "全文" in scope
        if not is_new:
            paths = _material_paths("修正範囲（比較元本文・今回差分）", scope)
            saved = list(dict.fromkeys(path for path in paths if path != current[0]))
            if len(saved) < 2:
                raise _material_error("比較資料", Check.MISTAKE.explain("比較元本文と今回差分の保存物が必要"))

            patches = [path for path in saved if path.read_text(encoding="utf-8").startswith(("diff --git ", "--- "))]
            if len(patches) == 1 and len(saved) == 2:
                before_path = next(path for path in saved if path != patches[0])
                _check_patch_consistency(
                    "修正範囲（比較元本文・今回差分）", before_path.read_text(encoding="utf-8"), patches[0], current[0]
                )
        if review_kind != "初回レビュー" and is_new:
            raise _material_error("比較元本文", Check.MISTAKE.explain("再レビューでは前回確認した本文が必要"))


def _scope_text(params: Mapping[str, str], *, continuation: bool) -> str:
    """継続で`修正範囲`を省いたときは、担当が前回の影響先を捨てないよう引き継ぎを明示する。

    担当は継続で渡された入力で前回の値を置き換えるため、比較元と対象コミットだけの値を送ると初回の影響先を失う。
    pyfltr: allow-comment
    """
    if continuation and "修正範囲" not in params:
        return CARRIED_SCOPE
    return params.get("修正範囲", "")


def prepare_reader_materials(params: Mapping[str, str], *, continuation: bool = False) -> Mapping[str, str]:
    comparison = params.get("比較資料")
    if comparison is None:
        return params
    try:
        materials = json.loads(comparison)
    except json.JSONDecodeError:
        return params
    if not isinstance(materials, dict) or set(materials) - {"判定範囲差分"} != {"repository", "base", "head", "paths"}:
        return params
    _check_reader_materials(params, continuation=continuation)
    repository, base, head = (materials[key] for key in ("repository", "base", "head"))

    def read_git(*args: str, missing_ok: bool = False) -> bytes:
        result = git_command.run(
            ["--literal-pathspecs", *args], cwd=repository, capture_output=True, timeout=PREFLIGHT_TIMEOUT, check=False
        )
        if result.returncode != 0 and not missing_ok:
            raise _material_error("比較資料", f"指定コミットのGit資料を取得できない: {args[-1]}")
        return result.stdout if result.returncode == 0 else b""

    try:
        directory = managed_temp.create_managed_temp(managed_temp.READER_MATERIALS_PREFIX)
        saved = []
        for index, path in enumerate(materials["paths"]):
            files = {}
            destination = directory / str(index)
            for field, subdir, contents in (
                ("比較元本文", "base", read_git("show", f"{base}:{path}", missing_ok=True)),
                ("現行本文", "head", read_git("show", f"{head}:{path}")),
                (
                    "今回差分",
                    "diff",
                    read_git(
                        "-c",
                        "core.quotePath=false",
                        "diff",
                        "--no-renames",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--no-color",
                        "--text",
                        "--src-prefix=a/",
                        "--dst-prefix=b/",
                        base,
                        head,
                        "--",
                        path,
                    ),
                ),
            ):
                saved_path = destination / subdir / path
                saved_path.parent.mkdir(parents=True, exist_ok=True)
                saved_path.write_bytes(contents)
                files[field] = str(saved_path)
            if scope := materials.get("判定範囲差分", {}).get(path):
                files["判定範囲差分"] = scope
            saved.append(files)
    except (OSError, managed_temp.ManagedTempError) as error:
        raise _material_error("比較資料", f"指定コミットの資料を保存できない: {error}", invalid_input=False) from error
    prepared = {
        **params,
        "成果物": json.dumps([row["現行本文"] for row in saved], ensure_ascii=False),
        "比較資料": json.dumps(saved, ensure_ascii=False),
        "修正範囲": f"{_scope_text(params, continuation=continuation)}（比較元: {base}、対象コミット: {head}）",
    }
    _check_reader_materials(prepared, continuation=continuation)
    return prepared


def changed_screens(value: str) -> list[str]:
    """ui-ux-reviewの入力`変更画面`を、1画面か1種類の通知を1要素とする配列として読む。  pyfltr: allow-comment"""
    try:
        screens = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(Check.MISTAKE.explain(f"JSONの配列として読めない: {error}")) from error
    if not isinstance(screens, list) or not screens or any(not isinstance(item, str) or not item.strip() for item in screens):
        raise ValueError(Check.MISTAKE.explain("空でない文字列を要素とする空でないJSON配列ではない"))
    return screens


def _check_changed_screens(params: Mapping[str, str]) -> None:
    try:
        changed_screens(params.get("変更画面", ""))
    except ValueError as error:
        raise LaunchInputError(
            f"ui-ux-reviewの起動入力が不成立です。委譲先は起動していない。`変更画面`: {error}",
            next_action=(
                '`変更画面`は1画面か1種類の通知を1要素とするJSON配列で渡す（1画面でも`["/settings（設定を開く）"]`）。'
                "各要素は画面のパスかURLとその表示状態を出す操作手順、または通知の種類と文面の所在と発火させる条件の文字列とし、"
                "1つの要素に複数の画面や通知を書かずに`start`を再発行する"
            ),
        ) from error


WI_DRAFT_REVIEW_STAGE_MATERIALS = {"方針": "方針", "本文": "原稿", "投入不要": "判定の記録"}


def _check_explore_materials(task_document: pathlib.Path, params: Mapping[str, str]) -> None:
    role = task_document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    if role == "ui-ux-review":
        _check_changed_screens(params)
    if role == "wi-draft-review":
        stage = params.get("確認段階", "本文")
        if stage not in WI_DRAFT_REVIEW_STAGE_MATERIALS:
            raise _material_error(
                "確認段階",
                Check.MISTAKE.explain(f"{'・'.join(WI_DRAFT_REVIEW_STAGE_MATERIALS)}のどれかを指定する。省略時は本文"),
            )
        name = WI_DRAFT_REVIEW_STAGE_MATERIALS[stage]
        if not params.get(name):
            raise _material_error(name, Check.MISTAKE.explain(f"{stage}段階で必要"))
        for material in (name, "要求原本", "調査原本", "ユーザー向け部分", "dry-run出力"):
            if material not in params:
                continue
            path = pathlib.Path(params[material])
            if not path.is_absolute() or not path.is_file():
                raise _material_error(material, Check.MISTAKE.explain("実在するファイルの絶対パスが必要"))
            _material_paths(material, params[material])
        return
    if role == "exec-review":
        _check_exec_review_materials(params)
        return
    if role == "reader-fit-review":
        _check_reader_materials(params)
        return
    required_files = {
        "external-write-review": ("文面ファイル",),
        "bulk-replace-review": ("差分ファイル",),
        "ui-ux-review": ("ユーザー像",),
    }
    for name in required_files.get(role, ()):
        _material_paths(name, params[name])
    if role == "external-write-review":
        evidence = params["根拠の所在"].strip()
        if evidence.startswith(("/", "`/", "[")) or pathlib.PureWindowsPath(evidence).is_absolute():
            _material_paths("根拠の所在", evidence, allow_identifiers=True)


def _lane_input_error(name: str, reason: str) -> LaunchInputError:
    return LaunchInputError(
        f"レーン担当の入力が不成立です: {name}: {reason}。委譲先は起動していない。",
        next_action=(
            "`atk lane create`の出力（record_path、base_branch、lane）と所有登録を確かめ、同じ入力で`start`を再発行する"
        ),
    )


def _check_lane_launch_worktree(launch_cwd: str, record: Mapping[str, object]) -> None:
    registered_worktree = record.get("worktree")
    cwd = pathlib.Path(launch_cwd)
    if (
        not isinstance(registered_worktree, str)
        or not pathlib.Path(registered_worktree).is_absolute()
        or not cwd.is_absolute()
        or cwd.resolve() != pathlib.Path(registered_worktree).resolve()
    ):
        raise _lane_input_error("cwd", Check.OWNER.explain("起動先が所有登録のレーンworktreeと一致しない"))
    if "common_dir" in record:
        if record.get("ready") is not True:
            raise _lane_input_error("cwd", Check.OWNER.explain("起動先の所有登録が準備済みではない"))
        try:
            actual = lane_records.worktrees(cwd).get(str(cwd.resolve()))
            matches = bool(actual) and actual == record.get("branch") and lane_records.common(cwd) == record["common_dir"]
        except (OSError, ValueError) as error:
            raise _lane_input_error("cwd", str(error)) from error
        if not matches:
            raise _lane_input_error("cwd", Check.OWNER.explain("起動先のGit共通ディレクトリ・専用branchが所有登録と一致しない"))


def check_lane_owner_inputs(params: Mapping[str, str], *, launch_cwd: str | None = None) -> Mapping[str, str]:
    record = None
    if "所有登録" in params:
        path = pathlib.Path(params["所有登録"])
        try:
            record = json.loads(path.read_text(encoding="utf-8")) if path.is_absolute() else None
        except OSError, UnicodeError, json.JSONDecodeError:
            record = None
        if not isinstance(record, dict):
            raise _lane_input_error(
                "所有登録", Check.OWNER.explain(f"`atk lane create`の所有登録ファイルを絶対パスで読めない: {path}")
            )
        if launch_cwd is not None:
            _check_lane_launch_worktree(launch_cwd, record)
        for name, key in (("レーン識別子", "lane"), ("統合先branch", "base_branch")):
            if name in params and params[name] != record.get(key):
                raise _lane_input_error(
                    name, Check.OWNER.explain(f"所有登録の`{key}`（{record.get(key)}）と一致しない: {params[name]}")
                )
    if "統合先worktree" in params:
        target = pathlib.Path(params["統合先worktree"])
        if not target.is_absolute() or not target.is_dir():
            raise _lane_input_error(
                "統合先worktree", Check.MISTAKE.explain(f"実在するディレクトリの絶対パスではない: {target}")
            )
        if record is not None and "common_dir" in record:
            try:
                registered = lane_records.worktrees(target).get(str(target.resolve()))
                matches = registered == record.get("base_branch") and lane_records.common(target) == record["common_dir"]
            except (OSError, ValueError) as error:
                raise _lane_input_error("統合先worktree", str(error)) from error
            if not matches:
                raise _lane_input_error(
                    "統合先worktree", Check.OWNER.explain("所有登録のGit共通ディレクトリ・統合先branchと一致しない")
                )
    return params


def prepare_lane_owner_inputs(
    document: pathlib.Path, params: Mapping[str, str], *, launch_cwd: str | None = None
) -> Mapping[str, str]:
    role = params.get("担当種別")
    if document.name == "exec.subagent.md" and (role == "レーン担当" or (role == "レビュー修正担当" and "所有登録" in params)):
        return check_lane_owner_inputs(params, launch_cwd=launch_cwd)
    return params


def full_review_head(value: str, cwd: str | None, *, undelivered: str) -> str:
    value = value.strip()
    next_action = f"対象の作業ツリーで`git rev-parse {value or '<対象HEAD>'}`を実行し、`対象HEAD`へ完全OIDを渡して再発行する"
    result = git_command.run(
        ["rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"],
        cwd=cwd or None,
        capture_output=True,
        text=True,
        timeout=PREFLIGHT_TIMEOUT,
        check=False,
    )
    if not value or result.returncode != 0:
        raise LaunchInputError(
            f"`対象HEAD`を一意なcommitの完全OIDへ解決できない: {value}: {result.stderr.strip()}。{undelivered}",
            next_action=next_action,
        )
    return result.stdout.strip()


def prepare_exec_review_head(document: pathlib.Path, params: Mapping[str, str], cwd: str | None) -> Mapping[str, str]:
    if document.name != "exec-review.subagent.md" or not params.get("対象HEAD", "").strip():
        return params
    return {**params, "対象HEAD": full_review_head(params["対象HEAD"], cwd, undelivered="委譲先は起動していない。")}


_REVIEW_BASES = ("計画", "CI記録", "WI")
_REVIEW_BASIS_SEPARATOR = re.compile(r"[、,，､]")
_REVIEW_WI_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
_REVIEW_WI_SEPARATOR = re.compile(r"\s*[,、，､;；]\s*|\s+")
_REVIEW_WI_TARGET = "対象WI:"

_REVIEW_BASIS_INPUTS: dict[str, tuple[str, ...]] = {
    "計画": ("計画",),
    "CI記録": ("CI記録", "修正系列の開始時のHEAD", "原因commitOID", "review_contract"),
    "WI": ("WI記録", "開始時のHEAD"),
}


def _review_basis_error(reason: str) -> LaunchInputError:
    return LaunchInputError(
        f"exec-reviewの起動入力が不成立です: {reason}。委譲先は起動していない。",
        next_action=(
            "`レビュー基準`には`計画`・`CI記録`・`WI`の基準名だけを読点（`、`または`,`）で区切って書き、"
            "資料は基準ごとの別入力へ渡して`start`を再発行する。"
            "`計画`は`計画`に処理対象WI一覧の絶対パス、`CI記録`は`CI記録`・`修正系列の開始時のHEAD`・`原因commitOID`・`review_contract`、"
            "`計画`を含まない`WI`は`WI記録`・`開始時のHEAD`を渡す"
            "（例: `レビュー基準: 計画`と`計画: /abs/plan.md`）。"
            "計画・WI・CI記録の無い作業は`レビュー基準: WI`・`WI記録: 記録なし`・`開始時のHEAD`・`review_contract`を渡す。"
            "入力の定義は`skills/delegate/roles/exec-review.subagent.md`「入力」にある"
        ),
    )


def _check_review_bases(params: Mapping[str, str]) -> None:
    value = params.get("レビュー基準", "").strip()
    items = [item.strip() for item in _REVIEW_BASIS_SEPARATOR.split(value)]
    unknown = [item for item in items if item not in _REVIEW_BASES]
    if not value or unknown:
        shown = "、".join(f"`{item}`" for item in unknown) or "空の値"
        raise _review_basis_error(f"`レビュー基準`に基準名以外の値があります: {shown}")
    if len(set(items)) != len(items):
        raise _review_basis_error("`レビュー基準`に同じ基準名が重複しています")
    for basis in items:
        if basis == "WI" and "計画" in items:
            continue
        missing = [name for name in _REVIEW_BASIS_INPUTS[basis] if not params.get(name, "").strip()]
        if missing:
            names = "、".join(f"`{name}`" for name in missing)
            raise _review_basis_error(f"`レビュー基準`の`{basis}`に必要な入力がありません: {names}")
    if "計画" in items:
        _material_paths("計画", params["計画"])


def _review_wi_record_error(reason: str) -> LaunchInputError:
    return LaunchInputError(
        f"exec-reviewの起動入力が不成立です: `WI記録`: {reason}。委譲先は起動していない。",
        next_action=(
            "`WI記録`の値または絶対パスで渡すUTF-8の記録に、対象のWIファイル名だけを書く。"
            "複数の名前は読点か空白で区切る。説明を併記する場合は行頭に `対象WI:` を置いた1行に"
            "対象のファイル名だけを書き、説明は別の行に置いて `start` を再発行する"
        ),
    )


def _review_wi_record_names(record: str, *, allow_notes: bool) -> set[str]:
    value = record.strip()
    path = pathlib.Path(value)
    if "\n" not in value and "\r" not in value and path.is_absolute():
        if not path.is_file():
            raise _review_wi_record_error(f"通常ファイルを参照できない: {path}")
        try:
            record = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise _review_wi_record_error(f"記録ファイルをUTF-8で読めない: {path}: {error}") from error
    if record.strip() == "記録なし":
        return set()
    targets = [
        line.removeprefix(_REVIEW_WI_TARGET).strip() for line in record.splitlines() if line.startswith(_REVIEW_WI_TARGET)
    ]
    if len(targets) > 1:
        raise _review_wi_record_error(Check.MISTAKE.explain("`対象WI:` の行が重複している"))
    if targets and not targets[0]:
        raise _review_wi_record_error(Check.MISTAKE.explain("`対象WI:` の行が空"))
    names = _REVIEW_WI_SEPARATOR.split(targets[0] if targets else record.strip())
    if any(_REVIEW_WI_NAME.fullmatch(name) is None for name in names):
        if allow_notes and not targets:
            return set()
        raise _review_wi_record_error(Check.MISTAKE.explain("`対象WI:` の行または記録全体がWIファイル名だけの列挙ではない"))
    return set(names)


def exec_review_wi_names(params: Mapping[str, str]) -> set[str]:
    """起動前の検査と返却の検査が共有する、実行レビューの対象WIの集合を返す。  pyfltr: allow-comment

    `WI記録`が計画の関連WIを1件以上名指しするときは部分統合とみなし、計画からは名指ししたWIだけを対象にする。
    `WI記録`の計画にないWIは、計画と併用しても対象へ加える。
    `レビュー基準`が`計画`だけでも、渡された`WI記録`を読む（無視すると部分統合の指定が黙って失われる）。
    その時、対象を明示しない説明だけの記録は名指しなしとして扱い、計画の全件を対象にする。
    """
    basis = params.get("レビュー基準")
    bases = _REVIEW_BASES if basis is None else tuple(item.strip() for item in _REVIEW_BASIS_SEPARATOR.split(basis))
    planned: set[str] = set()
    if "計画" in bases and (plan := params.get("計画")):
        for path in _material_paths("計画", plan):
            planned.update(related_wis.plan_related_wis(path.read_text(encoding="utf-8"), path))
    recorded: set[str] = set()
    if ("計画" in bases or "WI" in bases) and (record := params.get("WI記録")):
        recorded = _review_wi_record_names(record, allow_notes="WI" not in bases)
    if planned & recorded:
        return recorded
    return planned | recorded


def exec_review_originals(params: Mapping[str, str]) -> dict[str, tuple[pathlib.Path, str]]:
    names = exec_review_wi_names(params)
    if original := params.get("評価用WI原本"):
        try:
            if not pathlib.Path(original).is_absolute() or "\n" in original:
                raise ValueError(Check.MISTAKE.explain("一覧ファイル1件の絶対パスが必要"))
            originals = _material_paths("評価用WI原本", original)
            return review_contract.read_wi_originals(originals[0], names)
        except ValueError as error:
            raise _material_error("評価用WI原本", Check.MISTAKE.explain(str(error))) from error
    else:
        if not names:
            return {}
        selected, missing = wi_entries.read_named_entries(
            private_notes.default_private_notes(storage_locations.home()),
            [(name, name) for name in sorted(names)],
            target_repo=None,
        )
        if missing:
            raise _material_error("WI記録", f"AWI本文を取得できません: {', '.join(missing)}")
        return {path.name: (path, text) for path, _repo, text, _state, _kind in selected}


def _check_exec_review_materials(params: Mapping[str, str]) -> None:
    _check_review_bases(params)
    inputs = exec_review_originals(params)
    texts = {name: text for name, (_path, text) in inputs.items()}
    try:
        required = review_contract.condition_requirements(texts)
    except ValueError as error:
        raise _material_error("WI記録", Check.MISTAKE.explain(f"AWI本文の項目番号を数えられない: {error}")) from error
    value = params.get("review_contract", "")
    needs_table = bool(required) and (
        pathlib.Path(value).is_absolute() or any(reflections is not None for _, reflections in required.values())
    )
    reference = "skills/exec-review-conditions/references/review-contract.md「記録する行と要求単位」"

    if needs_table and (not value or "\n" in value or not pathlib.Path(value).is_absolute()):
        raise _material_error(
            "review_contract",
            Check.MISTAKE.explain(
                f"{', '.join(required)}: 条件表の実在するファイルの絶対パスが必要。条件表の書式: {reference}"
            ),
        )
    if value:
        try:
            contract = review_contract.contract_text(value)
            review_contract.clause_numbers(contract)
            if needs_table:
                review_contract.validate(
                    contract,
                    required,
                    originals=texts,
                    original_paths={name: path for name, (path, _text) in inputs.items()},
                )
        except (OSError, ValueError) as error:
            detail = f"{', '.join(required)}: {error}。条件表の書式: {reference}" if needs_table else str(error)
            if isinstance(error, ValueError):
                detail = Check.MISTAKE.explain(detail)
            raise _material_error("review_contract", detail) from error


def _check_git_reader_materials(materials: dict[str, Any], current: list[pathlib.Path]) -> None:
    repository = materials["repository"]
    paths = materials["paths"]
    if not isinstance(repository, str) or not pathlib.Path(repository).is_absolute():
        raise _material_error("比較資料", Check.MISTAKE.explain("repositoryにGit作業ツリーの絶対パスが必要"))
    if (
        not isinstance(paths, list)
        or not paths
        or any(
            not isinstance(path, str) or pathlib.Path(path).is_absolute() or ".." in pathlib.Path(path).parts for path in paths
        )
    ):
        raise _material_error("比較資料", Check.MISTAKE.explain("pathsに空でないリポジトリ相対パス配列が必要"))
    if len(paths) != len(current) or {pathlib.Path(repository) / path for path in paths} != set(current):
        raise _material_error("比較資料", Check.MISTAKE.explain("pathsが成果物の集合と一致しない"))
    # 計画別の判定範囲は、委譲元が`git diff`などで保存した差分ファイルをパスごとに任意で受け取る。
    # 探索担当は読み取り専用のため、契約から帰属を計算させず、保存済みの差分で走査範囲を1通りに決める。
    scopes = materials.get("判定範囲差分", {})
    if not isinstance(scopes, dict) or set(scopes) - set(paths) or any(not isinstance(value, str) for value in scopes.values()):
        raise _material_error(
            "比較資料",
            Check.MISTAKE.explain("判定範囲差分にはpathsのリポジトリ相対パスから保存ファイルの絶対パスへのオブジェクトが必要"),
        )
    for path, scope in scopes.items():
        scope_paths = _material_paths("判定範囲差分", scope)
        if len(scope_paths) != 1:
            raise _material_error("判定範囲差分", Check.MISTAKE.explain("成果物ごとに1件の差分ファイルが必要"))
        if error := _patch_target_error(scope_paths[0].read_text(encoding="utf-8"), pathlib.Path(repository) / path):
            raise _material_error("判定範囲差分", Check.MISTAKE.explain(error))
    for key in ("base", "head"):
        revision = materials[key]
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{7,40}", revision):
            raise _material_error("比較資料", Check.MISTAKE.explain(f"{key}にcommitの一意なOIDが必要"))
        checked = git_command.run(
            ["rev-parse", "--verify", f"{revision}^{{commit}}"],
            cwd=repository,
            capture_output=True,
            text=True,
            timeout=PREFLIGHT_TIMEOUT,
            check=False,
        )
        if checked.returncode != 0:
            raise _material_error("比較資料", Check.MISTAKE.explain(f"{key}のcommitを参照できない: {revision}"))
    for path in paths:
        shown = git_command.run(
            ["show", f"{materials['head']}:{path}"],
            cwd=repository,
            capture_output=True,
            timeout=PREFLIGHT_TIMEOUT,
            check=False,
        )
        if shown.returncode != 0 or shown.stdout != (pathlib.Path(repository) / path).read_bytes():
            raise _material_error("比較資料", Check.MISTAKE.explain(f"現行本文が指定のheadの内容と一致しない: {path}"))


READER_FIT_TARGETS_FORM = "reader-fitの`成果物`は、実在するファイルの絶対パス1件か、重複の無いその空でないJSON配列で渡す"


def reader_fit_targets(value: str) -> list[str]:
    """reader-fitの`成果物`入力を対象の一覧へ解釈する。不正なら理由を`ValueError`で返す。 pyfltr: allow-comment"""
    text = value.strip()
    try:
        targets = json.loads(text) if text.startswith("[") else [text]
    except json.JSONDecodeError as error:
        raise ValueError(Check.MISTAKE.explain(f"reader-fitの入力成果物のJSONを読めません: {error}")) from error
    if not isinstance(targets, list) or not targets or any(not isinstance(path, str) or not path for path in targets):
        raise ValueError(Check.MISTAKE.explain("reader-fitの入力成果物が空でないパス配列ではありません"))
    if len(set(targets)) != len(targets):
        raise ValueError(Check.MISTAKE.explain("reader-fitの入力成果物に重複があります"))
    return targets
