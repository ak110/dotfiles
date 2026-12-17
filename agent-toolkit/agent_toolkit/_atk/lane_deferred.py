"""延期WI（反映後の観測を残す延期adoptのAWI）を、統合前・報告の受理・公開前検査で同じ定義に照合する。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import os
import pathlib
import re
from collections.abc import Callable, Container, Mapping
from typing import Any

from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._atk.wi import entries, frontmatter, lease, observation_record, sync, waits
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_ONLY_RESUME_LINE,
    WI_MERGE_KEYS,
    WI_STATE_ADOPTED,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
)
from agent_toolkit._atk.wi.formatters import parse_target_repo
from agent_toolkit._atk.wi.layout import unique_dated_entry_path
from agent_toolkit._atk.wi.readiness import applicable_cooldown_until
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _observation_only(text: str) -> bool:
    """最新の観測再開記録の再開区分が反映後の観測だけを残すかを返す。実装commitの行の数は問わない。  pyfltr: allow-comment"""
    lines = observation_record.latest_lines(text) or []
    return next((line.rstrip() for line in lines if line.strip()), "") == OBSERVATION_ONLY_RESUME_LINE


def _observed_commit(text: str) -> str | None:
    """最新の観測再開記録が反映後の観測だけを残すとき、その実装commitを返す。  pyfltr: allow-comment"""
    lines = observation_record.latest_lines(text) or []
    prefix = "- 実装commit: "
    oids = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return oids[0] if _observation_only(text) and len(oids) == 1 else None


def _matches_observation(text: str, commit: str) -> bool:
    return _observed_commit(text) == commit


def deferred_commit(
    row: dict[str, Any], assigned: Container[str], entry: tuple[str, str | None, str, str], repository: str | None
) -> str | None:
    """延期WI（`processing`のまま公開する延期adoptのAWI）なら、最新の観測再開記録の実装commitを返す。

    延期WIは、割当内でmanifestの行が`commands: []`、同じリポジトリの`processing`のAWIで、
    最新の観測再開記録が反映後の観測だけを残すWIとする。`entry`は対象repo・種別・状態・本文。
    公開前検査（当回の統合報告の延期分との照合）と統合前のtrailer照合が同じ定義を使う。  pyfltr: allow-comment
    """
    repo, kind, state, text = entry
    if row["name"] not in assigned or row["commands"] or repo != repository or kind != "awi" or state != WI_STATE_PROCESSING:
        return None
    return _observed_commit(text)


def observed_deferred_wis(
    manifest: dict[str, Any], assigned: Container[str], tree: pathlib.Path, reviewed: str
) -> dict[str, tuple[str, str]]:
    """最新の観測再開記録の実装commitが承認HEADに含まれる延期の候補を、WI名から（状態、実装commit）で返す。

    割当内で`commands: []`の行、同じリポジトリのAWIで、最新の観測再開記録が反映後の観測だけを残すWIを対象とし、
    採用・不採用で終えたWIを除き、状態は問わない（`processing`でない候補を統合前に拒否するため）。
    原本の無いWIは含めない。  pyfltr: allow-comment
    """
    rows = {row["name"]: row for row in manifest["wis"] if row["name"] in assigned and not row["commands"]}
    notes = locations.private_notes_root()
    if not rows or not notes.is_dir():
        return {}
    found, _ = entries.read_named_entries(notes, [(name, name) for name in rows], target_repo=None)
    if not found:
        return {}
    repository = git_remote.resolve_repo_identifier(str(tree))
    result = {}
    for path, repo, text, state, kind in found:
        # 採用・不採用で終えたWIは延期にならないため、候補に含めない。  pyfltr: allow-comment
        if repo != repository or kind != "awi" or state in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            continue
        commit = _observed_commit(text)
        if commit is None or not _OID.fullmatch(commit):
            continue
        # 記録の実装commitが作業ツリーのリポジトリに無ければ、承認HEADに含まれないと判定する。  pyfltr: allow-comment
        known = git_command.run(["cat-file", "-e", f"{commit}^{{commit}}"], tree, capture_output=True, check=False)
        if known.returncode == 0 and lane_records.is_ancestor(tree, commit, reviewed):
            result[path.name] = (state, commit)
    return result


@dataclasses.dataclass(frozen=True)
class ObservationIntent:
    commit: str
    owner_id: str
    original_sha: str
    branch: str | None


@dataclasses.dataclass(frozen=True)
class ObservationFinalization:
    repository: str
    integrated_head: str
    base_branch: str
    intents: Mapping[str, ObservationIntent]
    operation_id: str
    receipts: Mapping[str, str]
    no_merge: bool
    legacy_started: datetime.datetime | None = None


@dataclasses.dataclass(frozen=True)
class _Update:
    original: bytes
    content: bytes
    removed_branch: str | None


def _integrated_merge_branch(commit: str, branch: str, tree: pathlib.Path, context: ObservationFinalization) -> bool:
    remote = (
        git_command.run(
            ["config", "--get", f"branch.{context.base_branch}.remote"], tree, capture_output=True, text=True, check=False
        ).stdout.strip()
        or "origin"
    )
    refs = {f"refs/heads/{branch}"}
    if remote != ".":
        refs.add(f"refs/remotes/{remote}/{branch}")
    head = [
        result.stdout.strip()
        for ref in sorted(refs)
        if (
            result := git_command.run(
                ["show-ref", "--verify", "--hash", ref], tree, capture_output=True, text=True, check=False
            )
        ).returncode
        == 0
    ]
    return bool(head) and all(
        lane_records.is_ancestor(tree, commit, oid) and lane_records.is_ancestor(tree, oid, context.integrated_head)
        for oid in head
    )


def _observation_wait(text: str) -> datetime.datetime | None:
    prefix = "- 観測できる最も早い時刻: "
    values = [
        line.removeprefix(prefix).strip() for line in observation_record.latest_lines(text) or [] if line.startswith(prefix)
    ]
    return applicable_cooldown_until(WI_TYPE_AWI, values[0]) if len(values) == 1 else None


def _metadata_update(
    notes: pathlib.Path,
    path: pathlib.Path,
    original: bytes,
    tree: pathlib.Path,
    context: ObservationFinalization,
    intent: ObservationIntent,
    now: datetime.datetime,
) -> _Update | None:
    text = original.decode("utf-8")
    parsed = frontmatter.parse_frontmatter(text)
    if (
        parsed is None
        or parsed[0].get("state") != WI_STATE_PROCESSING
        or entries.entry_type_of(path, text) != WI_TYPE_AWI
        or parse_target_repo(text) != context.repository
        or _observed_commit(text) != intent.commit
    ):
        return None
    data, body = parsed
    holder = lease.holder_of(data)
    if (
        holder is None
        or holder.id != intent.owner_id
        or not lease.owns(holder, os.environ, notes, path.name)
        or data.get("merge_branch") != intent.branch
    ):
        return None
    branch = intent.branch
    changed = False
    if branch:
        if not _integrated_merge_branch(intent.commit, branch, tree, context):
            return None
        for key in WI_MERGE_KEYS:
            data.pop(key, None)
        changed = True
    elif context.no_merge:
        return None
    earliest = _observation_wait(text)
    existing = applicable_cooldown_until(WI_TYPE_AWI, data.get("cooldown_until"))
    if earliest is not None and earliest > now and (existing is None or existing < earliest):
        waits.set_known_deadline(data, earliest.isoformat(), "反映後の観測の再開記録に記載された最も早い時刻")
        changed = True
    if not changed:
        return None
    return _Update(
        original,
        frontmatter.serialize_frontmatter(data, body).encode("utf-8"),
        branch,
    )


def _note_hash(content: bytes) -> str:
    canonical = frontmatter.normalize_newlines(content.decode("utf-8")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _same_legacy_owner_entry(notes: pathlib.Path, path: pathlib.Path, original: bytes, started: datetime.datetime) -> bool:
    parsed = frontmatter.parse_frontmatter(original.decode("utf-8"))
    if parsed is None:
        return False
    holder = lease.holder_of(parsed[0])
    if not isinstance(holder, lease.Owner) or holder.acquired < started or not lease.owns(holder, os.environ, notes, path.name):
        return False
    shallow = git_command.run(["rev-parse", "--is-shallow-repository"], notes, capture_output=True, text=True, check=False)
    if shallow.returncode != 0 or shallow.stdout.strip() != "false":
        return False
    relative = path.relative_to(notes).as_posix()
    observed = git_command.run(
        ["log", "--format=%H%x09%ct%x09%s", "--fixed-strings", "--grep=chore: transfer deferred owner(s) (", "--", relative],
        notes,
        capture_output=True,
        text=True,
        check=False,
    )
    if observed.returncode != 0:
        return False
    minimum = int(started.timestamp())
    transfers = []
    for line in observed.stdout.splitlines():
        oid, _, rest = line.partition("\t")
        stamp, _, subject = rest.partition("\t")
        if subject.startswith("chore: transfer deferred owner(s) (") and stamp.isdecimal() and int(stamp) >= minimum:
            transfers.append(oid)
    if len(transfers) != 1 or not _OID.fullmatch(transfers[0]):
        return False
    oid = transfers[0]
    receipt = git_command.run(["show", f"{oid}:{relative}"], notes, capture_output=True, check=False)
    parent = git_command.run(["show", f"{oid}^:{relative}"], notes, capture_output=True, check=False)
    if receipt.returncode != 0 or parent.returncode != 0 or _note_hash(receipt.stdout) != _note_hash(original):
        return False
    before = frontmatter.parse_frontmatter(parent.stdout.decode("utf-8"))
    if before is None:
        return False
    before_holder = lease.holder_of(before[0])
    owner_keys = {lease.KEY, lease.LEGACY_KEY}
    return (
        isinstance(before_holder, lease.Owner)
        and before_holder.kind is lease.Kind.DELEGATE
        and holder.kind in {lease.Kind.PROCESS_LOOP, lease.Kind.CONVERSATION}
        and {key: value for key, value in before[0].items() if key not in owner_keys}
        == {key: value for key, value in parsed[0].items() if key not in owner_keys}
        and before[1] == parsed[1]
    )


def freeze_observation_intents(
    notes: pathlib.Path, commits: Mapping[str, str], *, legacy_started: datetime.datetime | None = None
) -> dict[str, ObservationIntent]:
    """変更する原本を統合前の所有と内容に束縛する。旧版の受け渡しには元の所有移転の証拠も要る。  pyfltr: allow-comment"""
    result = {}
    for name, commit in sorted(commits.items()):
        path = unique_dated_entry_path(notes, name)
        if path is None or not path.is_file():
            continue
        original = path.read_bytes()
        text = original.decode("utf-8")
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is None or parsed[0].get("state") != WI_STATE_PROCESSING or _observed_commit(text) != commit:
            continue
        metadata, _ = parsed
        holder = lease.holder_of(metadata)
        branch = metadata.get("merge_branch")
        if (
            holder is None
            or not lease.owns(holder, os.environ, notes, path.name)
            or (branch is not None and not isinstance(branch, str))
            or (legacy_started is not None and not _same_legacy_owner_entry(notes, path, original, legacy_started))
        ):
            continue
        result[name] = ObservationIntent(commit, holder.id, _note_hash(original), branch)
    return result


def _receipt_branches(
    notes: pathlib.Path, context: ObservationFinalization, subject: str, ref: str
) -> dict[str, str | None] | None:
    history = git_command.run(
        ["log", "-2", "--format=%H%x09%s", "--fixed-strings", f"--grep={subject}", ref],
        notes,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    matches = [line.split("\t", 1)[0] for line in history if line.partition("\t")[2] == subject]
    if not matches:
        return None
    if len(matches) != 1 or not context.receipts:
        raise ValueError("延期adoptの私用ノートの保存記録を一意に確かめられない")
    result = {}
    commit = matches[0]
    for relative, output_sha in context.receipts.items():
        name = pathlib.PurePosixPath(relative).name
        intent = context.intents.get(name)
        if intent is None:
            raise ValueError(f"延期adoptの保存に統合入力に無いWIがある: {relative}")
        for ref, expected in ((commit + "^", intent.original_sha), (commit, output_sha)):
            stored = git_command.run(["show", f"{ref}:{relative}"], notes, capture_output=True, check=False)
            if stored.returncode != 0 or _note_hash(stored.stdout) != expected:
                raise ValueError(f"延期adoptの保存済み原本を確かめられない: {relative}")
        result[name] = intent.branch
    return result


def finalize_observation_metadata(
    notes: pathlib.Path,
    tree: pathlib.Path,
    context: ObservationFinalization,
    *,
    now: datetime.datetime,
    record_receipts: Callable[[dict[str, str]], None],
) -> dict[str, str | None]:
    """統合前に確かめた原本だけを更新し、終了前の再開では私用ノートの保存済みcommitを確認する。

    commitの前に入力に対応する出力のdigestを控え、commit直後で中断しても新しいマージ指定を読み直さない。
    別端末との競合でも原本が変わっていない場合だけ再送する。
    pyfltr: allow-comment
    """
    if not context.intents or not (notes / ".git").exists():
        return {}
    subject = f"chore: finalize deferred observation metadata ({context.operation_id})"
    with sync.DEFAULT_STORAGE.mutation(notes) as mutation:
        upstream = sync.has_remote(notes)
        if (finished := _receipt_branches(notes, context, subject, "@{u}" if upstream else "HEAD")) is not None:
            return finished
        if upstream and _receipt_branches(notes, context, subject, "HEAD") is not None:
            raise ValueError("延期adoptの保存が私用ノートの上流にない。未送信のcommitの状態を確かめてから同じ入力で再開する")
        sync.ensure_guarded_update_clean(notes)
        updates = {}
        for name, intent in context.intents.items():
            path = unique_dated_entry_path(notes, name)
            if path is None or not path.is_file():
                continue
            original = path.read_bytes()
            if _note_hash(original) != intent.original_sha or (
                context.legacy_started is not None
                and not _same_legacy_owner_entry(notes, path, original, context.legacy_started)
            ):
                continue
            if (update := _metadata_update(notes, path, original, tree, context, intent, now)) is not None:
                updates[path.relative_to(notes).as_posix()] = update
        if not updates:
            return {}

        def verify_upstream() -> None:
            for relative, update in updates.items():
                before = git_command.run(["show", f"@{{u}}:{relative}"], notes, capture_output=True, check=False)
                if before.returncode != 0 or _note_hash(before.stdout) != _note_hash(update.original):
                    raise ValueError(f"延期adoptの原本が変わった: {relative}。同じ入力で最終化をやり直す")

        record_receipts({relative: _note_hash(update.content) for relative, update in updates.items()})
        for relative, update in updates.items():
            (notes / relative).write_bytes(update.content)
        mutation.commit_guarded(subject, updates, verify_upstream)
        return {pathlib.PurePosixPath(relative).name: update.removed_branch for relative, update in updates.items()}


def integrating_deferred_wis(
    manifest: dict[str, Any],
    assigned: Container[str],
    tree: pathlib.Path,
    target_head: str,
    reviewed: str,
    published: str | None,
) -> set[str]:
    """統合前に、実装commitが承認HEADの統合範囲（統合先HEAD..承認HEAD）にある延期WIを返す。

    統合の時点では統合報告が無いため、WIの現在の原本で`deferred_commit`と同じ条件を判定する。
    未公開の延期の候補が`processing`でなければ、統合後の報告（`deferred_commit`）で拒否される前に、ここで拒否する。
    実装commitが公開済み（`published`は統合先branchの取得済み追跡refの先端）の候補は、冷却待ちでinboxへ戻した実装済みのWIなど
    今回の公開の延期ではないため、状態を問わない。未送信の前回分に続けて統合する延期は統合先にあっても未公開のため、拒否の対象に残す。
    原本の無いWIは延期WIと確定できないため含めない。  pyfltr: allow-comment
    """
    candidates = {
        name: (state, commit)
        for name, (state, commit) in observed_deferred_wis(manifest, assigned, tree, reviewed).items()
        if published is None or not lane_records.is_ancestor(tree, commit, published)
    }
    if idle := sorted(f"{name}（状態 {state}）" for name, (state, _) in candidates.items() if state != WI_STATE_PROCESSING):
        raise ValueError(
            "反映後の観測の再開記録を持ち、実装commitが承認HEADに含まれ未公開の延期の候補がprocessingでない: "
            + "、".join(idle)
            + "。延期として統合するなら`atk wi start-processing <ファイル名>`でprocessingにしてから"
            "同じlane integrateを再実行する。"
            "延期しないなら統合入力のmanifestから行を外す"
        )
    return {name for name, (_, commit) in candidates.items() if not lane_records.is_ancestor(tree, commit, target_head)}


def reported_deferred_problems(record: dict[str, Any], report: lane_report.LaneReport) -> list[str]:
    """`integrated`の報告の延期WIを公開前検査と同じ`deferred_commit`で照合し、WIごとの不一致を返す。

    公開担当の検査で初めて止まらないよう、報告の受理の時点でWIの現在の原本を照らす。
    所有登録に統合入力のmanifestが無い（手動統合を`--force`で整合させた）場合は、
    割当内の`commands: []`の行とみなす。  pyfltr: allow-comment
    """
    if report.phase != "integrated" or report.outcome is None or not report.outcome.deferred:
        return []
    integration = record.get("integration")
    state = integration.get("input") if isinstance(integration, dict) else None
    manifest = state.get("manifest") if isinstance(state, dict) else None
    assigned = set(record.get("wis") or [])
    if isinstance(manifest, dict):
        rows = {row["name"]: row for row in manifest["wis"]}
    else:
        rows = {item.awi: {"name": item.awi, "commands": []} for item in report.outcome.deferred}
        assigned |= set(rows)
    names = [item.awi for item in report.outcome.deferred]
    notes = locations.private_notes_root()
    found = []
    if notes.is_dir():
        found = entries.read_named_entries(notes, [(name, name) for name in names], target_repo=None)[0]
    texts = {path.name: (repo, kind, state, text) for path, repo, text, state, kind in found}
    repository = git_remote.resolve_repo_identifier(record["repo"])
    result = []
    for item in report.outcome.deferred:
        entry = texts.get(item.awi)
        if entry is None:
            result.append(f"{item.awi}: WIの原本をprivate-notesで見つけられない")
            continue
        row = rows.get(item.awi)
        if row is None or item.awi not in assigned or row["commands"]:
            result.append(f"{item.awi}: レーンの割当で統合入力のmanifestの行が`commands: []`ではない")
            continue
        if deferred_commit(row, assigned, entry, repository) != item.commit:
            result.append(_deferred_mismatch(item.awi, entry, repository, f"{item.commit}の1件"))
    return result


DEFERRED_PROBLEMS_REASON = "延期と報告したWIが、公開前検査と同じ延期WIの条件を満たさない"
DEFERRED_PROBLEMS_NEXT_ACTION = (
    "process-wiの「反映後の観測と効果記録」の書式で、再開区分を「反映後の観測だけが残る」、"
    "実装commitを報告の`outcome.deferred`のcommitとした`## 反映後の観測の再開記録`の原稿を作り、"
    "`atk wi edit <AWI> --append --body-file <原稿>`で保存してから、同じ報告を同じコマンドで出し直す"
)


def _deferred_mismatch(name: str, entry: tuple[str, str | None, str, str], repository: str | None, expected: str) -> str:
    """延期WIの条件（`deferred_commit`）を満たさないWIの、対象・状態・最新の観測再開記録の要約を返す。  pyfltr: allow-comment"""
    repo, kind, state, text = entry
    lines = observation_record.latest_lines(text) or []
    mode = next((line.strip() for line in lines if line.strip()), "なし")
    oids = [line.removeprefix("- 実装commit: ").strip() for line in lines if line.startswith("- 実装commit: ")]
    return (
        f"{name}: 対象repo {repo}（期待 {repository}）、種別 {kind}、状態 {state}、"
        f"最新の観測再開記録の再開区分「{mode}」（期待「{OBSERVATION_ONLY_RESUME_LINE}」）、"
        f"実装commit {', '.join(oids) or 'なし'}（期待 {expected}）"
    )


def integrating_deferred_problems(
    manifest: dict[str, Any],
    assigned: Container[str],
    processed: Container[str],
    tree: pathlib.Path,
    target_head: str,
    reviewed: str,
    published: str | None,
) -> tuple[list[str], list[str]]:
    """統合前に、統合範囲に`WI:` trailerを持つ`commands: []`の行のWIを、報告の受理と同じ延期WIの条件で照合する。

    戻り値は（処理を続けるWIの名前、延期WIの不一致）とする。

    統合の時点では報告の`outcome.deferred`が無いため、期待する実装commitは公開前検査の実送信範囲と同じ
    未公開の範囲（`published`..承認HEAD。追跡refが無ければ統合先HEADから）のcommitとし、
    最新の観測再開記録の実装commitがそこに無ければ不一致を返す。未送信の前回分に続けて統合する延期は、前回の実装commitを保てる。採用・不採用で終えたWI（採用後の修正）と
    原本の無いWIは延期WIと確定できないため照合しない。
    `processed`（当回の処置済みWI）に無く、最新の観測再開記録の再開区分が反映後の観測だけを残さないWIは、
    部分統合の後も処理を続けるWIとして延期の不一致と分けて返す。
    再開区分が反映後の観測だけを残す記録は、実装commitの行の数が不正でも延期の不一致として記録の内容を返す。
    公開前検査は採用済みでないWIのcommitの送信を拒否するため、どちらも統合前に止める。  pyfltr: allow-comment
    """
    rows = {row["name"]: row for row in manifest["wis"] if row["name"] in assigned and not row["commands"]}
    traced = wi_commits(tree, target_head, reviewed) if rows else {}
    names = [name for name in rows if traced.get(name)]
    notes = locations.private_notes_root()
    if not names or not notes.is_dir():
        return [], []
    found, _ = entries.read_named_entries(notes, [(name, name) for name in names], target_repo=None)
    texts = {path.name: (repo, kind, state, text) for path, repo, text, state, kind in found}
    repository = git_remote.resolve_repo_identifier(str(tree))
    start = published or target_head
    span = set(lane_records.git(tree, "rev-list", f"{start}..{reviewed}").splitlines())
    continuing = []
    result = []
    for name in names:
        if rows[name].get("partial_continue") is True:
            continue
        entry = texts.get(name)
        if entry is None or entry[2] in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            continue
        if name not in processed and not _observation_only(entry[3]):
            continuing.append(f"{name}（状態 {entry[2]}）")
        elif deferred_commit(rows[name], assigned, entry, repository) not in span:
            result.append(_deferred_mismatch(name, entry, repository, f"未公開の範囲（{start}..{reviewed}）のcommitの1件"))
    return continuing, result


CONTINUING_PROBLEMS_REASON = (
    "処置済みWI（processed_wis）に無く、最新の再開記録が「反映後の観測だけが残る」でもない`commands: []`の行のWI、"
    "つまり部分統合の後も処理を続けるWIの`WI:` trailerを持つcommitが統合範囲にある。"
    "公開前検査は採用済みでないWIのcommitの送信を拒否するため、このまま統合すると統合先を公開できない"
)
CONTINUING_PROBLEMS_NEXT_ACTION = (
    "当回で採否を決めるWIなら、manifestの行へ採否のcommandsを書いてprocessed_wisへ入れる。"
    "延期adoptなら、process-wiの「反映後の観測と効果記録」の書式で再開区分を「反映後の観測だけが残る」とした"
    "`## 反映後の観測の再開記録`を保存する。"
    "途中成果を送って処理を続けるなら、manifestの行に`partial_continue: true`（`commands: []`・`processed_wis`外）を宣言する。"
    "それ以外で処理を続けるなら、そのWIのcommitを承認HEADの統合範囲から外して再レビューし、新しいHEADの統合許可を取り直す。"
    "いずれも同じlane integrateを再実行する"
)


def wi_commits(work: pathlib.Path, base: str, candidate: str) -> dict[str, set[str]]:
    log = lane_records.git(work, "log", "-z", "--format=%H%x00%(trailers:key=WI,valueonly)", f"{base}..{candidate}")
    fields = iter(log.removesuffix("\0").split("\0")) if log else iter(())
    result: dict[str, set[str]] = {}
    for oid, trailers in zip(fields, fields, strict=True):
        for wi in filter(None, trailers.splitlines()):
            result.setdefault(wi, set()).add(oid)
    return result
