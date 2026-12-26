from __future__ import annotations

import collections.abc
import dataclasses
import hashlib
import pathlib
import re
import subprocess
from graphlib import CycleError, TopologicalSorter

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import filenames, frontmatter, layout
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import (
    WI_COOLDOWN_RECHECK_KEY,
    WI_OWNER_KEY,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_UPSTREAM_RELEASES_KEY,
)
from agent_toolkit._atk.wi.repo import resolve_repo_id_or_raise
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command

KEY = "key"
NEEDS = "needs"
PROPOSAL_ID_KEY = "proposal_id"
FINGERPRINT = "proposal_fingerprint"
RETRY_FINGERPRINT = "draft_retry_fingerprint"
_KEY = re.compile(r"[A-Za-z0-9_-]+")
_REFERENCE = re.compile(r"\{\{key:([^{}]*)\}\}")
_NEXT = "原稿のkey・needs・本文の参照を見直してから、原稿の組を再投入する"


@dataclasses.dataclass(frozen=True)
class Draft:
    position: int
    metadata: dict[str, object]
    body: str
    key: str | None
    needs: tuple[str, ...]
    references: tuple[str, ...]
    fingerprint: str | None

    @property
    def label(self) -> str:
        return f"{self.position + 1}件目の原稿" + (f"（key: {self.key}）" if self.key else "")


@dataclasses.dataclass(frozen=True)
class Insertion:
    position: int
    filename: str
    message: tuple[dict[str, object], str]
    depends_on: tuple[str, ...]


def _error(position: int, reason: str) -> WebInputError:
    return WebInputError(f"{position + 1}件目の原稿: {reason}", next_action=_NEXT)


def _draft(position: int, data: dict[str, object], body: str, namespace: str | None, entry_type: str) -> Draft:
    key = data.get(KEY)
    if KEY in data and (not isinstance(key, str) or _KEY.fullmatch(key) is None):
        raise _error(position, Check.MISTAKE.explain("keyは英数字・ハイフン・アンダースコアで指定する"))
    needs = data.get(NEEDS, [])
    if not isinstance(needs, list) or any(not isinstance(value, str) or not value for value in needs):
        raise _error(position, Check.MISTAKE.explain("needsはキーまたは保存済みWIのファイル名の一覧で指定する"))
    references = tuple(dict.fromkeys(_REFERENCE.findall(body)))
    if entry_type == WI_TYPE_UWI and (needs or references):
        raise _error(position, Check.MISTAKE.explain("UWIはneedsまたは本文のキー参照で依存先を指定できない"))
    proposal = data.get(PROPOSAL_ID_KEY)
    if PROPOSAL_ID_KEY in data and (not isinstance(proposal, str) or not proposal.strip()):
        raise _error(position, Check.MISTAKE.explain("proposal_idは空でない文字列で指定する"))
    if proposal is None and namespace and isinstance(key, str):
        proposal = f"{namespace}/{key}"
    metadata = {name: value for name, value in data.items() if name not in (KEY, NEEDS)}
    digest = None
    if isinstance(proposal, str):
        declared = dict(sorted(data.items()))
        digest = hashlib.sha256(frontmatter.serialize_frontmatter(declared, _uwi_thread.stable_text(body)).encode()).hexdigest()
        metadata.update({PROPOSAL_ID_KEY: proposal, FINGERPRINT: digest})
    return Draft(position, metadata, body, key if isinstance(key, str) else None, tuple(needs), references, digest)


def _saved_metadata(private_notes: pathlib.Path) -> collections.abc.Iterator[tuple[str, dict[str, object]]]:
    for path in layout.iter_entry_paths(private_notes):
        parsed = frontmatter.parse_frontmatter(frontmatter.decode_entry_text(path.read_bytes()))
        if parsed is not None:
            yield path.name, parsed[0]
    for name, record in wi_archive.records(private_notes).items():
        yield name, record.metadata


