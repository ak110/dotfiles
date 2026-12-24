from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from agent_toolkit import wait_ci
from agent_toolkit._atk import (
    lane_cleanup,
    lane_merge_preflight,
    lane_publication,
    lane_records,
    wait_ci_forge,
    wait_ci_records,
)
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.outcome import report_failure, report_warning
from agent_toolkit._atk.wi import deferred_merge, entries, frontmatter
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_STATES
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
_RERUN = "同じコマンドを再実行する（済んだ工程は繰り返さない）"
# Claude Codeの背景実行の上限（7200秒）より先に、待機の結果を返す。 pyfltr: allow-comment(外部制約)
_CI_TIMEOUT = 6600.0
_CI_QUERY_TIMEOUT = 60.0
_PASSED_CI = frozenset({wait_ci.EXIT_SUCCESS, wait_ci.EXIT_NO_CI_CONFIG, wait_ci.EXIT_CI_EXCLUDED})
_CI_PREFIX = "ci-candidate/"
_TEMPORARY_PREFIXES = (_CI_PREFIX, "handoff/")
_SETTLED_STATES = frozenset({WI_STATE_ADOPTED, WI_STATE_REJECTED})
_RECORDED_OID = re.compile(r"(?<![0-9a-f])[0-9a-f]{10,40}(?![0-9a-f])")


class _Stopped(Exception):
    def __init__(self, stage: str) -> None:
        super().__init__(stage)
        self.stage = stage


class _Publication:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.work: pathlib.Path = args.work_dir.resolve(strict=True)
        self.path: pathlib.Path = args.record.resolve()
        self.ref = f"refs/heads/{args.destination or args.branch}"
        target: dict[str, Any] = {
            "repository": args.repository,
            "ref": self.ref,
            "base": args.base,
            "candidate": args.candidate,
        }
        if self.path.exists():
            self.state: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            if self.state["wis"] is None:
                self.state.update(target)
            elif {key: self.state.get(key) for key in target} != target:
                raise ValueError(
                    Check.AUTHORITY.explain(f"記録{self.path}は別の公開を示す。別の候補の公開には新しい記録先を指定する")
                )
        else:
            self.state = {**target, "wis": None, "pushed": False, "lanes": {}, "ci_exit": None}
        for record in args.lane_record:
            if str(record.resolve()) not in self.state["lanes"]:
                registered = lane_records.registered_path(record)
                self.state["lanes"][str(registered)] = {"removed": False}
        self.save()

    @property
    def baseline(self) -> pathlib.Path:
        return self.path.with_name(f"{self.path.stem}.ci-baseline.json")

    def save(self) -> None:
        lane_records.save(self.path, self.state)

    def _sent(self) -> bool:
        head = git_remote.remote_ref_head(self.work, "origin", self.ref, timeout=lane_records.TIMEOUT)
        return head == self.args.candidate

    def push(self) -> None:
        if self.state["pushed"]:
            return
        sent = False
        if self.state["wis"] is None:
            try:
                self.state["wis"] = lane_publication.check(self.args)["wis"]
            except _ERRORS as error:
                lane_publication.report_check_failure(error)
                raise _Stopped("check") from error
            self.save()
        else:
            try:
                sent = self._sent()
            except _ERRORS as error:
                report_failure(
                    f"公開先の先端を照会できない: {error}", next_action=for_error(error, hint=f"直した後は、{_RERUN}")
                )
                raise _Stopped("push") from error
        if not sent:
            if not self.args.skip_ci and (code := self._wait_ci("--write-baseline", *self._ci_target())):
                report_failure(f"push前のCIの記録を作れない（wait-ciが終了{code}）", next_action=f"上の診断を解消し、{_RERUN}")
                raise _Stopped("baseline")
            self._send()
        self.state["pushed"] = True
        self.save()

    def _send(self) -> None:
        expected = "" if self.args.destination_absent else self.args.base
        target = [f"--force-with-lease={self.ref}:{expected}", "origin", f"{self.args.candidate}:{self.ref}"]
        for options in (["--dry-run", "--porcelain"], []):
            error = ""
            try:
                result = git_command.run(
                    ["push", "--no-follow-tags", *options, *target], self.work, capture_output=True, text=True, check=False
                )
                if result.returncode:
                    error = f"git pushが終了{result.returncode}: {result.stdout.strip()}\n{result.stderr.strip()}"
                elif not options and not self._sent():
                    error = "送信後の公開先の先端が候補と一致しない"
            except _ERRORS as failure:
                error = str(failure)
            if error:
                report_failure(
                    f"候補を送信できない{'（dry-run）' if options else ''}: {error}",
                    next_action=f"診断を解消し、{_RERUN}。公開先が進んでいたら、取り込んだ候補を検収し直し、新しい記録先で公開する",
                )
                raise _Stopped("push")

    def reclaim(self) -> None:
        for name, lane in self.state["lanes"].items():
            path = pathlib.Path(name)
            if lane["removed"]:
                continue
            reason = None
            if path.exists():
                try:
                    result = lane_cleanup.cleanup(lane_records.caller_sessions(None), target=path, early=True)
                    reason = "、".join(entry["reason"] for entry in (*result["retained"], *result["recovered"])) or None
                except (*_ERRORS, ManagedTempError) as error:
                    reason = str(error)
            self.state["lanes"][name] = {"removed": reason is None, **({} if reason is None else {"reason": reason})}
            self.save()

    def _ci_target(self) -> tuple[str, ...]:
        return (
            *("--repo", self.args.repository, "--forge", self.args.forge, "--ref", self.ref),
            *("--source-ref", self.args.candidate, "--sha", self.args.candidate),
        )

    def _wait_ci(self, mode: str, *options: str) -> int:
        with contextlib.chdir(self.work), contextlib.redirect_stdout(sys.stderr):
            return wait_ci.main([mode, str(self.baseline), *options])

    def wait(self) -> None:
        pipeline = self.args.pipeline_id
        waited = self.state["ci_exit"] in _PASSED_CI and pipeline in (None, self.state.get("pipeline_id"))
        if self.args.skip_ci or waited:
            return
        options = () if pipeline is None else ("--pipeline-id", str(pipeline))
        code = self._wait_ci("--baseline", "--sha", self.args.candidate, "--timeout", str(self.args.ci_timeout), *options)
        if pipeline is not None:
            self.state["pipeline_id"] = pipeline
        self.state["ci_exit"] = code
        self.save()
        if code not in _PASSED_CI:
            report_failure(
                f"CIの成功を確認できない（wait-ciが終了{code}）",
                next_action="上のwait-ciの出力の`次の操作`に従い、失敗は`agent-toolkit:publish-changes/SKILL.md`「CI失敗の証拠と対処」で処置する。"
                f"待機を続ける時は{_RERUN}",
            )
            raise _Stopped("ci")


