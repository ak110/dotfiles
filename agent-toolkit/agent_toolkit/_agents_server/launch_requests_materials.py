from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import review_head_check
from agent_toolkit._agents_server.launch_requests_preflight import PREFLIGHT_TIMEOUT
from agent_toolkit._atk import lane_records
from agent_toolkit._common import renamed_fields, task_documents
from agent_toolkit._common.next_action import ActionableError, LaunchInputError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import related_wis, wi_originals
lazy from agent_toolkit._atk import managed_temp


def _sentence(reason: str) -> str:
    return reason if reason.endswith("。") else f"{reason}。"


def _material_error(name: str, reason: str, *, next_action: str | None = None) -> LaunchInputError:
    return LaunchInputError(
        f"入力が不成立です: {name}: {_sentence(reason)}委譲先へは配送していない。",
        next_action=next_action or f"`{name}`へ、UTF-8で読める実在のファイルの絶対パスを渡して再発行する",
    )


_PATH_START = r"(?:(?<![!-~])|(?<=[\"'`(<\[=:,;|]))"
_PATH_TOKEN = re.compile(rf"`(/[^`\n]+)`|{_PATH_START}(/[^\s`\"'（）()「」、。，,；;]+)")
_PROSE = re.compile(r"[`（）「」、。，；;]|\s/")
_NAME_REST = re.compile(r"\s*[^\s/`]+\.[A-Za-z][A-Za-z0-9]*")
_BRACKETED_NAME_REST = re.compile(r"[(（\[][^\s/`()（）\[\]]*[)）\]]\.[A-Za-z][A-Za-z0-9]*")
_ATTACHED_NAME_REST = re.compile(r"[^\W\d_][^\s/`、。，；：,;:（(]*\.[A-Za-z]")
_TRAILING_PUNCTUATION = re.compile(r"[.,:;!?)\]}>|*'\"]+")
_AFTER_NAME = frozenset("`:#,;!?()[]{}<>|*='\"")
_LISTED_AFTER_NAME = frozenset(":#、，,；;とや")
_PATH_PLACEHOLDER = re.compile(r"[*?<>{}\[\]$|…]")


def _decoded_strings(value: str) -> list[str]:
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


def _ends_name(path: pathlib.Path, rest: str) -> bool:
    if not rest or _TRAILING_PUNCTUATION.fullmatch(rest):
        return True
    if rest[0].isascii() and not rest[0].isspace() and rest[0] not in _AFTER_NAME:
        return False
    if _BRACKETED_NAME_REST.match(rest):
        return False
    if not path.suffix and not path.is_dir() and _ATTACHED_NAME_REST.match(rest):
        return False
    if not _NAME_REST.fullmatch(rest):
        return True
    if path.is_dir():
        return not rest[0].isascii() and rest[0].isalnum()
    return bool(path.suffix) and rest[0] in _LISTED_AFTER_NAME


def _existing_path(token: str, line: str) -> pathlib.Path:
    path = pathlib.Path(token)
    if token.endswith("/"):
        return path
    base = token.removesuffix(path.name)
    try:
        names = [entry.name for entry in path.parent.iterdir() if line.startswith(base + entry.name)]
    except OSError:
        return path
    if not names:
        return path
    longest = path.with_name(max(names, key=len))
    rest = line[len(base + longest.name) :]
    if _ends_name(longest, rest):
        return longest
    continued = _BRACKETED_NAME_REST.match(rest) or _NAME_REST.fullmatch(rest)
    return pathlib.Path(f"{base}{longest.name}{continued[0]}") if continued else path


def _shown_paths(value: str) -> list[pathlib.Path]:
    paths: list[pathlib.Path] = []
    for text in (line.strip() for string in _decoded_strings(value) for line in string.splitlines()):
        whole = pathlib.Path(text)
        if whole.is_absolute() and (whole.exists() or whole.drive):
            paths.append(whole)
        else:
            shown = [
                _existing_path(match[1], match[1]) if match[1] else _existing_path(match[2], text[match.start(2) :])
                for match in _PATH_TOKEN.finditer(text)
            ]
            cut = whole.is_absolute() and not _PROSE.search(text) and not any(p.exists() for p in shown)
            paths.extend([whole] if cut else shown)
    return list(dict.fromkeys(paths))