def _registered(private_notes: pathlib.Path, proposals: set[str], *, reject_duplicates: bool) -> dict[str, tuple[str, object]]:
    result: dict[str, tuple[str, object]] = {}
    if proposals:
        for name, metadata in _saved_metadata(private_notes):
            if isinstance(value := metadata.get(PROPOSAL_ID_KEY), str) and value in proposals:
                if reject_duplicates and value in result:
                    raise WebInputError(
                        Check.MISTAKE.explain(f"提案ID {value} が複数の保存済みWIにある: {result[value][0]}、{name}"),
                        next_action="登録済みWIを確かめ、別のproposal_idを付ける",
                    )
                result.setdefault(value, (name, metadata.get(FINGERPRINT)))
    return result


def registered_filename(private_notes: pathlib.Path, proposal: str) -> str | None:
    item = _registered(private_notes, {proposal}, reject_duplicates=True).get(proposal)
    return item[0] if item else None


def retry_fingerprint(namespace: str, data: dict[str, object], body: str) -> str:
    varying = {"target_commit", WI_OWNER_KEY}
    if WI_COOLDOWN_RECHECK_KEY in data:
        varying |= {"cooldown_until", WI_COOLDOWN_RECHECK_KEY}
    if WI_UPSTREAM_RELEASES_KEY in data:
        varying.add("cooldown_until")
    stable = {key: value for key, value in sorted(data.items()) if key not in varying}
    content = frontmatter.normalize_newlines(frontmatter.serialize_frontmatter(stable, body))
    return hashlib.sha256(f"{namespace}\0{content}".encode()).hexdigest()


