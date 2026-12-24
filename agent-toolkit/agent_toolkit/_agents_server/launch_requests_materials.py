from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server.launch_requests_preflight import PREFLIGHT_TIMEOUT
from agent_toolkit._agents_server.session_errors import LaunchInputError
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._common import private_notes, renamed_fields, storage_locations, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import related_wis, review_contract
lazy from agent_toolkit._atk import managed_temp


def _material_error(name: str, reason: str, *, next_action: str | None = None) -> LaunchInputError:
    return LaunchInputError(
        f"入力が不成立です: {name}: {reason}。委譲先へは配送していない。",
        next_action=next_action or f"`{name}`へ、UTF-8で読める実在のファイルの絶対パスを渡して再発行する",
    )


# 相対パスの途中から読まないよう、行頭、空白、日本語、引用符・開き括弧・区切りの直後だけから読む。  # pyfltr: allow-comment
_PATH_START = r"(?:(?<![!-~])|(?<=[\"'`(<\[=:,;|]))"
_PATH_TOKEN = re.compile(rf"`(/[^`\n]+)`|{_PATH_START}(/[^\s`\"'（）()「」、。，,；;]+)")
_PROSE = re.compile(r"[`（）「」、。，；;]|\s/")
_PATH_PLACEHOLDER = re.compile(r"[*?<>{}\[\]$|…]")


def _decoded_strings(value: str) -> list[str]:
    """値がJSONなら中の文字列を全部、JSONでなければ値そのものを返す。  pyfltr: allow-comment"""
    text = value.strip()
    try:
        decoded = json.loads(text) if text.startswith(("[", "{", '"')) else text
    except json.JSONDecodeError:
        decoded = text
    pending: list[Any] = [decoded]
    strings: list[str] = []
    while pending:
        item = pending.pop(0)
        if isinstance(item, str):
            strings.append(item.strip())
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return strings


def _existing_path(token: str, text: str) -> pathlib.Path:
    """文の中の語が指す実在のパスを返す。見つからなければ語をそのままパスにして返す。  pyfltr: allow-comment

    文では、パスの直後に助詞・行番号・節の名前が続き、名前に空白も入る。語の区切りだけでは名前の終わりが決まらない。
    """
    path = pathlib.Path(token)
    if path.exists():
        return path
    name = path.name
    for end in range(len(name) - 1, 0, -1):
        if not re.match(r"[A-Za-z0-9_\-]", name[end]) and (shorter := path.with_name(name[:end])).exists():
            return shorter
    with contextlib.suppress(OSError):
        for sibling in path.parent.iterdir():
            if sibling.name.startswith(name + " ") and str(sibling) in text:
                return sibling
    return path


def _shown_paths(value: str) -> list[pathlib.Path]:
    """値が示す絶対パスを、書き方（パスだけ、文の中、JSON）によらず取り出す。  pyfltr: allow-comment"""
    paths: list[pathlib.Path] = []
    for text in (line.strip() for string in _decoded_strings(value) for line in string.splitlines()):
        whole = pathlib.Path(text)
        if whole.is_absolute() and (whole.exists() or whole.drive):
            paths.append(whole)
        else:
            shown = [_existing_path(quoted or bare, text) for quoted, bare in _PATH_TOKEN.findall(text)]
            # 空白を含むパスだけの行は、途中で切らずに示す。  pyfltr: allow-comment
            cut = whole.is_absolute() and not _PROSE.search(text) and not any(p.exists() for p in shown)
            paths.extend([whole] if cut else shown)
    return list(dict.fromkeys(paths))


def check_shown_paths(name: str, value: str) -> list[pathlib.Path]:
    """値が示すファイルのうち実在しないものを断り、実在するパスを返す。  pyfltr: allow-comment

    書き方は担当が読めばよいため問わない。URLのパスや画面の経路のように、このホストの場所を指さない`/`始まりの語と、
    `*`などの代用の記号を含む語は、パスとして扱わない。
    """
    found: list[pathlib.Path] = []
    missing: list[str] = []
    for path in _shown_paths(value):
        if path.exists():
            found.append(path)
        elif (
            path.is_absolute()
            and len(path.parts) > 2
            and not _PATH_PLACEHOLDER.search(str(path))
            and (path.drive or pathlib.Path(*path.parts[:2]).is_dir())
        ):
            missing.append(str(path))
    if missing:
        raise _material_error(name, Check.MISTAKE.explain(f"示したファイルを参照できない: {'、'.join(missing)}"))
    return found


