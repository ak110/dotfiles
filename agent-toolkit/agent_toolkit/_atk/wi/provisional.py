import contextlib
import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import NamedTuple

from agent_toolkit._common import atomic_file, state_paths, wi_layout
lazy from agent_toolkit._atk.wi import constants, frontmatter, observation_record, user_comment
lazy from agent_toolkit._common import markdown_headings
lazy from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
lazy from agent_toolkit._git import command, remote

_HEADING = "先行適用"
_MARKER = f"### {_HEADING}"
FORMAT_GUIDANCE = f"""最初のH2の`## 反映内容と反映先`の末尾に次の形で1つだけ置き、
本文全体を`atk wi edit <ファイル名> --body-file <原稿>`（新規は`atk wi add`）で保存し直す。追記では置けない
{_MARKER}

- 対象: <target_repoかagent-toolkitかprocess-loop>
- 根拠: <1行>
- 指示: <1行>
- 解除: <1行>"""
_COMMON = "agent-toolkit"
_ORCHESTRATOR = "process-loop"
_PATH = re.compile(r"\d{4}/\d{2}/" + wi_layout.DATED_NAME.pattern)
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class Policy(NamedTuple):
    target: str
    basis: str
    rule: str
    release: str


def _policy(text: str) -> Policy | None:
    if _MARKER not in text:
        return None
    parsed = frontmatter.parse_frontmatter(text)
    if not parsed:
        return None
    meta, body = parsed
    # 採用か反映を確かめた方針は正式版が後を継ぐため、全会話が読む一覧に残さない。 pyfltr: allow-comment
    if meta.get("type") != "awi" or meta.get("state") not in ("inbox", "processing"):
        return None
    observation = observation_record.of(meta)
    if observation is not None and observation.observing and observation.reflection is not None:
        return None
    repo = meta.get("target_repo")
    if not isinstance(repo, str) or not repo or user_comment.has_user_comment(text):
        return None
    if _awaits_detail(meta):
        return None
    return _selected(body, repo)


def _awaits_detail(meta: Mapping[str, object]) -> bool:
    return meta.get("source") in (None, "", "human", "user") and not constants.is_detailed(meta)


def _sections(body: str) -> list[tuple[str, list[str]]]:
    """引用とコードブロックの外にある先行適用の節を、属するH2の名前とともに返す。  pyfltr: allow-comment"""
    text = markdown_headings.normalize_newlines(body)
    lines = text.split("\n")
    starts = [
        (token.map[0], level, content.strip())
        for level in (1, 2, 3)
        for token, content in markdown_headings.top_level_atx_headings(text, level)
        if token.map
    ]
    starts.sort()
    found = []
    parent = ""
    for index, (start, level, content) in enumerate(starts):
        if level < 3:
            parent = content
        elif content == _HEADING and parent != QUOTATION_HEADING:
            end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
            found.append((parent, "\n".join(lines[start:end]).rstrip().split("\n")))
    return found


def _undelivered(body: str) -> list[tuple[str, list[str]]]:
    sections = _sections(body)
    return [] if len(sections) == 1 and _selected(body, "") else sections


def _exempt(meta: Mapping[str, object], body: str) -> bool:
    return _HEADING not in body or _awaits_detail(meta) or user_comment.has_user_comment(body)


def misplaced(meta: Mapping[str, object], body: str, previous: tuple[Mapping[str, object], str] | None = None) -> bool:
    """位置か書式の誤りで配られない先行適用の節を、今回の保存が足すか壊すかを返す。

    保存済みの誤った節は、続きに文が足されただけなら今回の誤りに数えない。  pyfltr: allow-comment
    """
    if _exempt(meta, body):
        return False
    sections = _undelivered(body)
    if not sections:
        return False
    saved = _undelivered(previous[1]) if previous is not None and not _exempt(*previous) else []
    return len(saved) != len(sections) or any(
        old_parent != parent or lines[: len(old)] != old
        for (old_parent, old), (parent, lines) in zip(saved, sections, strict=True)
    )


def _selected(body: str, repo: str) -> Policy | None:
    sections = markdown_headings.h2_section_bodies(body)
    if not sections or sections[0][0] != "反映内容と反映先":
        return None
    lines = sections[0][1]
    if lines.count(_MARKER) != 1:
        return None
    index = lines.index(_MARKER)
    if not any(t.map and t.map[0] == index for t, _ in markdown_headings.top_level_atx_headings("\n".join(lines), 3)):
        return None
    fields = lines[index + 2 : index + 6]
    labels = ("- 対象: ", "- 根拠: ", "- 指示: ", "- 解除: ")
    if len(fields) != len(labels) or lines[index + 1].strip() or any(s.strip() for s in lines[index + 6 :]):
        return None
    values = [s.removeprefix(k).strip() for s, k in zip(fields, labels, strict=True) if s.startswith(k)]
    if len(values) != len(labels) or not all(values) or values[0] not in ("target_repo", _COMMON, _ORCHESTRATOR):
        return None
    scope, basis, rule, release = values
    return Policy(repo if scope == "target_repo" else scope, basis, rule, release)


def _git(root: pathlib.Path, *args: str) -> str:
    result = command.run(args, cwd=root, capture_output=True, text=True, timeout=4)
    if result.returncode and not (args[0] == "grep" and result.returncode == 1):
        result.check_returncode()
    return result.stdout


def _head(root: pathlib.Path) -> str:
    """HEADのcommitを返す。  pyfltr: allow-comment

    ツール呼び出しのたびに照合するため、ブランチの参照がファイルにある通常の形ではGitを起動せずに読む。
    まとめられた参照（packed-refs）や別の保存形式ではGitへ任せる。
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
    matches = _git(root, "grep", "-l", "-F", _MARKER, head, "--", "20*/*/*.md")
    return {line.partition(":")[2] for line in matches.splitlines()}


def _index(root: pathlib.Path) -> dict[str, Policy]:
    # 作業中や保存失敗の本文を読まない。保存とpullのどちらも同じcommitを版に使う。 pyfltr: allow-comment
    head = _head(root)
    key = hashlib.sha256(str(root).encode()).hexdigest()
    cache = state_paths.state_dir() / "wi-policies-v4" / f"{key}.json"
    items: dict[str, Policy] = {}
    try:
        previous, records = json.loads(cache.read_text(encoding="utf-8"))
        items = {path: Policy(*fields) for path, fields in records.items()}
        if head == previous:
            return items
        if (
            command.run(["merge-base", "--is-ancestor", head, previous], cwd=root, capture_output=True, timeout=4).returncode
            == 0
        ):
            raise RuntimeError("private-notesのHEADが照合済みの版より古い")
        changes = _git(root, "diff", "--no-renames", "--name-status", previous, head, "--", "20*/*/*.md")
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
    if _head(root) != head:
        raise RuntimeError("先行適用の照合中にprivate-notesが更新された")
    atomic_file.atomic_write(cache, json.dumps([head, items], ensure_ascii=False))
    return items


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


def orchestrator_notice(root: pathlib.Path, cwd: str) -> str | None:
    try:
        policies = current(root, cwd, orchestrator=True)
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
        return None
    rows = [f"- {key}（{item.target}）: {item.rule}" for key, item in sorted(policies.items())]
    return "\n".join(rows)