def registered_retries(private_notes: pathlib.Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, metadata in _saved_metadata(private_notes):
        if metadata.get("type") == WI_TYPE_AWI:
            fingerprint = metadata.get(RETRY_FINGERPRINT)
            if isinstance(fingerprint, str):
                result.setdefault(fingerprint, name)
    return result


def legacy_proposal_positions(private_notes: pathlib.Path, messages: list[tuple[dict[str, object], str]]) -> list[int]:
    proposals = [data.get(PROPOSAL_ID_KEY) for data, _ in messages]
    registered = _registered(private_notes, {value for value in proposals if isinstance(value, str)}, reject_duplicates=False)
    seen: set[str] = set()
    kept: list[int] = []
    for index, proposal in enumerate(proposals):
        if isinstance(proposal, str):
            if proposal in registered:
                name, _ = registered[proposal]
                outcome.report_warning(
                    f"提案ID {proposal} のAWIは登録済みのため登録しなかった: {name}",
                    next_action=f"`atk wi show {name}`で登録済みの内容を確かめる",
                    source="wi-draft-already-registered",
                )
                continue
            if proposal in seen:
                outcome.report_warning(
                    f"提案ID {proposal} の原稿が同じ追加操作に複数あるため、最初の原稿だけを登録した",
                    next_action="原稿の提案IDを見直し、別の提案なら別のIDを付けて追加する",
                    source="wi-draft-duplicate-proposal",
                )
                continue
            seen.add(proposal)
        kept.append(index)
    return kept


def prepare(
    private_notes: pathlib.Path,
    messages: list[tuple[dict[str, object], str]],
    *,
    entry_type: str,
    namespace: str | None,
    timestamp: str | None,
    depends_on: tuple[str, ...],
) -> tuple[list[Insertion], dict[str, str]]:
    drafts = [_draft(index, data, body, namespace, entry_type) for index, (data, body) in enumerate(messages)]
    keys: dict[str, Draft] = {}
    for draft in drafts:
        if draft.key is not None:
            if draft.key in keys:
                raise _error(draft.position, Check.MISTAKE.explain(f"keyが{keys[draft.key].label}と重複する: {draft.key}"))
            keys[draft.key] = draft
    exists = filenames.existing_entry_filenames(private_notes) if any(draft.needs for draft in drafts) else set()
    graph: TopologicalSorter[int] = TopologicalSorter()
    referenced: set[str] = set()
    for draft in drafts:
        graph.add(draft.position)
        for value in draft.needs:
            if value not in keys and value not in exists:
                raise _error(draft.position, Check.MISTAKE.explain(f"needsに指定したキーまたはWIが無い: {value}"))
        for value in draft.references:
            if value not in keys:
                raise _error(draft.position, Check.MISTAKE.explain(f"本文に指定したキーが無い: {value}"))
        for key in (*draft.needs, *draft.references):
            if key in keys:
                referenced.add(key)
        graph.add(draft.position, *(keys[key].position for key in draft.needs if key in keys))
    try:
        graph.prepare()
    except CycleError as error:
        cycle = " → ".join(drafts[position].label for position in error.args[1])
        raise WebInputError(Check.MISTAKE.explain(f"原稿の参照が循環している: {cycle}"), next_action=_NEXT) from error
    proposals = {proposal for draft in drafts if isinstance(proposal := draft.metadata.get(PROPOSAL_ID_KEY), str)}
    registered = _registered(private_notes, proposals, reject_duplicates=True)
    names: dict[int, str] = {}
    remaining: list[Draft] = []
    seen: dict[str, Draft] = {}
    for draft in drafts:
        proposal = draft.metadata.get(PROPOSAL_ID_KEY)
        if isinstance(proposal, str):
            if (earlier := seen.get(proposal)) is not None:
                if earlier.fingerprint != draft.fingerprint:
                    raise _error(
                        draft.position, Check.MISTAKE.explain(f"同じ投入の中で内容が異なるproposal_idが重複する: {proposal}")
                    )
                continue
            seen[proposal] = draft
            if proposal in registered:
                name, fingerprint = registered[proposal]
                _check_registered(draft, name, fingerprint, referenced)
                names[draft.position] = name
                continue
        remaining.append(draft)
    if timestamp is None:
        names.update((draft.position, "保存時に決まる") for draft in remaining)
    else:
        counter = filenames.next_seq(private_notes, timestamp)
        for draft in remaining:
            names[draft.position] = f"{timestamp}-{counter:03d}.md"
            counter += 1
    resolved = {key: names[draft.position] for key, draft in keys.items()}
    return [
        Insertion(
            draft.position,
            names[draft.position],
            (draft.metadata, _REFERENCE.sub(lambda match: resolved[match[1]], draft.body)),
            tuple(dict.fromkeys((*depends_on, *(resolved.get(value, value) for value in draft.needs)))),
        )
        for draft in remaining
    ], resolved


def _check_registered(draft: Draft, name: str, fingerprint: object, referenced: set[str]) -> None:
    if fingerprint is None:
        if draft.key in referenced:
            raise WebInputError(
                Check.MISTAKE.explain(f"{draft.label}の登録済みWIに原稿の指紋が無いため、同一と確認できない: {name}"),
                next_action=f"依存先を{draft.key}ではなく{name}とする。本文の参照にも正式名を直接書いて再投入する",
            )
        outcome.report_warning(
            f"原稿の指紋が無い登録済みWIを再登録しなかった: {name}",
            next_action=f"`atk wi show {name}`で登録済みの内容を確かめる",
            source="wi-draft-missing-fingerprint",
        )
    elif fingerprint != draft.fingerprint:
        raise WebInputError(
            Check.MISTAKE.explain(f"{draft.label}の内容が同じ提案IDで登録済みの原稿と異なる: {name}"),
            next_action=f"別のproposal_idを指定するか、`atk wi edit {name} --body-file <原稿>`で更新する",
        )
    else:
        warn_already_registered(name)


def warn_already_registered(name: str) -> None:
    outcome.report_warning(
        f"同じ原稿は登録済みのため再登録しなかった: {name}",
        next_action=f"`atk wi show {name}`で登録済みの内容を確かめる",
        source="wi-draft-already-registered",
    )


DRAFT_BASIS_NEXT = "上流があれば取得し、無ければ宛先ブランチを使って基点を選び直す。影響する前提を調べ、原稿を検収し直す"
_PATH_NEXT = "原稿が扱うファイルを、リポジトリの最上位からのパスで本文に書く"
_SHOWN_CANDIDATES = 5


class BasisMismatch(WebInputError):
    pass


@dataclasses.dataclass(frozen=True)
class DraftBasis:
    repo: str
    worktree: pathlib.Path
    branch_ref: str
    oid: str
    force: bool = False

    def label(self) -> str:
        return f"起草の基点: {self.branch_ref} {self.oid}"

    def verify(self, registered_branch: str | None, bodies: collections.abc.Sequence[str] | None = None) -> None:
        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return _git_command.run(["-C", str(self.worktree), *args], capture_output=True, text=True, check=False, timeout=10)

        branch_ref = self.branch_ref
        if not branch_ref.startswith(("refs/heads/", "refs/remotes/")):
            remote_ref = f"refs/remotes/{branch_ref}"
            local_ref = f"refs/heads/{branch_ref}"
            if (
                "/" in branch_ref
                and git("show-ref", "--verify", "--quiet", remote_ref).returncode == 0
                and git("show-ref", "--verify", "--quiet", local_ref).returncode != 0
            ):
                branch_ref = remote_ref
        if not branch_ref.startswith(("refs/heads/", "refs/remotes/")):
            if "/" in branch_ref:
                candidates: set[str] = set()
                local_ref = f"refs/heads/{branch_ref}"
                if git("show-ref", "--verify", "--quiet", local_ref).returncode == 0:
                    candidates.add(local_ref)
                current_branch = git("symbolic-ref", "--quiet", "HEAD")
                destination = (
                    f"refs/heads/{registered_branch}" if registered_branch is not None else current_branch.stdout.strip()
                )
                if destination.startswith("refs/heads/") and branch_ref.partition("/")[2] == destination.removeprefix(
                    "refs/heads/"
                ):
                    candidates.add(destination)
                candidate = next(iter(candidates)) if len(candidates) == 1 else None
                raise self._invalid_branch(candidate)
            branch_ref = f"refs/heads/{branch_ref}"
            if git("show-ref", "--verify", "--quiet", branch_ref).returncode != 0:
                raise self._invalid_branch()
        if git("check-ref-format", branch_ref).returncode != 0:
            raise self._invalid_branch()
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.oid) is None:
            raise WebInputError(Check.MISTAKE.explain("起草の基点には完全なOIDが必要"), next_action=DRAFT_BASIS_NEXT)
        branch = branch_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        if registered_branch is not None:
            destination = f"refs/heads/{registered_branch}"
            ref = f"refs/remotes/origin/{registered_branch}"
        else:
            current_branch = git("symbolic-ref", "--quiet", "HEAD")
            if current_branch.returncode != 0:
                raise BasisMismatch(
                    f"基点{branch}の宛先worktreeがブランチを指していない（{self.label()}）", next_action=DRAFT_BASIS_NEXT
                )
            destination = current_branch.stdout.strip()
            result = git("for-each-ref", "--format=%(refname)%09%(upstream)", destination)
            if result.returncode != 0:
                raise WebInputError(
                    Check.MISTAKE.explain(f"起草のベースrefを照会できない（{self.label()}）"), next_action=DRAFT_BASIS_NEXT
                )
            selected = next(
                (line.partition("\t")[2] for line in result.stdout.splitlines() if line.partition("\t")[0] == destination),
                None,
            )
            if selected is None:
                raise WebInputError(
                    Check.MISTAKE.explain(f"起草のベースrefが宛先のリポジトリに無い（{self.label()}）"),
                    next_action=DRAFT_BASIS_NEXT,
                )
            if not selected:
                destination_branch = destination.removeprefix("refs/heads/")
                configured = (git("config", "--get", f"branch.{destination_branch}.{key}") for key in ("remote", "merge"))
                if any(setting.returncode != 1 for setting in configured):
                    raise WebInputError(
                        Check.MISTAKE.explain(f"設定済みの宛先上流を解決できない（{self.label()}）"),
                        next_action=DRAFT_BASIS_NEXT,
                    )
            ref = selected or destination
        current = git("rev-parse", "--verify", f"{ref}^{{commit}}")
        if current.returncode != 0:
            raise WebInputError(
                Check.MISTAKE.explain(f"取得済みの宛先refを解決できない: {ref}（{self.label()}）"), next_action=DRAFT_BASIS_NEXT
            )
        tip = current.stdout.strip()
        separate = branch_ref != destination
        base = self.oid
        if separate:
            if git("show-ref", "--verify", "--quiet", branch_ref).returncode != 0:
                raise BasisMismatch(
                    f"基点のブランチが無い: {branch}（宛先: {ref}、{self.label()}）", next_action=DRAFT_BASIS_NEXT
                )
            if git("merge-base", "--is-ancestor", self.oid, branch_ref).returncode != 0:
                raise BasisMismatch(
                    f"基点のコミットがブランチ{branch}の先端または祖先でない（宛先: {ref}、{self.label()}）",
                    next_action=DRAFT_BASIS_NEXT,
                )
            common = git("merge-base", self.oid, tip)
            if common.returncode != 0 or not common.stdout.strip():
                raise BasisMismatch(
                    f"基点のブランチ{branch}と宛先{ref}の共通祖先を取得できない（{self.label()}）",
                    next_action=DRAFT_BASIS_NEXT,
                )
            base = common.stdout.strip()
        elif tip == self.oid:
            return
        elif (ancestor := git("merge-base", "--is-ancestor", self.oid, tip)).returncode != 0:
            reason = (
                f"起草の基点が取得済みの宛先refの祖先でない: {ref}"
                if ancestor.returncode == 1
                else f"起草の基点を取得済みの宛先refと照合できない: {ref}"
            )
            self._reject(f"{reason}（{self.label()}）", DRAFT_BASIS_NEXT)
            return
        if bodies is None:
            return
        try:
            advance = self._advance(git, base, tip)
            roots, root_files = self._roots(git, tip)
        except WebInputError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"{error.reason}（宛先: {ref}、{self.label()}）"), next_action=error.next_action
            ) from error
        missing: list[str] = []
        ambiguous: list[str] = []
        completed: list[str] = []
        overlaps: list[str] = []
        resolved: dict[str, frozenset[str]] = {}

        def read_paths(reference: str) -> frozenset[str]:
            if reference not in resolved:
                kinds = {git("cat-file", "-t", f"{commit}:{reference}").stdout.strip() for commit in (tip, base)}
                if "tree" not in kinds:
                    resolved[reference] = frozenset({reference})
                else:
                    entry = f"{reference}/SKILL.md"
                    present = any(git("cat-file", "-e", f"{commit}:{entry}").returncode == 0 for commit in (tip, base))
                    resolved[reference] = frozenset({entry} if present else ())
            return resolved[reference]

        for position, body in enumerate(bodies):
            files = frozenset().union(*(read_paths(name) for name in referenced_paths(body, roots, root_files)))
            if not files:
                partial = partial_paths(body, roots, self._files(git, tip))
                several = {name: paths for name, paths in partial.items() if len(paths) > 1}
                if several or not partial:
                    missing.append(f"{position + 1}件目")
                    ambiguous.extend(
                        f"{position + 1}件目の原稿の{name}に当たるファイルが{len(paths)}件ある: "
                        + "、".join(paths[:_SHOWN_CANDIDATES])
                        + ("など" if len(paths) > _SHOWN_CANDIDATES else "")
                        for name, paths in several.items()
                    )
                    continue
                files = frozenset(path for (path,) in partial.values())
                completed.extend(f"{position + 1}件目の原稿の{name}: {path}" for name, (path,) in partial.items())
            overlapped = [path for path in advance.paths if path in files]
            if overlapped:
                overlaps.append(f"{position + 1}件目の原稿: " + "、".join(overlapped))
        if overlaps:
            interval = f"起草の基点（{branch}）との共通祖先" if separate else "起草の基点"
            reason = (
                f"{interval}から取得済みの宛先refの先端までの{advance.commits}件のコミットが、"
                f"原稿の参照するパスを変えた: {ref}（{self.label()}）\n" + "\n".join(overlaps)
            )
            action = (
                "重なったファイルを同期先の先端から読み直して原稿を直し、取得済みの宛先refの先端を新しい基点として検収し直す"
            )
            if separate:
                raise BasisMismatch(reason, next_action=action)
            self._reject(reason, action)
        if missing:
            reason = (
                f"{'、'.join(missing)}の原稿の本文にリポジトリ相対パスが無く、"
                f"基点（{branch}）と取得済みの宛先ref（{ref}）を照合する範囲を決められない（{self.label()}）"
            )
            reason = "\n".join((reason, *ambiguous))
            if separate:
                raise BasisMismatch(reason, next_action=_PATH_NEXT)
            self._reject(reason, _PATH_NEXT)
        if completed:
            outcome.report_info(
                "途中から書かれたパスを、当たるファイルが1つだけのため、次のファイルとして照合した: " + "、".join(completed)
            )
        if not overlaps and not missing:
            if separate:
                basis = "宛先へ未取り込みの基点を含む" if base != self.oid else "宛先refの先端かその祖先に基点を持つ"
                relation = f"{basis}ブランチ{branch}を受け付けた。共通祖先から宛先ref（{ref}）までの"
            else:
                relation = f"起草の基点は取得済みの宛先ref（{ref}）の先端の祖先で、その間の"
            outcome.report_info(f"{relation}{advance.commits}件のコミットが変えたパスは原稿の参照するパスと重ならない")

    def _reject(self, reason: str, next_action: str) -> None:
        if not self.force:
            raise BasisMismatch(reason, next_action=f"{next_action}。基点のまま保存してよければ--forceを指定する")
        outcome.report_warning(reason, next_action="宛先refが進んだ分の影響を、着手時に確かめる")

    def _advance(
        self, git: collections.abc.Callable[..., subprocess.CompletedProcess[str]], base: str, tip: str
    ) -> BasisAdvance:
        changed = git("diff", "--no-renames", "--name-only", "-z", base, tip)
        count = git("rev-list", "--count", f"{base}..{tip}")
        if changed.returncode != 0 or count.returncode != 0:
            raise WebInputError("起草の基点から取得済みの宛先refまでの変更を取得できない", next_action=DRAFT_BASIS_NEXT)
        return BasisAdvance(int(count.stdout.strip()), tuple(sorted(filter(None, changed.stdout.split("\0")))))

    def _roots(
        self, git: collections.abc.Callable[..., subprocess.CompletedProcess[str]], tip: str
    ) -> tuple[frozenset[str], frozenset[str]]:
        roots: set[str] = set()
        files: set[str] = set()
        for revision in (self.oid, tip):
            listed = git("ls-tree", "-z", revision)
            if listed.returncode != 0:
                raise WebInputError("起草の基点か取得済みの宛先refの一覧を取得できない", next_action=DRAFT_BASIS_NEXT)
            for entry in filter(None, listed.stdout.split("\0")):
                metadata, name = entry.split("\t", 1)
                roots.add(name)
                if metadata.split()[1] == "blob":
                    files.add(name)
        return frozenset(roots), frozenset(files)

    def _files(self, git: collections.abc.Callable[..., subprocess.CompletedProcess[str]], tip: str) -> frozenset[str]:
        files: set[str] = set()
        for revision in (self.oid, tip):
            listed = git("ls-tree", "-r", "--name-only", "-z", revision)
            if listed.returncode != 0:
                raise WebInputError("起草の基点か取得済みの宛先refの一覧を取得できない", next_action=DRAFT_BASIS_NEXT)
            files.update(filter(None, listed.stdout.split("\0")))
        return frozenset(files)

    @staticmethod
    def _invalid_branch(candidate: str | None = None) -> WebInputError:
        forms = "refs/heads/<ブランチ>、宛先に実在する / を含まないブランチ名、または取得済みの宛先ref（origin/<ブランチ>）"
        action = (
            f"--draft-baseのブランチには {candidate} を指定する"
            if candidate
            else f"--draft-baseのブランチを {forms} で指定する"
        )
        return WebInputError(Check.MISTAKE.explain(f"起草のベースには {forms} が必要"), next_action=action)


