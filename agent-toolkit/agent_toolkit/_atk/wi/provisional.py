import contextlib
import hashlib
import json
import pathlib
import re
import subprocess
from typing import NamedTuple

from agent_toolkit._common import atomic_file, state_paths, wi_layout
from agent_toolkit._git import command, remote
lazy from agent_toolkit._atk.wi import constants, frontmatter, user_comment
lazy from agent_toolkit._common import markdown_headings

_MARKER = "### 先行適用"
_COMMON = "agent-toolkit"
_PATH = re.compile(r"\d{4}/\d{2}/" + wi_layout.DATED_NAME.pattern)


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
    # 採用した方針は正式版が後を継ぐため、全会話が読む一覧に残さない。 pyfltr: allow-comment
    if meta.get("type") != "awi" or meta.get("state") not in ("inbox", "processing"):
        return None
    repo = meta.get("target_repo")
    if not isinstance(repo, str) or not repo or user_comment.has_user_comment(text):
        return None
    if meta.get("source") in (None, "", "human", "user") and not constants.is_detailed(meta):
        return None
    return _selected(body, repo)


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
    if len(values) != len(labels) or not all(values) or values[0] not in ("target_repo", _COMMON):
        return None
    scope, basis, rule, release = values
    return Policy(repo if scope == "target_repo" else scope, basis, rule, release)


def _git(root: pathlib.Path, *args: str) -> str:
    result = command.run(args, cwd=root, capture_output=True, text=True, timeout=4)
    if result.returncode and not (args[0] == "grep" and result.returncode == 1):
        result.check_returncode()
    return result.stdout


def _candidates(root: pathlib.Path, head: str) -> set[str]:
    matches = _git(root, "grep", "-l", "-F", _MARKER, head, "--", "20*/*/*.md")
    return {line.partition(":")[2] for line in matches.splitlines()}


def _index(root: pathlib.Path) -> dict[str, Policy]:
    # 作業中や保存失敗の本文を読まない。保存とpullのどちらも同じcommitを版に使う。 pyfltr: allow-comment
    head = _git(root, "rev-parse", "--verify", "HEAD").strip()
    key = hashlib.sha256(str(root).encode()).hexdigest()
    cache = state_paths.state_dir() / "wi-policies-v2" / f"{key}.json"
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
    if _git(root, "rev-parse", "--verify", "HEAD").strip() != head:
        raise RuntimeError("先行適用の照合中にprivate-notesが更新された")
    atomic_file.atomic_write(cache, json.dumps([head, items], ensure_ascii=False))
    return items


def current(root: pathlib.Path, cwd: str) -> dict[str, Policy]:
    items = _index(root)
    target = None
    if cwd and any(item.target != _COMMON for item in items.values()):
        url = remote.origin_url(cwd, timeout=1)
        if url:
            with contextlib.suppress(ValueError):
                target = remote.normalize_remote_url(url)
    return {path: item for path, item in items.items() if item.target in (_COMMON, target)}


def orchestrator_notice(root: pathlib.Path, cwd: str) -> str | None:
    try:
        policies = current(root, cwd)
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
        return None
    rows = [f"- {key}（{item.target}）: {item.rule}" for key, item in sorted(policies.items())]
    return "\n".join(rows)
