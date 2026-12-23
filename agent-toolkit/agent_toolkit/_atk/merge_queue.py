"""渡された変更の列を返し、検証に合格した候補だけを統合先へ入れる。  pyfltr: allow-comment

列はprivate-notesの`merge_branch`を持つAWIで、別の保存先は持たない。
どこまで済んだかはGitとWIの状態だけで決めるため、途中で止まっても同じ操作の再実行が続きから終える。
候補を作る、検証に出す、壊れた変更を探す判断は、プロジェクトの手順書に従う担当が行う。
"""

from __future__ import annotations

import datetime
import os
import pathlib
import re
import subprocess
import tomllib
import typing
from collections.abc import Sequence

from agent_toolkit._atk import lane_deferred, lane_records, merge_preflight
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.wi import (
    branches,
    deferred_merge,
    entries,
    frontmatter,
    observation_record,
    readiness,
    sync,
    user_comment,
    waits,
)
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_MERGE_KEYS,
    WI_PRIORITY_KEY,
    WI_STATE_INBOX,
    WI_STATES,
    WI_TYPE_AWI,
    priority_of,
)
from agent_toolkit._atk.wi.mutations.transitions import transition_entries
from agent_toolkit._common import display_time, inherited_venv, process_tree
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_HEAD_LINE = re.compile(r"^先端: ([0-9a-f]{40})\s*$", re.MULTILINE)
_REVERT_LINE = re.compile(r"^取り消すcommit: [0-9a-f]{40}\b", re.MULTILINE)
_RETURN_HEADING = "## 列から戻した変更"
_CONTINUED = "続きの枝: `{branch}`"
_VERIFY_SECONDS = 3600
_OUTPUT_LENGTH = 3000
_ERROR_LENGTH = 1000

PASSED = 0
FAILED = 1
PENDING = 75
"""検証コマンドの終了コード。ほかの値は「判定できない」とする。  pyfltr: allow-comment"""


class Settings(typing.NamedTuple):
    verification: list[str]
    guide: str
    """列の担当の手順書。リポジトリの最上位からのパス。  pyfltr: allow-comment"""


class Entry(typing.TypedDict):
    branch: str
    head: str
    wis: list[str]
    priority: str
    revert: bool
    since: str
    returns: int
    """列から戻された回数。  pyfltr: allow-comment"""
    landed: bool
    """統合先に入ったが、WIの採用が残っている。  pyfltr: allow-comment"""


class Unfit(typing.TypedDict):
    branch: str
    wis: list[str]
    reason: str


class Queue(typing.TypedDict):
    base: str
    entries: list[Entry]
    unfit: list[Unfit]
    """このままでは入れられず、担当へ戻す変更。  pyfltr: allow-comment"""
    waiting: list[Unfit]
    """割り当て中・保留など、今は列の担当が触らない変更。  pyfltr: allow-comment"""


def settings(tree: pathlib.Path, commit: str) -> Settings | None:
    """`commit`の時点の列の設定を返す。列を使わないリポジトリではNone。  pyfltr: allow-comment

    候補でなく統合先のcommitから読み、候補が自分の検証を差し替えられないようにする。
    """
    if not lane_records.git(tree, "ls-tree", commit, "--", "pyproject.toml"):
        return None
    tables = tomllib.loads(lane_records.git(tree, "show", f"{commit}:pyproject.toml"))
    table = tables.get("tool", {}).get("agent-toolkit", {}).get("merge-queue")
    if table is None:
        return None
    verification, guide = table.get("verification"), table.get("guide")
    if (
        not isinstance(verification, list)
        or not verification
        or not all(isinstance(value, str) and value for value in verification)
        or not isinstance(guide, str)
        or not guide
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                "pyproject.tomlの[tool.agent-toolkit.merge-queue]には、verification（空でないargv配列）とguide（手順書のパス）が要る"
            )
        )
    return Settings(verification, guide)


def _fetch_base(tree: pathlib.Path, base_branch: str) -> str:
    lane_records.git(tree, "fetch", "--no-tags", "origin", f"refs/heads/{base_branch}")
    return lane_records.git(tree, "rev-parse", "FETCH_HEAD")