def material_paths(name: str, value: str) -> list[pathlib.Path]:
    """コードか担当が必ず開くファイルを、1件以上のUTF-8の通常ファイルとして返す。  pyfltr: allow-comment"""
    paths = _shown_paths(value)
    if not paths:
        raise _material_error(name, Check.MISTAKE.explain("保存ファイルの絶対パスが無い"))
    errors: list[str] = []
    for path in paths:
        if not path.is_absolute() or not path.is_file():
            errors.append(f"通常ファイルを参照できない: {path}")
            continue
        try:
            path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            errors.append(f"UTF-8で読めない: {path}: {error}")
    if errors:
        raise _material_error(name, Check.MISTAKE.explain("\n".join(errors)))
    return paths


CARRIED_SCOPE = "前回の修正範囲の影響先を引き継ぐ"


def _scope_text(params: Mapping[str, str], *, continuation: bool) -> str:
    """継続で`修正範囲`を省いたときは、担当が前回の影響先を捨てないよう引き継ぎを明示する。

    担当は継続で渡された入力で前回の値を置き換えるため、比較元と対象コミットだけの値を送ると初回の影響先を失う。
    pyfltr: allow-comment
    """
    if continuation and "修正範囲" not in params:
        return CARRIED_SCOPE
    return params.get("修正範囲", "")


_REVISION = r"((?<![A-Za-z0-9_/\-])(?:[0-9a-f]{7,64}|HEAD(?:[~^]\d*)*)(?![A-Za-z0-9_/\-]))"
_COMMIT_RANGE = re.compile(rf"{_REVISION}\.\.\.?{_REVISION}")
_LABEL_GAP = r"(?:HEAD|commit|[^A-Za-z0-9\n。]){0,12}"
_BASE_COMMIT = re.compile(rf"(?:比較元|変更前|開始時点|(?<![A-Za-z])base(?:_commit|_oid)?){_LABEL_GAP}{_REVISION}")
_HEAD_COMMIT = re.compile(rf"(?:対象|変更後|レビュー(?=HEAD)|(?<![A-Za-z])head(?:_commit|_oid)?){_LABEL_GAP}{_REVISION}")