_PATH_TOKEN = re.compile(r"[A-Za-z0-9_.@+\-/]+")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://\S*")
_NAMESPACED = re.compile(r"(?<![A-Za-z0-9_.@+\-/])([A-Za-z0-9_.\-]+):([A-Za-z0-9_.@+\-/]+)")


_FILE_NAME = re.compile(r"[^/]*\.[A-Za-z0-9]+")


def _path_tokens(body: str, roots: collections.abc.Set[str]) -> collections.abc.Iterator[tuple[str, bool]]:
    def namespaced(match: re.Match[str]) -> str:
        namespace, rest = match.groups()
        return f" {namespace}/skills/{rest} " if namespace in roots else f" {rest} "

    for token in _PATH_TOKEN.findall(_NAMESPACED.sub(namespaced, _URL.sub(" ", body))):
        if token.startswith("/"):
            continue
        relative = token.removeprefix("./")
        path = relative.rstrip("./")
        if path and ".." not in path.split("/"):
            yield path, "/" in relative


def referenced_paths(body: str, roots: collections.abc.Set[str], root_files: collections.abc.Set[str]) -> frozenset[str]:
    return frozenset(
        path for path, nested in _path_tokens(body, roots) if (path.split("/", 1)[0] in roots if nested else path in root_files)
    )