def _require_publisher(repository: str) -> None:
    # publisher_gateは常駐のコードを読み込み、常駐はこのモジュールを読み込む。  # pyfltr: allow-comment
    from agent_toolkit._atk import publisher_gate  # noqa: PLC0415

    publisher_gate.require_publisher(repository)


def _repository(tree: pathlib.Path) -> str:
    repository = git_remote.resolve_repo_identifier(str(tree))
    if not repository:
        raise ValueError("originから対象リポジトリを確定できない")
    return repository


def _recorded_head(text: str) -> str | None:
    """レビューを通した先端。やり直した引き渡しでは後の記録が有効である。  pyfltr: allow-comment"""
    heads = _HEAD_LINE.findall(text)
    return heads[-1] if heads else None


def _read(repository: str, base_branch: str) -> dict[str, list[tuple[str, str, str]]]:
    """枝ごとに、同じ統合先へ入れる未終了のAWIの名前・状態・本文を集める。  pyfltr: allow-comment"""
    registry = branches.registry()
    groups: dict[str, list[tuple[str, str, str]]] = {}
    notes = locations.private_notes_root()
    for path, repo, text, state, _ in entries.iter_entries(notes, WI_ACTIVE_STATES, repository, WI_TYPE_AWI, indexed=True):
        data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
        branch = str(data.get("merge_branch") or "").strip()
        if branch and branches.effective(text, repo, registry) in {None, base_branch}:
            groups.setdefault(branch, []).append((path.name, state, text))
    return groups


def waiting_branches(repository: str, base_branch: str) -> list[str]:
    """列の担当が扱う枝の名前。担当を起こすかを決めるため、通信せずにWIだけを読む。  pyfltr: allow-comment"""
    groups = {
        branch: rows
        for branch, rows in _read(repository, base_branch).items()
        if all(state == WI_STATE_INBOX for _, state, _ in rows)
    }
    if not groups:
        return []
    blocked = _waits(groups)
    return sorted(branch for branch, rows in groups.items() if not any(name in blocked for name, _, _ in rows))


def _waits(groups: dict[str, list[tuple[str, str, str]]]) -> dict[str, str]:
    """依存や冷却で待つWIと、その理由。反映後の観測の期日は、変更を入れるのを待つ理由ではない。  pyfltr: allow-comment"""
    names = [name for rows in groups.values() for name, _, text in rows if not deferred_merge.observation_only(text)]
    notes = locations.private_notes_root()
    index = entry_index.EntryIndex(notes, cache_path=entry_index.default_cache_path(), verify_content=True, save=False)
    rows, warnings = index.scan(WI_STATES)
    if warnings:
        raise ValueError(f"読めないWIがあるため、待ちを確かめられない: {'、'.join(map(str, warnings))}")
    cache: dict[str, str | None] = {}
    result = readiness.calculate_readiness(
        notes,
        None,
        snapshot=readiness.snapshot_from_index(rows, resolver_cache=cache),
        branch_settings=branches.registry(),
        resolver_cache=cache,
    )
    ready, reasons = set(result.ready), result.blocked_reasons
    return {name: reasons.get(name, "まだ始められない") for name in names if name not in ready}


def _unfit_reason(tree: pathlib.Path, base_branch: str, rows: Sequence[tuple[str, str, str]], tip: str) -> str | None:
    for name, _, text in rows:
        try:
            merge_preflight.preflight(text, tree, base_branch)
        except ValueError as error:
            return f"{name}: {error}"
        recorded = _recorded_head(text)
        if recorded is None:
            return f"{name}: レビューを通した先端（`先端: <完全OID>`の行）が本文にない"
        if recorded != tip:
            return f"{name}: 枝の先端{tip or '（枝がない）'}が、レビューを通した{recorded}と違う"
    return None