def _git(cwd: pathlib.Path, *args: str) -> bytes | None:
    try:
        result = git_command.run(
            ["--literal-pathspecs", *args], cwd=cwd, capture_output=True, timeout=PREFLIGHT_TIMEOUT, check=False
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None


def _compared_commits(text: str, root: pathlib.Path) -> tuple[str, str] | None:
    """文章が比較元と対象の組として書いた2つのcommitを返す。1組に決まらなければ`None`とする。  pyfltr: allow-comment

    変更したcommitを並べただけの文章を範囲と読むと、先のcommitの変更が差分から抜ける。
    """
    pairs = set(_COMMIT_RANGE.findall(text))
    if not pairs:
        pairs = {(base, head) for base in _BASE_COMMIT.findall(text) for head in _HEAD_COMMIT.findall(text)}
    resolved: set[tuple[str, ...]] = set()
    for pair in pairs:
        commits = [_git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{token}^{{commit}}") for token in pair]
        if None in commits:
            return None
        resolved.add(tuple(commit.decode().strip() for commit in commits if commit))
    if len(resolved) != 1:
        return None
    base, head = resolved.pop()
    return (base, head) if base != head and _git(root, "merge-base", "--is-ancestor", base, head) is not None else None


def _git_materials(current: list[pathlib.Path], base: str, head: str, root: pathlib.Path) -> list[dict[str, str]] | None:
    """成果物ごとの比較元・差分・現行本文を保存する。作業ツリーの本文が対象commitと違えば作らない。  pyfltr: allow-comment"""
    contents: list[tuple[str, dict[str, bytes]]] = []
    for path in current:
        relative = path.resolve().relative_to(root).as_posix()
        after = _git(root, "show", f"{head}:{relative}")
        diff = _git(
            root,
            *("-c", "core.quotePath=false", "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--text"),
            *("--src-prefix=a/", "--dst-prefix=b/", base, head, "--", relative),
        )
        if after is None or diff is None or after != path.read_bytes():
            return None
        before = _git(root, "show", f"{base}:{relative}") or b""
        contents.append((relative, {"比較元本文": before, "現行本文": after, "今回差分": diff}))
    directory = managed_temp.create_managed_temp(managed_temp.READER_MATERIALS_PREFIX)
    saved: list[dict[str, str]] = []
    for index, (relative, bodies) in enumerate(contents):
        files: dict[str, str] = {}
        for (field, body), kind in zip(bodies.items(), ("base", "head", "diff"), strict=True):
            target = directory / str(index) / kind / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            files[field] = str(target)
        saved.append(files)
    return saved


def _check_reader_materials(params: Mapping[str, str]) -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    """reader-fit-reviewの成果物と、`比較資料`が示すファイルを返す。  pyfltr: allow-comment"""
    current = material_paths("成果物", params["成果物"])
    shown = check_shown_paths("比較資料", params.get("比較資料", ""))
    check_shown_paths("未解決事項", params.get("未解決事項", ""))
    return current, [path for path in shown if path.is_file()]


def prepare_reader_materials(params: Mapping[str, str], *, continuation: bool = False) -> Mapping[str, str]:
    """比べる2つのcommitが分かり、資料のファイルがなければ、比較元・差分・現行本文をGitから作る。  pyfltr: allow-comment

    作れない時は、渡された文章をそのまま担当へ渡す。足りない資料は担当が作業ツリーから取る。
    """
    current, shown = _check_reader_materials(params)
    targets = [str(path) for path in current]
    prepared = {**params, "成果物": targets[0] if len(targets) == 1 else json.dumps(targets, ensure_ascii=False)}
    comparison = params.get("比較資料", "").strip()
    if any(path not in current for path in shown):
        return prepared
    top = _git(current[0].parent, "rev-parse", "--show-toplevel")
    if top is None:
        return prepared
    root = pathlib.Path(os.fsdecode(top).rstrip("\r\n")).resolve()
    if not all(path.resolve().is_relative_to(root) for path in current):
        return prepared
    commits = _compared_commits(comparison or params.get("修正範囲", ""), root)
    if commits is None:
        return prepared
    try:
        saved = _git_materials(current, *commits, root)
    except OSError, managed_temp.ManagedTempError:
        return prepared
    if saved is None:
        return prepared
    scope = f"{_scope_text(params, continuation=continuation)}（比較元: {commits[0]}、対象コミット: {commits[1]}）"
    if comparison and not comparison.startswith("{"):
        scope += f"\n委譲元の比較資料: {comparison}"
    return {
        **prepared,
        "成果物": json.dumps([row["現行本文"] for row in saved], ensure_ascii=False),
        "比較資料": json.dumps(saved, ensure_ascii=False),
        "修正範囲": scope,
    }


def changed_screens(value: str) -> list[str]:
    """ui-ux-reviewの入力`変更画面`を、画面か通知の一覧として読む。  pyfltr: allow-comment

    JSONの配列か、全部の行が箇条書きか番号で始まる文章は1項目を1画面とし、ほかの文章は全体で1画面とする。
    """
    text = value.strip()
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError:
        lines = [line for line in text.splitlines() if line.strip()]
        items = [re.sub(r"^\s*(?:[-*+・]|\d+[.)）])\s+", "", line) for line in lines]
        screens = items if all(item != line for item, line in zip(items, lines, strict=True)) else [text]
    else:
        items = decoded if isinstance(decoded, list) else [decoded]
        screens = [item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in items]
    if not (screens := [screen.strip() for screen in screens if screen.strip()]):
        raise ValueError(Check.MISTAKE.explain("画面か通知が1つも書かれていない"))
    return screens


WI_DRAFT_REVIEW_STAGE_MATERIALS = {"方針": "方針", "本文": "原稿", "投入不要": "判定の記録"}


def _check_explore_materials(task_document: pathlib.Path, params: Mapping[str, str]) -> None:
    role = task_document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    if role == "ui-ux-review":
        try:
            changed_screens(params.get("変更画面", ""))
        except ValueError as error:
            raise _material_error(
                "変更画面", str(error), next_action="`変更画面`へ、画面を出す操作か通知の種類を1つ以上書いて再発行する"
            ) from error
        check_shown_paths("ユーザー像", params.get("ユーザー像", ""))
    elif role == "wi-draft-review":
        stage = params.get("確認段階", "本文").strip()
        stage = next((item for item in WI_DRAFT_REVIEW_STAGE_MATERIALS if stage.startswith(item)), stage)
        if stage not in WI_DRAFT_REVIEW_STAGE_MATERIALS:
            stages = "・".join(WI_DRAFT_REVIEW_STAGE_MATERIALS)
            raise _material_error(
                "確認段階",
                Check.MISTAKE.explain(f"{stages}のどれでもない: {stage}"),
                next_action=f"`確認段階`へ{stages}のどれかを渡して再発行する。省略時は本文",
            )
        name = WI_DRAFT_REVIEW_STAGE_MATERIALS[stage]
        if not params.get(name):
            raise _material_error(name, Check.MISTAKE.explain(f"{stage}段階で必要"))
        material_paths(name, params[name])
        for material in ("要求の全文", "調査の記録"):
            check_shown_paths(material, renamed_fields.value(params, material) or "")
        for material in ("ユーザー向け部分", "dry-run出力"):
            check_shown_paths(material, params.get(material, ""))
    elif role == "exec-review":
        _check_exec_review_materials(params)
    elif role == "reader-fit-review":
        _check_reader_materials(params)
    elif role == "external-write-review":
        material_paths("文面ファイル", params["文面ファイル"])
        check_shown_paths("根拠の所在", params["根拠の所在"])
    elif role == "bulk-replace-review":
        material_paths("差分ファイル", params["差分ファイル"])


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
_REVIEW_BASIS_SEPARATOR = re.compile(r"[、,，､・\s\[\]\"'`]+")
_REVIEW_WI_NAME = re.compile(r"(?<![0-9])[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
_REVIEW_WI_SEPARATOR = re.compile(r"\s*[,、，､;；]\s*|\s+")
_REVIEW_WI_TARGET = "対象WI:"

_REVIEW_BASIS_INPUTS: dict[str, tuple[str, ...]] = {
    "計画": ("計画",),
    "CI記録": ("CI記録", "修正系列の開始時のHEAD", "原因commitOID"),
    "WI": ("WI記録", "開始時のHEAD"),
}


def _review_bases(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in _REVIEW_BASIS_SEPARATOR.split(value) if item))


def _review_basis_error(reason: str) -> LaunchInputError:
    return LaunchInputError(
        f"exec-reviewの起動入力が不成立です: {reason}。委譲先は起動していない。",
        next_action=(
            "`レビュー基準`には`計画`・`CI記録`・`WI`の基準名だけを読点（`、`または`,`）で区切って書き、"
            "資料は基準ごとの別入力へ渡して`start`を再発行する。"
            "`計画`は`計画`に処理対象WI一覧の絶対パス、`CI記録`は`CI記録`・`修正系列の開始時のHEAD`・`原因commitOID`、"
            "`計画`を含まない`WI`は`WI記録`・`開始時のHEAD`を渡す"
            "（例: `レビュー基準: 計画`と`計画: /abs/plan.md`）。"
            "計画・WI・CI記録の無い作業は`レビュー基準: WI`・`WI記録: 記録なし`・`開始時のHEAD`を渡す。"
            "入力の定義は`agent-toolkit:delegate/roles/exec-review.parent.md`「入力」にある"
        ),
    )


def _check_review_bases(params: Mapping[str, str]) -> None:
    value = params.get("レビュー基準", "").strip()
    items = _review_bases(value)
    unknown = [item for item in items if item not in _REVIEW_BASES]
    if not value or unknown:
        shown = "、".join(f"`{item}`" for item in unknown) or "空の値"
        raise _review_basis_error(f"`レビュー基準`に基準名以外の値があります: {shown}")
    for basis in items:
        if basis == "WI" and "計画" in items:
            continue
        missing = [name for name in _REVIEW_BASIS_INPUTS[basis] if not params.get(name, "").strip()]
        if missing:
            names = "、".join(f"`{name}`" for name in missing)
            raise _review_basis_error(f"`レビュー基準`の`{basis}`に必要な入力がありません: {names}")
    if "計画" in items:
        material_paths("計画", params["計画"])


def _review_wi_record_error(reason: str) -> LaunchInputError:
    return LaunchInputError(
        f"exec-reviewの起動入力が不成立です: `WI記録`: {reason}。委譲先は起動していない。",
        next_action="`WI記録`へ、対象のWIのファイル名を書いて`start`を再発行する。対象のWIがなければ`記録なし`と書く",
    )


def _review_wi_record_names(record: str, *, planned: bool) -> set[str]:
    """`WI記録`が示す対象のWIを返す。  pyfltr: allow-comment

    計画があれば、対象を狭めるのは`対象WI:`の行か、名前だけの列挙に限る。説明の文に出た名前は、参考や除外のこともある。
    計画がなければ、説明の文に出た名前を全部対象にする。
    """
    value = record.strip()
    path = pathlib.Path(value)
    if "\n" not in value and path.is_absolute() and not _REVIEW_WI_NAME.search(value):
        if not path.is_file():
            raise _review_wi_record_error(f"通常ファイルを参照できない: {path}")
        try:
            record = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise _review_wi_record_error(f"記録ファイルをUTF-8で読めない: {path}: {error}") from error
    lines = [line.strip() for line in record.splitlines()]
    targets = "\n".join(line for line in lines if line.startswith(_REVIEW_WI_TARGET))
    if names := set(_REVIEW_WI_NAME.findall(targets)):
        return names
    items = [item for item in _REVIEW_WI_SEPARATOR.split(record.strip()) if item]
    only_names = all(_REVIEW_WI_NAME.fullmatch(pathlib.Path(item).name) for item in items)
    if planned and not only_names:
        return set()
    names = set(_REVIEW_WI_NAME.findall(record))
    if not names and not planned and not record.strip().startswith("記録なし"):
        raise _review_wi_record_error(Check.MISTAKE.explain("WIのファイル名が1つもない"))
    return names


def exec_review_wi_names(params: Mapping[str, str]) -> set[str]:
    """起動前の検査と返却の検査が共有する、実行レビューの対象WIの集合を返す。  pyfltr: allow-comment

    `WI記録`が計画の関連WIを1件以上名指しするときは部分統合とみなし、計画からは名指ししたWIだけを対象にする。
    `WI記録`の計画にないWIは、計画と併用しても対象へ加える。
    `レビュー基準`が`計画`だけでも、渡された`WI記録`を読む（無視すると部分統合の指定が黙って失われる）。
    計画の対象が決まる時、`対象WI:`の行も名前だけの列挙もない説明の記録は、計画の全件を対象にする。
    """
    basis = params.get("レビュー基準")
    bases = _REVIEW_BASES if basis is None else _review_bases(basis)
    planned: set[str] = set()
    if "計画" in bases and (plan := params.get("計画")):
        for path in material_paths("計画", plan):
            with contextlib.suppress(ActionableError):
                planned.update(related_wis.plan_related_wis(path.read_text(encoding="utf-8"), path))
    recorded: set[str] = set()
    if ("計画" in bases or "WI" in bases) and (record := params.get("WI記録")):
        recorded = _review_wi_record_names(record, planned=bool(planned) or "WI" not in bases)
    if planned & recorded:
        return recorded
    return planned | recorded


def exec_review_originals(params: Mapping[str, str]) -> dict[str, tuple[pathlib.Path, str]]:
    names = exec_review_wi_names(params)
    if original := renamed_fields.value(params, renamed_fields.EVALUATION_WIS):
        try:
            if not pathlib.Path(original).is_absolute() or "\n" in original:
                raise ValueError(Check.MISTAKE.explain("一覧ファイル1件の絶対パスが必要"))
            originals = material_paths(renamed_fields.EVALUATION_WIS, original)
            return review_contract.read_wi_originals(originals[0], names)
        except ValueError as error:
            raise _material_error(renamed_fields.EVALUATION_WIS, Check.MISTAKE.explain(str(error))) from error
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
    if renamed_fields.value(params, renamed_fields.EVALUATION_WIS) is not None:
        exec_review_originals(params)
    else:
        exec_review_wi_names(params)
    value = params.get("review_contract", "")
    if value:
        try:
            review_contract.contract_text(value)
        except (OSError, ValueError) as error:
            raise _material_error("review_contract", str(error)) from error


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
