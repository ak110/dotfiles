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
_DOTFILES = "github.com/ak110/dotfiles"
_RELEASE = re.compile(r"agent-toolkit (\d+\.\d+\.\d+(?:\.\d+)?)")
_PATH = re.compile(r"\d{4}/\d{2}/" + wi_layout.DATED_NAME.pattern)


class Policy(NamedTuple):
    target: str
    basis: str
    rule: str
    release: str


# 専用欄の導入前に採否を確かめた分。本文の訂正後に古い判断を再生しない。 pyfltr: allow-comment
_INITIAL = {
    "20261211-212306-002": (
        "b368a02420e9abceac22123649d52c57811cf2b14d333b46a92c2c52bb36adbd",
        "前提が変わればWIの表題と本文を現行化する。",
    ),
    "20261211-212306-003": (
        "a1afe9305e77d912441f319ff229d9612d7b87923721ee87b3439bfc5b49602d",
        "引き継ぎ記録の細かな追記をまとめる。",
    ),
    "20261211-111002-004": (
        "8445e52d69d6fd1d36c45596786c73bb8000fa4fdb9bc7a3f5c8c304988c6657",
        "継続する是正を判断記録で済ませず、所有する規範へ渡す。",
    ),
    "20261211-212306-001": (
        "776b510897c8374d85ef85917631e87f5916243b475d362fb82f7df64feee840",
        "自然稼働の観測だけでレーンを占有しない。",
    ),
    "20261212-090301-001": (
        "b194251f3469621acfc375b871561dd6acb92f0c52b789352325729f76d30def",
        "難航時は次の検証案、再開の担当と契機を残し、未確認を成功扱いしない。",
    ),
    "20261211-233735-001": (
        "733e4f455bc80df0534ece414fa0213c269debb905650bb161a9d063b1d8c68b",
        "公開CIの再現に別worktreeのPython環境を流用しない。",
    ),
    "20261212-054703-001": (
        "bfefd01d5f8fc32f994ffb685993f93bf3fbf536d0f44700eb5dcf92de1b05c3",
        "atkの隔離検証の添付は公開CLIで作る。",
    ),
    "20261211-131835-001": (
        "b98b514bfc7f258e92bdc94f0de2a004ec392d0beaebe2b946c130e28254d3c4",
        "巡回報告は数値の再掲より変化と判断を中心にする。",
    ),
    "20261212-081636-001": (
        "0641432d9971658d891937cc96de555cfabc1f796436afdb7119bc17ec7ba62c",
        "完了報告前に原要求と検収結果を照合する。",
    ),
}


def _policy(path: str, text: str) -> Policy | None:
    initial = _INITIAL.get(pathlib.PurePosixPath(path).stem)
    if not initial and _MARKER not in text:
        return None
    parsed = frontmatter.parse_frontmatter(text)
    if not parsed:
        return None
    meta, body = parsed
    if meta.get("type") != "awi" or meta.get("state") not in ("inbox", "processing", "adopted"):
        return None
    repo = meta.get("target_repo")
    if not isinstance(repo, str) or not repo or user_comment.has_user_comment(text):
        return None
    if initial and _MARKER not in body and repo == _DOTFILES:
        original = body.partition("\n## 処理結果")[0].strip()
        if hashlib.sha256(original.encode()).hexdigest() != initial[0]:
            return None
        target = repo if path.endswith("233735-001.md") else _COMMON
        return Policy(target, "20261212-113241-001.mdの既存分", initial[1], "正式規範で同じ判断を確認した環境")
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
    names = {line.partition(":")[2] for line in matches.splitlines()}
    names.update(f"{name[:4]}/{name[4:6]}/{name}.md" for name in _INITIAL)
    return names & set(_git(root, "ls-tree", "-r", "--name-only", head).splitlines())


def _index(root: pathlib.Path) -> dict[str, Policy]:
    # 作業中や保存失敗の本文を読まない。保存とpullのどちらも同じcommitを版に使う。 pyfltr: allow-comment
    head = _git(root, "rev-parse", "--verify", "HEAD").strip()
    key = hashlib.sha256(str(root).encode()).hexdigest()
    cache = state_paths.state_dir() / "wi-policies-v1" / f"{key}.json"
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
        if _PATH.fullmatch(path) and (item := _policy(path, _git(root, "show", f"{head}:{path}"))):
            items[path] = item
    if _git(root, "rev-parse", "--verify", "HEAD").strip() != head:
        raise RuntimeError("先行適用の照合中にprivate-notesが更新された")
    atomic_file.atomic_write(cache, json.dumps([head, items], ensure_ascii=False))
    return items


def _released(item: Policy, version: str) -> bool:
    match = _RELEASE.fullmatch(item.release)
    return bool(
        match
        and _RELEASE.fullmatch(f"agent-toolkit {version}")
        and tuple(map(int, version.split("."))) >= tuple(map(int, match[1].split(".")))
    )


def current(root: pathlib.Path, cwd: str, version: str) -> dict[str, Policy]:
    items = _index(root)
    target = None
    if cwd and any(item.target != _COMMON for item in items.values()):
        url = remote.origin_url(cwd, timeout=1)
        if url:
            with contextlib.suppress(ValueError):
                target = remote.normalize_remote_url(url)
    return {path: item for path, item in items.items() if item.target in (_COMMON, target) and not _released(item, version)}