def queue(tree: pathlib.Path, base_branch: str) -> Queue:
    """入れる順（取り消し、`high`、古い順）に並べた列を返す。何も変えない。  pyfltr: allow-comment

    ほかの場所での取り消しやコメントを見落とさないよう、WIを同期してから読む。
    """
    repository = _repository(tree)
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(locations.private_notes_root(), push_pending=True):
        pass
    base = _fetch_base(tree, base_branch)
    groups = _read(repository, base_branch)
    result: Queue = {"base": base, "entries": [], "unfit": [], "waiting": []}
    if not groups:
        return result
    blocked = _waits(groups)
    listed = lane_records.git(tree, "ls-remote", "--refs", "origin", *(f"refs/heads/{branch}" for branch in groups))
    tips = {ref.removeprefix("refs/heads/"): oid for oid, _, ref in (line.partition("\t") for line in listed.splitlines())}
    for branch, rows in groups.items():
        names = sorted(name for name, _, _ in rows)
        if busy := [f"{name}（{state}）" for name, state, _ in rows if state != WI_STATE_INBOX]:
            result["waiting"].append({"branch": branch, "wis": names, "reason": f"割り当て中か保留: {'、'.join(busy)}"})
            continue
        recorded = {_recorded_head(text) for _, _, text in rows}
        head = recorded.pop() if len(recorded) == 1 else None
        landed = head is not None and _contains(tree, branch, head, base, tips)
        if not landed:
            if waits := [f"{name}（{blocked[name]}）" for name in names if name in blocked]:
                result["waiting"].append({"branch": branch, "wis": names, "reason": f"待ちがある: {'、'.join(waits)}"})
                continue
            if (reason := _unfit_reason(tree, base_branch, rows, tips.get(branch, ""))) is not None:
                result["unfit"].append({"branch": branch, "wis": names, "reason": reason})
                continue
        assert head is not None
        texts = [text for _, _, text in rows]
        result["entries"].append(
            {
                "branch": branch,
                "head": head,
                "wis": names,
                "priority": "high" if any(_priority(text) == "high" for text in texts) else "normal",
                "revert": any(_REVERT_LINE.search(text) for text in texts),
                "since": min(names),
                "returns": max(text.count(_RETURN_HEADING) for text in texts),
                "landed": landed,
            }
        )
    result["entries"].sort(key=lambda item: (not item["landed"], not item["revert"], item["priority"] != "high", item["since"]))
    return result


def _priority(text: str) -> str:
    return priority_of((frontmatter.parse_frontmatter(text) or ({}, ""))[0])


