from __future__ import annotations

import argparse
import contextlib
import datetime
import pathlib

from agent_toolkit._atk import config_settings, git_sync, outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import (
    add,
    attachment_references,
    attachments,
    entries,
    filenames,
    frontmatter,
    lease,
    release_wait,
    sections,
    sync,
    waits,
)
from agent_toolkit._atk.wi.constants import (
    DETAILED_KEY,
    RECHECK_PROCEDURE_HEADING,
    WI_ACTIVE_STATES,
    WI_COOLDOWN_RECHECK_KEY,
    WI_OBSERVED_BY_KEY,
    WI_OBSERVES_BRANCH_KEY,
    WI_OBSERVES_KEY,
    WI_PRIORITY_KEY,
    WI_STATE_INBOX,
    WI_TYPE_AWI,
    priority_of,
)
from agent_toolkit._atk.wi.mutations.targets import resolve_active_targets
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import markdown_headings
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING, current_heading
from agent_toolkit._common.rejection import Check

_INHERITED_KEYS = ("target_branch", "kind")


def _rejected(reason: str, next_action: str) -> WebInputError:
    return WebInputError(Check.MISTAKE.explain(reason), next_action=next_action)


def _due(raw: str) -> str:
    try:
        parsed = datetime.datetime.fromisoformat(raw)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise _rejected(f"--atが時差付きのISO 8601ではない: {raw}", "--atを2027-01-06T09:00:00+09:00の形で指定する")
    return parsed.isoformat()


def _check_branch(target_repo: str, branch: str) -> None:
    """誤ったブランチの名前では公開を待たずに候補へ出るため、手元のリポジトリで確かめられる時は断る。
    pyfltr: allow-comment(判断の理由)
    """
    path = config_settings.repository_settings(check_paths=False, read_only=True).get(target_repo, {}).get("path")
    if path and pathlib.Path(path).is_dir() and not release_wait.base_known(pathlib.Path(path), branch):
        raise _rejected(
            f"--branchのブランチが{path}の取得済みのリモート追跡refにない: {branch}",
            "`git fetch`してから、`git branch -r`にあるブランチの名前を指定する",
        )


def _procedure(path: pathlib.Path) -> str:
    (text,) = add.read_body_files([str(path)])
    procedure = frontmatter.normalize_newlines(text).strip()
    if not procedure:
        raise _rejected(
            "--body-fileが空である", "未確認の完成条件（元の文のまま）、見る場所、操作、合格と不合格の基準を書いて再実行する"
        )
    return markdown_headings.nest_headings(procedure, 2)


def _body(name: str, original: str, procedure: str) -> str:
    quoted = [
        f"## {current_heading(heading)}\n\n" + "\n".join(lines).strip("\n")
        for heading, lines in markdown_headings.h2_section_bodies(original)
        if current_heading(heading).startswith(QUOTATION_HEADING) and any(line.strip() for line in lines)
    ]
    return "\n\n".join(
        [
            f"# 公開後の確認: {sections.title(original).lstrip('#').strip()}",
            f"`{name}`の完成条件のうち、公開後にしか確かめられないものを、期日に実際の結果で確かめる。\n"
            f"実装と、確かめ終えた条件は`{name}`の`## 処理結果`にある。",
            "## 反映内容と反映先\n\n変更はない。\n"
            "不合格なら、結果と直す内容をこの節に書き、このAWIで直す"
            "（手順は`agent-toolkit:process-wi/references/integration.md`「公開後の確認」）。",
            f"## {RECHECK_PROCEDURE_HEADING}\n\n{procedure}",
            f"## 完成条件\n\n- `{name}`の実装を含むバージョンで、「{RECHECK_PROCEDURE_HEADING}」の条件の全部を満たす。",
            *quoted,
        ]
    )