def check_shown_paths(name: str, value: str) -> list[pathlib.Path]:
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
    """担当は継続で渡された入力で前回の値を置き換えるため、比較元と対象コミットだけの値を送ると初回の影響先を失う。
    pyfltr: allow-comment(判断の理由)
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
    result = git_command.run(
        ["--literal-pathspecs", *args], cwd=cwd, capture_output=True, timeout=PREFLIGHT_TIMEOUT, check=False
    )
    return result.stdout if result.returncode == 0 else None


def _compared_commits(text: str, root: pathlib.Path) -> tuple[str, str] | None:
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


_ORIGINAL_FILE = "元のファイル"


def _git_materials(current: list[pathlib.Path], base: str, head: str, root: pathlib.Path) -> list[dict[str, str]] | None:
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
    for index, (path, (relative, bodies)) in enumerate(zip(current, contents, strict=True)):
        files = {_ORIGINAL_FILE: str(path)}
        for (field, body), kind in zip(bodies.items(), ("base", "head", "diff"), strict=True):
            target = directory / str(index) / kind / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            files[field] = str(target)
        saved.append(files)
    return saved


def previous_reader_targets(params: Mapping[str, str]) -> str:
    """前回の複製（`_git_materials`）は、その後の修正を含まない。 pyfltr: allow-comment(連動先)"""
    originals: dict[str, str] = {}
    with contextlib.suppress(json.JSONDecodeError, TypeError, KeyError):
        originals = {row["現行本文"]: row[_ORIGINAL_FILE] for row in json.loads(params.get("比較資料", ""))}
    return json.dumps([originals.get(path, path) for path in reader_fit_targets(params["成果物"])], ensure_ascii=False)


def _check_reader_materials(params: Mapping[str, str]) -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    current = material_paths("成果物", params["成果物"])
    shown = check_shown_paths("比較資料", params.get("比較資料", ""))
    check_shown_paths("未解決事項", params.get("未解決事項", ""))
    return current, [path for path in shown if path.is_file()]


def prepare_reader_materials(params: Mapping[str, str], *, continuation: bool = False) -> Mapping[str, str]:
    current, shown = _check_reader_materials(params)
    targets = [str(path) for path in current]
    prepared = {**params, "成果物": targets[0] if len(targets) == 1 else json.dumps(targets, ensure_ascii=False)}
    comparison = params.get("比較資料", "").strip()
    if any(path not in current for path in shown):
        return prepared
    try:
        top = _git(current[0].parent, "rev-parse", "--show-toplevel")
        if top is None:
            return prepared
        root = pathlib.Path(os.fsdecode(top).rstrip("\r\n")).resolve()
        if not all(path.resolve().is_relative_to(root) for path in current):
            return prepared
        commits = _compared_commits(comparison or params.get("修正範囲", ""), root)
        if commits is None:
            return prepared
        saved = _git_materials(current, *commits, root)
    except OSError, subprocess.SubprocessError, managed_temp.ManagedTempError:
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
                "変更画面",
                str(error),
                next_action=for_error(error, known="`変更画面`へ、画面を出す操作か通知の種類を1つ以上書いて再発行する"),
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
    elif role == "uwi-question-review":
        # 新しい質問でも、先のユーザーの要求があれば`過去の要求`だけを渡す。 pyfltr: allow-comment(連動先)
        if params.get("スレッド全文", "").strip() and not params.get("過去の要求", "").strip():
            raise _material_error(
                "過去の要求",
                Check.MISTAKE.explain("`スレッド全文`だけが渡された。返信と聞き直しの判定には両方が要る"),
                next_action="`--param スレッド全文=<所在>`と`--param 過去の要求=<所在>`を両方添えて再発行する",
            )
    elif role == "exec-review":
        _check_exec_review_materials(params)
    elif role == "reader-fit-review":
        _check_reader_materials(params)
    elif role == "external-write-review":
        material_paths("文面ファイル", params["文面ファイル"])
        check_shown_paths("根拠の所在", params["根拠の所在"])
    elif role == "bulk-replace-review":
        material_paths("差分ファイル", params["差分ファイル"])


def _lane_input_error(name: str, reason: str, *, fix: str) -> LaunchInputError:
    return LaunchInputError(
        f"レーン担当の入力が不成立です: {name}: {_sentence(reason)}委譲先は起動していない。",
        next_action=f"{fix}、`atk agents start`を再実行する",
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
        raise _lane_input_error(
            "cwd",
            Check.MISTAKE.explain(f"起動先が所有登録のレーンworktreeと一致しない: {launch_cwd}"),
            fix=f"`cwd`（`atk agents start`では`-C`）へ{registered_worktree}を渡すか、"
            "`所有登録`へ起動先のレーンの`record_path`を渡して",
        )
    if "common_dir" in record:
        if record.get("ready") is not True:
            raise _lane_input_error(
                "cwd",
                Check.OWNER.explain("起動先の所有登録が準備済みではない"),
                fix="レーンを作った時と同じ引数で`atk lane create`を実行し、出力の`ready`が`true`になってから",
            )
        try:
            actual = lane_records.worktrees(cwd).get(str(cwd.resolve()))
            matches = bool(actual) and actual == record.get("branch") and lane_records.common(cwd) == record["common_dir"]
        except (OSError, ValueError) as error:
            raise _lane_input_error("cwd", str(error), fix="起動先でGitが応答することを確かめて") from error
        if not matches:
            raise _lane_input_error(
                "cwd",
                Check.OWNER.explain("起動先のGit共通ディレクトリ・専用ブランチが所有登録と一致しない"),
                fix=f"起動先のブランチを所有登録の`branch`（{record.get('branch')}）に合わせるか、"
                "`所有登録`へ起動先のレーンの`record_path`を渡して",
            )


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
                "所有登録",
                Check.MISTAKE.explain(f"`atk lane create`の所有登録ファイルを絶対パスで読めない: {path}"),
                fix="`所有登録`へ、`atk lane create`か`atk lane delete --list`の出力の`record_path`を渡して",
            )
        if launch_cwd is not None:
            _check_lane_launch_worktree(launch_cwd, record)
        other_record = "別のレーンを始めるなら`所有登録`へそのレーンの`record_path`を渡して"
        if (lane := params.get("レーン識別子")) is not None:
            if not lane_records.is_named(record, lane):
                names = "か".join(dict.fromkeys(f"`{name}`" for key in ("display_lane", "lane") if (name := record.get(key))))
                raise _lane_input_error(
                    "レーン識別子",
                    Check.MISTAKE.explain(f"所有登録のレーン（{names}）と一致しない: {lane}"),
                    fix=f"`レーン識別子`へ{names}を渡すか、{other_record}",
                )
            params = {**params, "レーン識別子": str(record["lane"])}
        if "統合先branch" in params and params["統合先branch"] != (base := record.get("base_branch")):
            raise _lane_input_error(
                "統合先branch",
                Check.MISTAKE.explain(f"所有登録の`base_branch`（{base}）と一致しない: {params['統合先branch']}"),
                fix=f"`統合先branch`へ`{base}`を渡すか、{other_record}",
            )
    if "統合先worktree" in params:
        integration = "`統合先worktree`へ、レーンと同じリポジトリで統合先ブランチを開いている作業ツリーの絶対パスを渡して"
        target = pathlib.Path(params["統合先worktree"])
        if not target.is_absolute() or not target.is_dir():
            raise _lane_input_error(
                "統合先worktree",
                Check.MISTAKE.explain(f"実在するディレクトリの絶対パスではない: {target}"),
                fix=integration,
            )
        if record is not None and "common_dir" in record:
            try:
                registered = lane_records.worktrees(target).get(str(target.resolve()))
                matches = registered == record.get("base_branch") and lane_records.common(target) == record["common_dir"]
            except (OSError, ValueError) as error:
                raise _lane_input_error("統合先worktree", str(error), fix=integration) from error
            if not matches:
                raise _lane_input_error(
                    "統合先worktree",
                    Check.MISTAKE.explain(
                        f"所有登録のGit共通ディレクトリ・統合先ブランチと一致しない: {target}"
                        f"（統合先ブランチ: {record.get('base_branch')}）"
                    ),
                    fix=integration,
                )
    return params


def prepare_lane_owner_inputs(
    document: pathlib.Path, params: Mapping[str, str], *, launch_cwd: str | None = None
) -> Mapping[str, str]:
    role = params.get("担当種別")
    if document.name == "exec.subagent.md" and (role == "レーン担当" or (role == "レビュー修正担当" and "所有登録" in params)):
        return check_lane_owner_inputs(params, launch_cwd=launch_cwd)
    if document.name == "exec.subagent.md" and "所有登録" in params:
        return check_lane_owner_inputs(params)
    return params


def full_review_head(value: str, cwd: str | None, *, undelivered: str) -> str:
    value = value.strip()
    next_action = f"対象の作業ツリーで`git rev-parse {value or '<対象HEAD>'}`を実行し、`対象HEAD`へ完全OIDを渡して再発行する"
    if not value:
        raise LaunchInputError(Check.MISTAKE.explain(f"`対象HEAD`が空です。{undelivered}"), next_action=next_action)
    try:
        result = git_command.run(
            ["rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"],
            cwd=cwd or None,
            capture_output=True,
            text=True,
            timeout=PREFLIGHT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ActionableError(
            f"`対象HEAD`を解決するGitを実行できない: {value}: {error}。{undelivered}",
            next_action=f"作業ディレクトリ（{cwd or 'カレントディレクトリ'}）の実在とGitの応答を確かめる。{next_action}",
        ) from error
    if result.returncode != 0:
        raise LaunchInputError(
            f"`対象HEAD`を一意なコミットの完全OIDへ解決できない: {value}: {result.stderr.strip()}。{undelivered}",
            next_action=next_action,
        )
    head = result.stdout.strip()
    review_head_check.require_ready(head, cwd, undelivered=undelivered)
    return head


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
        f"exec-reviewの起動入力が不成立です: {_sentence(reason)}委譲先は起動していない。",
        next_action=(
            "`レビュー基準`には`計画`・`CI記録`・`WI`の基準名だけを読点（`、`または`,`）で区切って書き、"
            "資料は基準ごとの別入力へ渡して`atk agents start`を再発行する。"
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
        f"exec-reviewの起動入力が不成立です: `WI記録`: {_sentence(reason)}委譲先は起動していない。",
        next_action="`WI記録`へ、対象のWIのファイル名を書いて`atk agents start`を再発行する。"
        "対象のWIがなければ`記録なし`と書く",
    )


def _review_wi_record_names(record: str, *, planned: bool) -> set[str]:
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


def _check_exec_review_materials(params: Mapping[str, str]) -> None:
    _check_review_bases(params)
    names = exec_review_wi_names(params)
    if not (original := renamed_fields.value(params, renamed_fields.EVALUATION_WIS)):
        return
    try:
        if not pathlib.Path(original).is_absolute() or "\n" in original:
            raise ValueError(Check.MISTAKE.explain("一覧ファイル1件の絶対パスが必要"))
        wi_originals.check_wi_originals(material_paths(renamed_fields.EVALUATION_WIS, original)[0], names)
    except ValueError as error:
        raise _material_error(renamed_fields.EVALUATION_WIS, Check.MISTAKE.explain(str(error))) from error


def reader_fit_targets(value: str) -> list[str]:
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
