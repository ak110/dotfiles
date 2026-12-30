import contextlib
import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import NamedTuple

from agent_toolkit._common import atomic_file, state_paths, wi_layout
lazy from agent_toolkit._atk.wi import constants, frontmatter, user_comment
lazy from agent_toolkit._common import markdown_headings
lazy from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
lazy from agent_toolkit._git import command, remote

_HEADING = "先行適用"
_MARKER = f"### {_HEADING}"
_HEADING_PATTERN = rf"###[[:blank:]]+{_HEADING}"
DELIVERY_ERROR = "`### 先行適用`の位置、節の数、または項目に誤りがあり、担当に配れない"
FORMAT_GUIDANCE = f"""`## ユーザーコメント`より前で、`## ユーザー発言の逐語引用`の外に次の節を1つだけ置いてください。
4項目の順は問いません。
{_MARKER}

- 対象: <target_repoかagent-toolkitかprocess-loop>
- 根拠: <1行>
- 指示: <1行>
- 解除: <1行>"""
_FIELD = re.compile(r"\s*(?:[-*+]\s+)?(?:\*\*)?(対象|根拠|指示|解除)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)")
_COMMON = "agent-toolkit"
_ORCHESTRATOR = "process-loop"
_USER_BASIS = "ユーザーの発話"
DIRECT_SOURCES = (None, "")
REPLY_SOURCES = (*DIRECT_SOURCES, "human", "user")
_PATH = re.compile(r"\d{4}/\d{2}/" + wi_layout.DATED_NAME.pattern)
_MATCH_ATTEMPTS = 3
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class Policy(NamedTuple):
    target: str
    basis: str
    rule: str
    release: str
    from_user: bool = False


def _policy(text: str) -> Policy | None:
    if _HEADING not in text:
        return None
    parsed = frontmatter.parse_frontmatter(text)
    if not parsed:
        return None
    meta, body = parsed
    if meta.get("type") != "awi" or meta.get("state") not in ("inbox", "processing"):
        return None
    repo = meta.get("target_repo")
    if not isinstance(repo, str) or not repo:
        return None
    policy = _selected(_sections(body)[0], repo)
    if policy is None:
        return None
    return policy._replace(
        from_user=policy.target in (_COMMON, _ORCHESTRATOR)
        and policy.basis.startswith(_USER_BASIS)
        and (
            meta.get("source") in (*DIRECT_SOURCES, "intervene")
            or user_comment.has_user_comment(text)
            or any(name == QUOTATION_HEADING for name, _lines in markdown_headings.h2_section_bodies(body))
        )
    )


def awaits_reply_check(meta: Mapping[str, object]) -> bool:
    return meta.get("source") in REPLY_SOURCES and not constants.is_detailed(meta)


def awaits_detail(meta: Mapping[str, object]) -> bool:
    return meta.get("source") in DIRECT_SOURCES and not constants.is_detailed(meta)


type _Sections = list[tuple[str, list[str]]]


def _sections(body: str) -> tuple[_Sections, _Sections]:
    text = frontmatter.normalize_newlines(body)
    lines = text.split("\n")
    starts = [
        (token.map[0], level, content.strip())
        for level in (1, 2, 3)
        for token, content in markdown_headings.top_level_atx_headings(text, level)
        if token.map
    ]
    starts.sort()
    candidates: _Sections = []
    misplaced: _Sections = []
    in_comments = False
    parent = ""
    for index, (start, level, content) in enumerate(starts):
        if level == 2 and content == user_comment.COMMENT_HEADING:
            in_comments = True
        if level < 3:
            parent = content
        elif content == _HEADING:
            found = misplaced if in_comments or parent == QUOTATION_HEADING else candidates
            end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
            found.append((parent, "\n".join(lines[start:end]).rstrip().split("\n")))
    return candidates, misplaced


def comment_guidance(message: str, action: str) -> str:
    if _HEADING in message and _sections(message)[1]:
        return f"{action}\n{FORMAT_GUIDANCE}"
    return action


def _undelivered(body: str) -> _Sections:
    candidates, misplaced = _sections(body)
    return misplaced if _selected(candidates, "") else candidates + misplaced


def undeliverable(meta: Mapping[str, object], body: str, previous: tuple[Mapping[str, object], str] | None = None) -> bool:
    if _HEADING not in body or (previous is None and awaits_detail(meta)):
        return False
    sections = _undelivered(body)
    if not sections:
        return False
    saved = iter(_undelivered(previous[1]) if previous is not None else [])
    return any(
        not any(
            old_parent == parent and lines[: len(old)] == old and _fields(old) == _fields(lines) for old_parent, old in saved
        )
        for parent, lines in sections
    )


def _selected(sections: _Sections, repo: str) -> Policy | None:
    if len(sections) != 1:
        return None
    fields = _fields(sections[0][1])
    scope, basis, rule, release = (fields.get(name, "") for name in ("対象", "根拠", "指示", "解除"))
    scope = scope.strip("`")
    if not (basis and rule and release) or scope not in ("target_repo", _COMMON, _ORCHESTRATOR):
        return None
    return Policy(repo if scope == "target_repo" else scope, basis, rule, release)