def partial_paths(body: str, roots: collections.abc.Set[str], files: collections.abc.Set[str]) -> dict[str, tuple[str, ...]]:
    """最上位からのパスを1つも書かない本文について、途中から書かれたパスとファイル名に当たるファイルを返す。

    拡張子のない1語は、コマンド名や普通の単語と見分けられないため対象にしない。 pyfltr: allow-comment(判断の理由)
    """
    found: dict[str, tuple[str, ...]] = {}
    for path, _nested in _path_tokens(body, roots):
        if "/" in path or _FILE_NAME.fullmatch(path):
            matched = tuple(sorted(name for name in files if name.endswith(f"/{path}")))
            if matched:
                found[path] = matched
    return found


@dataclasses.dataclass(frozen=True)
class BasisAdvance:
    commits: int
    paths: tuple[str, ...]


def reject_unspecified_branch(
    basis: DraftBasis, messages: collections.abc.Sequence[tuple[dict[str, object], str]], target_branch: str | None
) -> None:
    settings = _wi_branches.registry().get(basis.repo)
    if settings is None or target_branch is not None or all(data.get(_wi_branches.KEY) for data, _ in messages):
        return
    name = basis.branch_ref
    for prefix in ("refs/heads/", "refs/remotes/", "origin/"):
        name = name.removeprefix(prefix)
    if name in settings.branches and name != settings.default_branch:
        raise WebInputError(
            Check.MISTAKE.explain(
                f"起草の基点はブランチ{name}を指すが、宛先の指定が無い原稿は既定のブランチ{settings.default_branch}へ保存される"
            ),
            next_action=(
                f"{name}宛てなら`--target-branch {name}`か原稿のfrontmatterの`target_branch: {name}`を、"
                f"{settings.default_branch}宛てなら`--target-branch {settings.default_branch}`を足して再実行する"
            ),
        )


def ensure_destinations(
    basis: DraftBasis,
    messages: list[tuple[dict[str, object], str]],
    branches: list[str | None],
    commit_branch: str | None,
) -> None:
    for (metadata, _), branch in zip(messages, branches, strict=True):
        raw = metadata.get("target_repo", basis.repo)
        if not isinstance(raw, str) or resolve_repo_id_or_raise(raw) != basis.repo or branch != commit_branch:
            raise WebInputError(
                Check.MISTAKE.explain("起草の基点を使う原稿の宛先が別リポジトリまたは別ブランチ"), next_action=DRAFT_BASIS_NEXT
            )