def _contains(tree: pathlib.Path, branch: str, head: str, base: str, tips: dict[str, str]) -> bool:
    """`head`が統合先に入っているか。手元にない先端は枝から取得する。  pyfltr: allow-comment"""
    if git_command.run(["cat-file", "-e", f"{head}^{{commit}}"], tree, capture_output=True, check=False).returncode:
        if tips.get(branch) != head:
            return False
        lane_records.git(tree, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
    return lane_records.is_ancestor(tree, head, base)


def _verify_merges(tree: pathlib.Path, base: str, candidate: str, heads: set[str]) -> None:
    """`base`から候補までが、`heads`を競合なしに自動でmergeしたcommitだけで出来ていることを確かめる。  pyfltr: allow-comment"""
    current = candidate
    while current != base:
        if current in heads and lane_records.is_ancestor(tree, base, current):
            break
        parents = lane_records.git(tree, "show", "-s", "--format=%P", current).split()
        if len(parents) != 2 or parents[1] not in heads:
            raise ValueError(
                Check.AUTHORITY.explain(
                    f"候補に、渡された枝のmergeでないcommitがある: {current}。"
                    "最新の統合先から、渡された枝を1本ずつ`git merge --no-ff`して作り直す"
                )
            )
        merged = git_command.run(["merge-tree", "--write-tree", *parents], tree, capture_output=True, text=True, check=False)
        expected = merged.stdout.partition("\n")[0]
        if merged.returncode or expected != lane_records.git(tree, "rev-parse", f"{current}^{{tree}}"):
            raise ValueError(
                Check.AUTHORITY.explain(
                    f"候補のmerge {current}の中身が、Gitの自動のmergeと違う。競合を直した変更は入れず、担当へ戻す"
                )
            )
        current = parents[0]
    if left := [head for head in sorted(heads) if not lane_records.is_ancestor(tree, head, candidate)]:
        raise ValueError(Check.MISTAKE.explain(f"入れると指定した枝の先端が候補にない: {'、'.join(left)}"))


def _verify_wis(tree: pathlib.Path, base: str, candidate: str, names: set[str]) -> None:
    """列から外した変更のcommitが、別の枝に含まれて入ることを防ぐ。  pyfltr: allow-comment"""
    traced = lane_deferred.wi_commits(tree, base, candidate)
    if extra := sorted(traced.keys() - names):
        raise ValueError(
            Check.AUTHORITY.explain(
                f"入れると指定していないWIのcommitが候補にある: {'、'.join(extra)}。そのcommitを含む枝も候補から外す"
            )
        )


def verify(tree: pathlib.Path, argv: list[str], candidate: str) -> None:
    """検証コマンドが合格を返さなければ、判定と出力を付けて止める。  pyfltr: allow-comment"""
    environment = os.environ.copy()
    # 担当の会話から引き継いだ配布版のコードでなく、候補のコードで検証する。  # pyfltr: allow-comment
    inherited_venv.strip_inherited_venv(environment)
    inherited_venv.strip_distribution_pythonpath(environment, keep_under=tree)
    try:
        completed = process_tree.run_with_timeout(
            [*argv, candidate],
            cwd=tree,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_VERIFY_SECONDS,
        )
        code = completed.returncode
        # 失敗の説明がある標準出力を、標準エラーの待機の案内が押し出さないようにする。  # pyfltr: allow-comment
        output = f"{completed.stdout.strip()[-_OUTPUT_LENGTH:]}\n{completed.stderr.strip()[-_ERROR_LENGTH:]}".strip()
    except (OSError, subprocess.SubprocessError) as error:
        code, output = None, str(error)
    if code == PASSED:
        return
    judged = {FAILED: "不合格", PENDING: "まだ終わっていない"}.get(-1 if code is None else code, "判定できない")
    raise ActionableError(
        f"候補{candidate}の検証は「{judged}」（終了{code}）。\n{output}",
        next_action="同じ引数で再実行し、続きを待つ"
        if code == PENDING
        else "出力の失敗を読み、不合格なら変更を直すか担当へ戻す。判定できない時は、理由を取り除いてから同じ引数で再実行する",
    )


def land(tree: pathlib.Path, base_branch: str, *, base: str, chosen: Sequence[str]) -> dict[str, typing.Any]:
    """作業ツリーのHEADを、条件が全部そろう時だけ統合先へ入れ、入れたWIを採用にする。  pyfltr: allow-comment"""
    repository = _repository(tree)
    _require_publisher(repository)
    candidate = lane_records.git(tree, "rev-parse", "HEAD")
    if lane_records.git(tree, "status", "--porcelain"):
        raise ValueError(Check.MISTAKE.explain("候補の作業ツリーに未commitの変更がある"))
    items = _chosen(queue(tree, base_branch), chosen)
    pushed = False
    if any(not item["landed"] for item in items):
        tip = _fetch_base(tree, base_branch)
        if tip != base:
            raise ActionableError(
                f"{base_branch}が{base}から{tip}へ進んだ。入れていない",
                next_action=f"{tip}から候補を作り直し、検証からやり直す",
            )
        if (config := settings(tree, base)) is None:
            raise ValueError(Check.AUTHORITY.explain("このリポジトリは列を使う設定がない（[tool.agent-toolkit.merge-queue]）"))
        _verify_merges(tree, base, candidate, {item["head"] for item in items})
        _verify_wis(tree, base, candidate, {name for item in items for name in item["wis"]})
        verify(tree, config.verification, candidate)
        # 検証を待つ間に、取り消し・コメント・枝の更新があった変更は入れない。  # pyfltr: allow-comment
        if _chosen(queue(tree, base_branch), chosen) != items:
            raise ActionableError(
                "検証の間に、入れる変更のWIか枝が変わった。入れていない",
                next_action="列の一覧を読み直し、残る変更で候補を作り直す",
            )
        ref = f"refs/heads/{base_branch}"
        lane_records.git(tree, "push", "--no-follow-tags", f"--force-with-lease={ref}:{base}", "origin", f"{candidate}:{ref}")
        pushed = True
    settled = _settle(tree, repository, base_branch, items)
    left = [problem for item in items if (problem := _delete_branch(tree, item)) is not None]
    if (problem := _advance_checkout(tree, base_branch)) is not None:
        left.append(problem)
    return {"landed": candidate, "pushed": pushed, **settled, "warnings": left}


def _delete_branch(tree: pathlib.Path, item: Entry) -> str | None:
    """役目を終えた一時ブランチを、先端が渡された時のままの時だけ消す。残した理由を返す。  pyfltr: allow-comment"""
    ref = f"refs/heads/{item['branch']}"
    try:
        if lane_records.git(tree, "ls-remote", "--refs", "origin", ref):
            lane_records.git(tree, "push", "--no-verify", f"--force-with-lease={ref}:{item['head']}", "origin", f":{ref}")
    except (ValueError, subprocess.SubprocessError) as error:
        return f"一時ブランチ{item['branch']}を消せない: {error}"
    return None


def _advance_checkout(tree: pathlib.Path, base_branch: str) -> str | None:
    """次のレーンが最新から始まるよう、このホストの統合先を進める。進められない理由を返す。  pyfltr: allow-comment"""
    checkout = next((path for path, branch in lane_records.worktrees(tree).items() if branch == base_branch), None)
    if checkout is None:
        return None
    target = pathlib.Path(checkout)
    try:
        with lane_records.target_locked({"common_dir": lane_records.common(target)}, base_branch):
            tip = _fetch_base(target, base_branch)
            if not lane_records.is_ancestor(target, tip, "HEAD"):
                lane_records.git(target, "merge", "--ff-only", tip)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"{target}の{base_branch}を進められない（公開は済んでいる）: {error}"
    return None


def _chosen(current: Queue, chosen: Sequence[str]) -> list[Entry]:
    known = {item["branch"]: item for item in current["entries"]}
    if not chosen or len(set(chosen)) != len(chosen):
        raise ValueError(Check.MISTAKE.explain("入れる枝を重複なく1本以上指定する"))
    if missing := [branch for branch in chosen if branch not in known]:
        reasons = {item["branch"]: item["reason"] for item in (*current["unfit"], *current["waiting"])}
        raise ValueError(
            Check.AUTHORITY.explain(
                "列にない枝は入れない: " + "、".join(f"{branch}（{reasons.get(branch, '列にない')}）" for branch in missing)
            )
        )
    return [known[branch] for branch in chosen]


def _settle(tree: pathlib.Path, repository: str, base_branch: str, items: Sequence[Entry]) -> dict[str, typing.Any]:
    """統合先に入ったWIを終える。反映後の観測が残るWIは、枝の指定だけを外して観測を待たせる。  pyfltr: allow-comment"""
    notes = locations.private_notes_root()
    integrated = _fetch_base(tree, base_branch)
    if outside := [item["branch"] for item in items if not lane_records.is_ancestor(tree, item["head"], integrated)]:
        raise ValueError(f"統合先に入っていない枝がある: {'、'.join(outside)}")
    names = [name for item in items for name in item["wis"]]
    observed = [
        name for name in names if deferred_merge.observation_only(entries.entry_path(notes, name).read_text(encoding="utf-8"))
    ]
    adopted = [name for name in names if name not in observed]
    now = datetime.datetime.now().astimezone()
    with sync.local_save(False):
        if adopted:
            transition_entries(
                notes,
                action="adopt",
                filenames=adopted,
                now=now,
                note=f"検証に合格し、{base_branch}へ入った（{integrated[:10]}までに反映）。",
                actor_is_agent=True,
                target_repo=repository,
                local_worktree=tree,
            )
        if observed:
            _edit(
                observed,
                f"chore: 反映後の観測だけが残る{len(observed)}件の枝の指定を外す",
                _await_observation,
            )
    return {"adopted": adopted, "observing": observed}


def _await_observation(data: dict[str, object], body: str) -> tuple[dict[str, object], str]:
    """再開記録に書かれた最も早い時刻まで、観測のWIを始めないようにする。  pyfltr: allow-comment"""
    value = observation_record.read(frontmatter.serialize_frontmatter(data, body))
    earliest = readiness.applicable_cooldown_until(WI_TYPE_AWI, value.earliest) if value is not None else None
    existing = readiness.applicable_cooldown_until(WI_TYPE_AWI, data.get("cooldown_until"))
    if earliest is not None and earliest > datetime.datetime.now(datetime.UTC) and (existing is None or existing < earliest):
        waits.set_known_deadline(data, earliest.isoformat(), "反映後の観測の再開記録に記載された最も早い時刻")
    return data, body


def return_entry(tree: pathlib.Path, base_branch: str, *, branch: str, reason: str) -> dict[str, typing.Any]:
    """変更を列から外し、枝と理由を書いて`high`で`inbox`へ残す。  pyfltr: allow-comment

    次のレーンが同じ枝から続けるため、枝は消さない。
    """
    if not reason.strip():
        raise ValueError(Check.MISTAKE.explain("戻す理由を書く"))
    _require_publisher(_repository(tree))
    current = queue(tree, base_branch)
    heads = {item["branch"]: item for item in current["entries"]}
    if (entry := heads.get(branch)) is not None and entry["landed"]:
        raise ValueError(Check.AUTHORITY.explain(f"{branch}は統合先に入っている。戻さず、landで採用を終える"))
    found: dict[str, list[str]] = {item["branch"]: item["wis"] for item in (*current["entries"], *current["unfit"])}
    if branch not in found:
        raise ValueError(Check.MISTAKE.explain(f"列にない枝は戻せない: {branch}"))
    stamp = display_time.format_display_time_with_offset(datetime.datetime.now().astimezone().replace(microsecond=0))

    def update(data: dict[str, object], body: str) -> tuple[dict[str, object], str]:
        section = (
            f"{_RETURN_HEADING}（{stamp}）\n\n{reason.strip()}\n\n"
            f"{_CONTINUED.format(branch=branch)}（`origin`に残してある。この枝から直し、レビューと検証を受けて渡し直す）\n"
        )
        # ユーザーコメントは本文の最後の節でなければ読めない。  # pyfltr: allow-comment
        before, comment = user_comment.split_before_user_comment(body)
        return {**data, WI_PRIORITY_KEY: "high"}, f"{before.rstrip()}\n\n{section}{comment and f'\n{comment}'}"

    with sync.local_save(False):
        _edit(found[branch], f"chore: {len(found[branch])}件を列から担当へ戻す", update, branch=branch)
    return {"returned": found[branch], "returns": (entry["returns"] if entry else 0) + 1}


def _edit(
    names: Sequence[str],
    subject: str,
    update: typing.Callable[[dict[str, object], str], tuple[dict[str, object], str]],
    *,
    branch: str | None = None,
) -> None:
    """`merge_branch`を外す変更を、全件まとめて1つのcommitで保存する。  pyfltr: allow-comment"""
    notes = locations.private_notes_root()
    with sync.DEFAULT_STORAGE.mutation(notes, push_pending=True) as mutation:
        updated: dict[pathlib.Path, str] = {}
        for name in names:
            path = entries.entry_path(notes, name)
            data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
            if data.get("state") != WI_STATE_INBOX or (branch is not None and data.get("merge_branch") != branch):
                raise ActionableError(f"{name}の状態か枝が変わった", next_action="列の一覧を読み直してやり直す")
            data, body = update(dict(data), body)
            for key in WI_MERGE_KEYS:
                data.pop(key, None)
            updated[path] = frontmatter.serialize_frontmatter(data, body)
        # 途中の1件で止まっても一部だけを書き換えないよう、全件を確かめてから書く。  # pyfltr: allow-comment
        for path, text in updated.items():
            path.write_text(text, encoding="utf-8")
        mutation.commit(subject, [str(path.relative_to(notes)) for path in updated])


def was_returned(text: str, branch: str, head: str) -> bool:
    """`head`で渡した枝が、その後に列から戻されたか。  pyfltr: allow-comment"""
    return text.rfind(_CONTINUED.format(branch=branch)) > max(
        (m.start() for m in _HEAD_LINE.finditer(text) if m[1] == head), default=-1
    )