def split(
    private_notes: pathlib.Path,
    name: str,
    *,
    procedure: str,
    directory: pathlib.Path,
    due: str,
    now: datetime.datetime,
    branch: str | None = None,
) -> str:
    inbox = private_notes / WI_STATE_INBOX
    filenames.validate_filenames_only([name], inbox)
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(private_notes, push_pending=True) as mutation:
        (path,) = resolve_active_targets([name], inbox, inbox)
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        data, body = parsed if parsed is not None else ({}, "")
        if data.get("type") != WI_TYPE_AWI:
            raise _rejected(f"公開後の確認を分けられるのはAWIだけ: {path.name}", "AWIのファイル名を指定する")
        if frontmatter.is_observation(data):
            raise _rejected(
                f"公開後の確認のAWIから、さらに確認を分けることはできない: {path.name}",
                "まだ確かめられないなら`atk wi return-to-inbox <ファイル名> --cooldown-until <次の期日> "
                "--cooldown-reason <理由>`で期日を延ばす",
            )
        existing = data.get(WI_OBSERVED_BY_KEY)
        if isinstance(existing, str) and entries.is_active(private_notes, existing):
            save = (
                "未コミットの変更があるので、先に`atk wi commit`で保存する。"
                if git_sync.is_worktree_dirty(private_notes)
                else ""
            )
            raise _rejected(
                f"公開後の確認は`{existing}`へ分けてある: {path.name}",
                f"{save}条件を足すなら`atk wi edit {existing}`で本文を直す",
            )
        if branch is not None:
            _check_branch(str(data.get("target_repo")), branch)
        verify = lease.guard(private_notes, [path], claiming=False) if is_agent_environment() else None
        timestamp = filenames.timestamp_prefix(now)
        created_name = f"{timestamp}-{filenames.next_seq(private_notes, timestamp):03d}.md"
        created_body = _body(path.name, body, procedure)
        attached = attachment_references.changes(created_body, directory, inherited=attachments.paths(private_notes, path.name))
        created: dict[str, object] = {
            "target_repo": data.get("target_repo"),
            **{key: data[key] for key in _INHERITED_KEYS if key in data},
            # 確認を急ぐかは元のAWIと別に決まる。 pyfltr: allow-comment(判断の理由)
            **({WI_PRIORITY_KEY: "low"} if priority_of(data) == "low" else {}),
            "source": "check-after-release",
            "type": WI_TYPE_AWI,
            "state": WI_STATE_INBOX,
            DETAILED_KEY: True,
            WI_OBSERVES_KEY: path.name,
            "origin_awi": data.get("origin_awi") or [path.name],
            **({} if branch is None else {WI_OBSERVES_BRANCH_KEY: branch}),
            "depends_on": [path.name],
        }
        waits.set_known_deadline(created, due, "公開後の確認を始める期日")
        target = entries.entry_path(private_notes, created_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = frontmatter.serialize_frontmatter(created, "\n" + created_body + "\n")
        with attached.applied(private_notes, created_name) if attached is not None else contextlib.nullcontext():
            changed = _repoint(private_notes, path.name, created_name)
            frontmatter.write_entry_text(target, content)
        frontmatter.write_entry_text(path, frontmatter.serialize_frontmatter({**data, WI_OBSERVED_BY_KEY: created_name}, body))
        relatives = [item.relative_to(private_notes).as_posix() for item in (path, target, *changed)]
        if attached is not None:
            relatives += attached.relative_paths(private_notes)
        message = "chore: split 1 check after release"
        if verify is not None:
            mutation.commit_guarded(message, relatives, verify)
        else:
            mutation.commit(message, relatives)
    return created_name


def _repoint(private_notes: pathlib.Path, original: str, observing: str) -> list[pathlib.Path]:
    """`--recheck`で元のAWIの観測の結果を待つ後続を、確認のAWIにも依存させる。

    依存の判定（`readiness`）は`observed_by`をたどるため、書かなくても待つ。
    書くのは、`observed_by`を読まない旧バージョンのホストでも、元のAWIの採用だけで動き出さないようにするためである。
    pyfltr: allow-comment(判断の理由)
    """
    changed = []
    for path, _, text, _, _ in entries.iter_entries(private_notes, WI_ACTIVE_STATES, None, WI_TYPE_AWI, archive_states=()):
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is None:
            continue
        data, body = parsed
        depends_on = data.get("depends_on")
        if WI_COOLDOWN_RECHECK_KEY in data and isinstance(depends_on, list) and original in depends_on:
            data["depends_on"] = [*depends_on, observing]
            frontmatter.write_entry_text(path, frontmatter.serialize_frontmatter(data, body))
            changed.append(path)
    return changed


def cmd_check_after_release(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    name = split(
        private_notes,
        args.filename,
        procedure=_procedure(args.body_file),
        directory=pathlib.Path(args.body_file).expanduser().absolute().parent,
        due=_due(args.at),
        now=now,
        branch=args.branch,
    )
    outcome.report_success(f"公開後の確認を{name}へ分けた。{args.filename}は、残りの完成条件を満たせば採用できる")
    print(entries.entry_path(private_notes, name))