def _fields(lines: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    label = None
    for line in lines[1:]:
        if match := _FIELD.fullmatch(line):
            label = match[1] if match[1] not in fields else None
            if label:
                fields[label] = match[2].strip()
        elif label and line.startswith((" ", "\t")) and line.strip():
            fields[label] += line.strip()
        else:
            label = None
    return fields


def _git(root: pathlib.Path, *args: str) -> str:
    result = command.run(args, cwd=root, capture_output=True, text=True, timeout=4)
    if result.returncode and not (args[0] == "grep" and result.returncode == 1):
        result.check_returncode()
    return result.stdout


def _head(root: pathlib.Path) -> str:
    """ツール呼び出しのたびに照合するため、ブランチの参照がファイルにある通常の形ではGitを起動せずに読む。
    pyfltr: allow-comment(判断の理由)
    """
    git_directory = root / ".git"
    with contextlib.suppress(OSError, ValueError):
        reference = (git_directory / "HEAD").read_text(encoding="utf-8").strip().removeprefix("ref: ")
        if reference.startswith("refs/heads/"):
            value = (git_directory / reference).read_text(encoding="utf-8").strip()
            if _OBJECT_ID.fullmatch(value):
                return value
    return _git(root, "rev-parse", "--verify", "HEAD").strip()


def _candidates(root: pathlib.Path, head: str) -> set[str]:
    matches = _git(root, "grep", "-l", "-E", _HEADING_PATTERN, head, "--", "20*/*/*.md")
    return {line.partition(":")[2] for line in matches.splitlines()}


def _detached(root: pathlib.Path) -> bool:
    return command.run(["symbolic-ref", "--quiet", "HEAD"], cwd=root, capture_output=True, timeout=4).returncode != 0


def _index(root: pathlib.Path) -> dict[str, Policy]:
    """並行する保存でHEADが動いても、読んだコミットの結果は正しいため、失敗にしない。
    pyfltr: allow-comment(判断の理由)
    """
    for _ in range(_MATCH_ATTEMPTS):
        head, items = _match(root)
        if _head(root) == head:
            break
    return items


def _match(root: pathlib.Path) -> tuple[str, dict[str, Policy]]:
    head = _head(root)
    key = hashlib.sha256(str(root).encode()).hexdigest()
    cache = state_paths.state_dir() / "wi-policies-v6" / f"{key}.json"
    items: dict[str, Policy] = {}
    try:
        previous, records = json.loads(cache.read_text(encoding="utf-8"))
        items = {path: Policy(*fields) for path, fields in records.items()}
        if head == previous:
            return head, items
        # 送信できなかった保存の取り消しは、ブランチの先端を戻す。古いコミットを人が開いた時は、ブランチから離れる。
        # pyfltr: allow-comment(判断の理由)
        if (
            _detached(root)
            and command.run(
                ["merge-base", "--is-ancestor", head, previous], cwd=root, capture_output=True, timeout=4
            ).returncode
            == 0
        ):
            raise RuntimeError("private-notesのHEADが照合済みのバージョンより古い")
        changes = _git(root, "diff", "--no-renames", "--name-status", previous, head, "--", "20*/*/*.md")
    except subprocess.TimeoutExpired:
        raise
    except OSError, ValueError, TypeError, AttributeError, subprocess.CalledProcessError:
        changes = None
    if changes is None or len(changes.splitlines()) > 32:
        items = {}
        paths = _candidates(root, head)
    else:
        paths = set()
        for line in changes.splitlines():
            status, _, path = line.partition("\t")
            items.pop(path, None)
            if status != "D":
                paths.add(path)
    for path in sorted(paths):
        if _PATH.fullmatch(path) and (item := _policy(_git(root, "show", f"{head}:{path}"))):
            items[path] = item
    atomic_file.atomic_write(cache, json.dumps([head, items], ensure_ascii=False))
    return head, items


def current(root: pathlib.Path, cwd: str, *, orchestrator: bool = False) -> dict[str, Policy]:
    items = _index(root)
    shared = (_COMMON, _ORCHESTRATOR) if orchestrator else (_COMMON,)
    target = None
    if cwd and any(item.target not in (_COMMON, _ORCHESTRATOR) for item in items.values()):
        url = remote.origin_url(cwd, timeout=1)
        if url:
            with contextlib.suppress(ValueError):
                target = remote.normalize_remote_url(url)
    return {path: item for path, item in items.items() if item.target in (*shared, target)}


def active(root: pathlib.Path) -> dict[str, Policy]:
    if not (root / ".git").exists():
        return {}
    try:
        return _index(root)
    except subprocess.CalledProcessError:
        # `--quiet`では、コミットが1つもない時だけ1で終わる。 pyfltr: allow-comment(外部制約)
        head = command.run(["rev-parse", "--quiet", "--verify", "HEAD"], cwd=root, capture_output=True, timeout=4)
        if head.returncode != 1:
            raise
        return {}


def user_instructions(root: pathlib.Path) -> dict[str, Policy]:
    return {path: item for path, item in sorted(active(root).items()) if item.from_user}


def orchestrator_notice(root: pathlib.Path, cwd: str) -> str | None:
    try:
        policies = current(root, cwd, orchestrator=True)
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
        return None
    rows = [f"- {key}（{item.target}）: {item.rule}（解除: {item.release}）" for key, item in sorted(policies.items())]
    return "\n".join(rows)