def _records_head(body: str, head: str) -> bool:
    return any(head.startswith(oid) for oid in _RECORDED_OID.findall(body))


def _contains(work: pathlib.Path, branch: str, head: str, candidate: str) -> bool:
    if git_command.run(["cat-file", "-e", f"{head}^{{commit}}"], work, capture_output=True, check=False).returncode:
        lane_records.git(work, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
    if lane_records.is_ancestor(work, head, candidate):
        return True
    if lane_records.git(work, "rev-list", "--merges", "--max-count=1", f"{candidate}..{head}"):
        return False
    return not any(line.startswith("+") for line in lane_records.git(work, "cherry", candidate, head).splitlines())


def _ci_in_use(args: argparse.Namespace, work: pathlib.Path, branch: str, head: str) -> str | None:
    try:
        forge, repository = wait_ci_forge._resolve_forge(args.forge, args.repository, work)
        runs = wait_ci_forge._default_run_list_fn(forge, repository, f"refs/heads/{branch}", _CI_QUERY_TIMEOUT)(head)
    except (*_ERRORS, wait_ci_records.RunListError) as error:
        return f"判定不能（CIの状態を照会できない: {error}）"
    if not runs:
        return "判定不能（先端のCIの記録がない）"
    if any(run["status"] != "completed" for run in runs):
        return "使用中（CIが未完了）"
    return None


def _released_handoff(args: argparse.Namespace, work: pathlib.Path, branch: str, head: str) -> str | None:
    missing = "判定不能（対応するWIがない。引き渡しの途中の場合がある）"
    if not branch.startswith("handoff/lane-") or not branch.endswith(f"-{head}"):
        return missing
    hint = f"gh run list --branch {branch}"
    try:
        forge, repo = wait_ci_forge._resolve_forge(args.forge, args.repository, work)
        runs = wait_ci_forge._default_run_list_fn(forge, repo, f"refs/heads/{branch}", _CI_QUERY_TIMEOUT)(head)
    except (*_ERRORS, wait_ci_records.RunListError) as error:
        return f"判定不能（CIの照会失敗: {error}。{hint}）"
    ids = "、".join(str(run.get("databaseId", "?")) for run in runs)
    hint = f"CI: {ids or hint}。WI候補は git log -1 --format=%B {head} のWI欄を確認"
    if not runs or any(run["status"] != "completed" or run.get("conclusion") != "success" for run in runs):
        return f"{missing}。CI未完了か成功を確認できない。{hint}"
    if not lane_records.is_ancestor(work, head, args.candidate):
        return f"未統合（先端を公開していない）。{hint}"
    notes = locations.private_notes_root()
    since = int(lane_records.git(work, "show", "-s", "--format=%ct", head)) - 86400
    history = lane_records.git(
        notes, "log", f"--since=@{since}", "--format=", "--name-only", f"-Smerge_branch: {branch}", "--", "20*/*/*.md"
    )
    names = {pathlib.Path(path).name for path in history.splitlines() if path}
    if not names:
        return f"{missing}。{hint}"
    found, _ = entries.read_named_entries(notes, [(name, name) for name in sorted(names)], target_repo=args.repository)
    if {path.name for path, *_ in found} != names:
        return f"判定不能（引き渡したWIを照合できない: {'、'.join(sorted(names))}）。{hint}"
    for path, _, text, state, kind in found:
        data, body = frontmatter.parse_frontmatter(text) or ({}, "")
        observed = deferred_merge.observed_commit(text)
        if (
            kind != "awi"
            or state not in {WI_STATE_PROCESSING, *_SETTLED_STATES}
            or data.get("merge_branch")
            or not observed
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", observed)
            or not lane_records.is_ancestor(work, observed, head)
            or not body.rpartition("\n先端: ")[2].startswith(f"{head}\nCI: ")
        ):
            return f"判定不能（{path.name}の引き渡し終了を確認できない）。{hint}"
    return None


def _retention_reason(
    args: argparse.Namespace, work: pathlib.Path, branch: str, head: str, group: list[tuple[str, str, str]]
) -> str | None:
    ci_branch = branch.startswith(_CI_PREFIX)
    if not group and not ci_branch:
        return _released_handoff(args, work, branch, head)
    if unsettled := [f"{name}（{state}）" for name, state, _ in group if state not in _SETTLED_STATES]:
        return f"使用中（処置を終えていないWI: {'、'.join(unsettled)}）"
    if not all(_records_head(body, head) for _, _, body in group):
        return f"判定不能（先端{head[:12]}がWIの記録と違い、別の作業が使っている場合がある）"
    if not _contains(work, branch, head, args.candidate):
        return "未統合（公開した候補に入っていないcommitがある）"
    return _ci_in_use(args, work, branch, head) if ci_branch or branch.startswith("handoff/") else None


def _remove_published_branches(publication: _Publication) -> None:
    args, work = publication.args, publication.work
    if args.destination and args.destination != args.branch:
        return
    lane_publication._check_origin(work, args.repository, args.branch)
    shared = lane_merge_preflight.shared_branches(work, args.branch, args.repository)
    listed = lane_records.git(work, "ls-remote", "--heads", "origin")
    heads = {ref.removeprefix("refs/heads/"): oid for oid, ref in (line.split("\t") for line in listed.splitlines())}
    if heads.get(args.branch) != args.candidate:
        return
    groups: dict[str, list[tuple[str, str, str]]] = {name: [] for name in heads if name.startswith(_TEMPORARY_PREFIXES)}
    for path, _, text, state, _ in entries.iter_entries(
        locations.private_notes_root(),
        WI_STATES,
        args.repository,
        "awi",
        archive_states=WI_STATES,
        archive_filter=lambda _, row: str(row.metadata.get("merge_branch", "")).strip() in heads,
    ):
        data, body = frontmatter.parse_frontmatter(text) or ({}, "")
        branch = str(data.get("merge_branch", "")).strip()
        if branch in heads:
            groups.setdefault(branch, []).append((path.name, state, body))
    retained: list[str] = []
    for branch, group in sorted(groups.items()):
        if branch in shared or branch.startswith("release/"):
            continue
        head = heads[branch]
        ref = f"refs/heads/{branch}"
        try:
            if (reason := _retention_reason(args, work, branch, head, group)) is None:
                lane_records.git(work, "push", "--no-follow-tags", f"--force-with-lease={ref}:{head}", "origin", f":{ref}")
        except _ERRORS as error:
            reason = f"判定不能（照合か削除の失敗: {error}）"
        if reason is not None:
            retained.append(f"- {branch}: {reason}")
    if retained:
        report_warning(
            f"一時branchを{len(retained)}件残した:\n" + "\n".join(retained),
            next_action="「使用中」と「未統合」は操作が要らない（次の公開で自動で判定し直す）。"
            "「判定不能」が続くものだけ、理由の示すWIかCIを確かめる",
        )


def _run(publication: _Publication) -> str | None:
    try:
        publication.push()
        publication.reclaim()
        publication.wait()
        publication.reclaim()
        try:
            _remove_published_branches(publication)
        except _ERRORS as error:
            report_warning(
                f"一時branchを照合できない: {error}",
                next_action=for_error(error, hint="直さなくても、次の公開が自動で照合し直します"),
            )
    except _Stopped as stopped:
        return stopped.stage
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script publish-candidate",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="公開前の照合、push、レーンの回収、CIの待機を続けて行い、結果のJSONを1行返す。\n"
        "終了0は全工程の完了、1は途中の停止（stopped_atが止まった工程を示す）。直した後に同じ引数で再実行すると、続きから進む。\n"
        "結果のci_exitは、0がCIの成功、5がCI定義なし、8がCI実行対象外で、どれも完了として扱う（5と8は手元の検証の成功と組で受理する）。",
        epilog="実行例（取得済みのorigin/<branch>から、統合先と同じbranchへ送る）:\n"
        "  atk run-script publish-candidate -- --work-dir <作業ツリー> --repository <ホスト/所有者/名前> --branch <branch> "
        "--base <origin/<branch>の完全OID> --candidate <公開する完全OID> --record <新しい記録の絶対パス>\n"
        "回収するレーンがあれば--lane-record <所有登録>を足す。",
    )
    lane_publication.add_arguments(parser)
    parser.add_argument(
        "--record", type=pathlib.Path, metavar="PATH", required=True, help="公開の進みを残すファイル。候補ごとに新しくする"
    )
    parser.add_argument(
        "--lane-record",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        default=[],
        help="送信後に回収するレーンの所有登録（複数指定可）",
    )
    parser.add_argument("--forge", choices=("auto", "github", "gitlab"), default="auto", help="wait-ciへ渡すforge")
    parser.add_argument(
        "--ci-timeout", type=float, default=_CI_TIMEOUT, metavar="SECONDS", help="CIを待つ上限の秒数（既定は%(default)s）"
    )
    parser.add_argument(
        "--pipeline-id",
        type=int,
        metavar="ID",
        help="push後に自分で起動したGitLabの実行ID。同じ引数に足して再実行する",
    )
    parser.add_argument(
        "--skip-ci",
        action="store_true",
        help="CIを判定しない指示がある時か、CI設定のないGitLabへ公開する時に付ける（GitHubのCI定義の有無は自動で判定する）",
    )
    args = lane_publication.parse_arguments(parser, argv)
    try:
        publication = _Publication(args)
    except _ERRORS as error:
        report_failure(f"公開を始められない: {error}", next_action=for_error(error))
        return 1
    stopped = _run(publication)
    retained = [name for name, lane in publication.state["lanes"].items() if not lane["removed"]]
    if publication.state["pushed"] and retained:
        report_warning(
            f"回収していないレーンがある: {', '.join(retained)}",
            next_action="結果の`lanes`の理由を解消し、公開の検収後に`atk lane delete --record <所有登録>`で回収する",
        )
    print(json.dumps({**publication.state, "record": str(publication.path), "stopped_at": stopped}, ensure_ascii=False))
    return 0 if stopped is None else 1


if __name__ == "__main__":
    sys.exit(main())
