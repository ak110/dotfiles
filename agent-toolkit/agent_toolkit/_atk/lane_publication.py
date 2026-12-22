"""公開範囲のcommitが示すWIの処置が全て終わっているかと、基点が公開先の先端かを照合する。

どのcommitがどのWIのものかは`WI:` trailerだけから、処置はWIの状態と本文の記録だけから読む。
所有登録と統合報告は読まない。  pyfltr: allow-comment
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import config_repositories, lane_deferred, lane_records
from agent_toolkit._atk.outcome import report_failure, report_warning
from agent_toolkit._atk.wi import branches, entries, partial_record
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


type Settlement = Literal["adopted", "rejected", "observation", "partial"]


@dataclasses.dataclass(frozen=True)
class TrailerWi:
    """範囲のcommitの`WI:` trailerが示すWI。

    `state`は原本が無ければNone、`settlement`は処置を終えていなければNone。  pyfltr: allow-comment
    """

    name: str
    commits: frozenset[str]
    state: str | None
    settlement: Settlement | None

    def describe(self) -> str:
        return f"{self.name}（状態 {self.state or '原本なし'}）: {', '.join(sorted(self.commits))}"


def _settlement(work: pathlib.Path, commits: frozenset[str], state: str, text: str) -> Settlement | None:
    if state == WI_STATE_ADOPTED:
        return WI_STATE_ADOPTED
    if state == WI_STATE_REJECTED:
        return WI_STATE_REJECTED
    if lane_deferred.observation_only(text):
        return "observation"
    if heads := partial_record.heads(text):
        # pyfltr: allow-comment 別のリポジトリのcommitを示す記録は、この範囲を含まないものとして読み飛ばす。
        rest = lane_records.git(work, "rev-list", "--ignore-missing", *sorted(commits), *(f"^{head}" for head in sorted(heads)))
        if commits.isdisjoint(rest.splitlines()):
            return "partial"
    return None


def _publication_names(traced: dict[str, set[str]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    annotated: set[str] = set()
    for name, commits in traced.items():
        if match := re.fullmatch(r"([0-9]{8}-[0-9]{6}-[0-9]{3}\.md)（[^（）]+）", name):
            name = match[1]
            annotated.add(name)
        result.setdefault(name, set()).update(commits)
    for name in sorted(annotated):
        report_warning(
            f"WI: trailerの全角括弧の注記は規範外です。注記を除いた {name} で公開前の照合を行います。",
            next_action="次のcommitではWI: にファイル名だけを書き、注記は本文に書いてください。",
        )
    return result


def trailer_wis(
    work: pathlib.Path, base: str, head: str, published: Sequence[str] = (), *, for_publication: bool = False
) -> list[TrailerWi]:
    """`base`から`head`までのcommitのtrailerが示すWIと、その処置を名前順に返す。

    `published`（`published_heads`の結果）に含まれるcommitは、新たに送る作業ではないため数えない。  pyfltr: allow-comment
    """
    traced = lane_deferred.wi_commits(work, base, head, published)
    if for_publication:
        traced = _publication_names(traced)
    notes = locations.private_notes_root()
    found = entries.read_named_entries(notes, [(wi, wi) for wi in traced], target_repo=None)[0] if notes.is_dir() else []
    texts = {path.name: (state, text) for path, _, text, state, _ in found}
    result = []
    for name, oids in sorted(traced.items()):
        commits = frozenset(oids)
        state, text = texts.get(name, (None, ""))
        result.append(TrailerWi(name, commits, state, None if state is None else _settlement(work, commits, state, text)))
    return result


def _check_origin(work: pathlib.Path, repository: str, branch: str) -> str:
    fetch = lane_records.git(work, "remote", "get-url", "--all", "origin").splitlines()
    push = lane_records.git(work, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if not fetch or not push or {git_remote.normalize_remote_url(url) for url in (*fetch, *push)} != {repository}:
        raise ValueError(Check.AUTHORITY.explain("originの取得先と送信先が同じ公開先ではないため、取得済み追跡refを使えない"))
    ref = f"refs/heads/{branch}"
    tracking = f"refs/remotes/origin/{branch}"
    source_refs: set[str] = set()
    excluded = False
    for spec in lane_records.git(work, "config", "--get-all", "remote.origin.fetch").splitlines():
        if spec.startswith("^"):
            excluded |= fnmatch.fnmatchcase(ref, spec[1:])
            continue
        source, _, destination = spec.removeprefix("+").partition(":")
        if destination == tracking:
            source_refs.add(source)
        elif "*" in destination:
            prefix, _, suffix = destination.partition("*")
            if tracking.startswith(prefix) and tracking.endswith(suffix) and len(tracking) >= len(prefix) + len(suffix):
                match = tracking[len(prefix) : len(tracking) - len(suffix)]
                source_refs.add(source.replace("*", match))
    if excluded or source_refs != {ref}:
        raise ValueError(Check.AUTHORITY.explain("originの同名branchを取得する追跡refとして確認できない"))
    return tracking


def _observe(work: pathlib.Path, ref: str) -> str | None:
    return git_remote.remote_ref_head(work, "origin", ref, timeout=lane_records.TIMEOUT)


def _destination(work: pathlib.Path, args: argparse.Namespace, ref: str, tracking: str) -> tuple[str, str | None]:
    """統合先と異なる送信先refを照会し、指定した観測と基点に結び付ける。  pyfltr: allow-comment

    既存のrefは照会した先端を基点とする。新規のrefは、統合先の取得済み追跡refの先端を基点とし、
    その基点が実リポジトリの統合先refに含まれることを確かめる。取得済みrefが無いだけでは不存在としない。
    """
    destination = f"refs/heads/{args.destination}"
    if destination == ref:
        raise ValueError(
            Check.MISTAKE.explain(
                "--destinationは統合先と異なるbranchを指定する。"
                "同じbranchへ送る時は--destination・--destination-head・--destination-absentを省き、--baseだけを渡す"
            )
        )
    expected = None if args.destination_absent else args.destination_head
    if expected is not None and not _OID.fullmatch(expected):
        raise ValueError(Check.MISTAKE.explain("--destination-headは送信先の先端の完全OIDを指定する"))
    observed = _observe(work, destination)
    if observed != expected:
        raise ValueError(
            Check.AUTHORITY.explain(
                f"送信先{destination}の照会結果が指定した観測と一致しない"
                f"（照会: {observed or '不存在'}、指定: {expected or '不存在'}）"
            )
        )
    if not _OID.fullmatch(args.base):
        raise ValueError(Check.MISTAKE.explain("基点は完全OIDで指定する"))
    if observed is not None:
        if args.base != observed:
            raise ValueError(Check.AUTHORITY.explain("既存の送信先では、照会した先端を基点に指定する"))
        return destination, observed
    if lane_records.git(work, "rev-parse", "--verify", tracking) != args.base:
        raise ValueError(Check.AUTHORITY.explain("新規の送信先では、統合先の取得済み追跡refの先端を基点に指定する"))
    published = _observe(work, ref)
    if published is None or not lane_records.is_ancestor(work, args.base, published):
        raise ValueError(Check.AUTHORITY.explain(f"新規の送信先の基点が実リポジトリの{ref}に含まれることを確認できない"))
    return destination, None


def published_head(work: pathlib.Path, branch: str) -> str | None:
    """統合先branchの取得済み追跡refの先端を返す。追跡refが無ければNoneを返す。  pyfltr: allow-comment"""
    result = git_command.run(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"], work, capture_output=True, check=False
    )
    return (result.stdout.decode("utf-8").strip() or None) if result.returncode == 0 else None


def _published_line(work: pathlib.Path, branch: str, settings: config_repositories.BranchSettings | None) -> str:
    if settings is not None and branch in settings.branches:
        return branch
    result = git_command.run(
        ["config", "--get-regexp", rf"^branch\.{re.escape(branch)}\.(remote|merge)$"], work, capture_output=True, check=False
    )
    upstream = dict(line.rsplit(" ", 1) for line in result.stdout.decode("utf-8").splitlines() if " " in line)
    values = {key.rpartition(".")[2]: value for key, value in upstream.items()}
    merge = values.get("merge", "")
    if values.get("remote") != "origin" or not merge.startswith("refs/heads/"):
        return branch
    return merge.removeprefix("refs/heads/")


def published_heads(work: pathlib.Path, branch: str) -> tuple[str, ...]:
    """統合先の系統と、その取り込み元の系統（登録の`merge_from`）の、取得済み追跡refの先端を返す。

    登録した系統でない統合先（ローカルの統合branch）の系統は、`origin`のupstreamから決める。
    どちらの系統の追跡refも無ければ空になり、呼び出し側は公開済みのcommitを区別しない。  pyfltr: allow-comment
    """
    settings = branches.registry().get(git_remote.resolve_repo_identifier(str(work)) or "")
    line = _published_line(work, branch, settings)
    source = settings.merge_from.get(line) if settings is not None else None
    return tuple(head for name in (line, source) if name is not None and (head := published_head(work, name)) is not None)


class PublicationWi(TypedDict):
    name: str
    settlement: Settlement | None


class Publication(TypedDict):
    repository: str
    ref: str
    integration_ref: NotRequired[str]
    destination_observed: NotRequired[str | None]
    base: str
    candidate: str
    wis: list[PublicationWi]
    commits_without_wi: int


def check(args: argparse.Namespace) -> Publication:
    work = args.work_dir.resolve(strict=True)
    tracking = _check_origin(work, args.repository, args.branch)
    ref = f"refs/heads/{args.branch}"

    def tips() -> tuple[str, str, str]:
        return (
            lane_records.git(work, "symbolic-ref", "HEAD"),
            lane_records.git(work, "rev-parse", ref),
            lane_records.git(work, "rev-parse", "--verify", tracking),
        )

    if not _OID.fullmatch(args.candidate):
        raise ValueError(Check.MISTAKE.explain("候補は完全OIDで指定する"))
    observed_tips = tips()
    if observed_tips[0] != ref:
        raise ValueError(Check.AUTHORITY.explain(f"公開先branchの作業ツリーを指定する: {ref}"))
    # 公開先branchは後続のレーンの統合で進むため、先端との一致は求めない。  pyfltr: allow-comment
    if not lane_records.is_ancestor(work, args.candidate, observed_tips[1]):
        raise ValueError(
            Check.AUTHORITY.explain(f"公開先branchの先端（{observed_tips[1]}）が検収候補（{args.candidate}）を含まない")
        )
    sent_ref, observed = ref, None
    if args.destination is not None:
        sent_ref, observed = _destination(work, args, ref, tracking)
    elif observed_tips[2] != args.base:
        raise ValueError(
            Check.AUTHORITY.explain(f"公開先の基点（{args.base}）が取得済み追跡ref（{observed_tips[2]}）と一致しない")
        )
    if args.base == args.candidate or not lane_records.is_ancestor(work, args.base, args.candidate):
        raise ValueError(Check.AUTHORITY.explain("候補は公開先の基点から進んだ統合結果ではない"))

    # 別の送信先へは、統合先で公開済みのcommitも新たに送るため除かない。  pyfltr: allow-comment
    published = published_heads(work, args.branch) if args.destination is None else ()
    wis = trailer_wis(work, args.base, args.candidate, published, for_publication=True)
    if unsettled := [wi for wi in wis if wi.settlement is None]:
        raise ActionableError(
            Check.MISTAKE.explain(
                "処置を終えていないWIのcommitが公開範囲にある:\n" + "\n".join(f"- {wi.describe()}" for wi in unsettled)
            ),
            next_action=(
                "終えるWIは、そのレーンを`atk lane integrate`で最終化するか、`atk wi adopt`などで処置する。"
                "途中成果として送って処理を続けるWIは、次の本文を`atk wi edit <WI> --append --body-file <原稿>`で保存する。"
                "原本なしのWIは、`atk wi pull`で取得する。"
                "それでも見つからなければ、trailerのファイル名の誤記を直して統合からやり直す。"
                f"全て済んだら同じコマンドを再実行する\n\n{partial_record.body(args.candidate)}"
            ),
        )
    outgoing = lane_records.git(
        work, "rev-list", "--no-merges", f"{args.base}..{args.candidate}", *(f"^{head}" for head in published)
    ).splitlines()
    head, tip, tracked = tips()
    if (
        (head, tracked) != (observed_tips[0], observed_tips[2])
        or not lane_records.is_ancestor(work, args.candidate, tip)
        or (args.destination is not None and _observe(work, sent_ref) != observed)
    ):
        raise ValueError(Check.AUTHORITY.explain("照合中に公開先か追跡refが変わったか、公開先branchが候補を含まなくなった"))
    return {
        "repository": args.repository,
        "ref": sent_ref,
        **({"integration_ref": ref, "destination_observed": observed} if args.destination is not None else {}),
        "base": args.base,
        "candidate": args.candidate,
        "wis": [{"name": wi.name, "settlement": wi.settlement} for wi in wis],
        "commits_without_wi": len(set(outgoing).difference(*(wi.commits for wi in wis))),
    }


def _branch_name(value: str) -> str:
    name = value.removeprefix("refs/heads/")
    if not name:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain("ブランチ名を指定してください"))
    return name


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """`check`が読む引数を加える。  pyfltr: allow-comment"""
    parser.add_argument(
        "--work-dir",
        type=pathlib.Path,
        metavar="DIR",
        required=True,
        help="公開先branchの作業ツリー。サブモジュールでは作業ツリーとGitディレクトリのどちらも指定できる。",
    )
    parser.add_argument("--repository", required=True, help="認可を確認した公開先リポジトリの正規化済み識別子")
    parser.add_argument("--branch", required=True, type=_branch_name, help="統合先の短縮名またはrefs/heads/から始まる完全名")
    parser.add_argument(
        "--destination",
        type=_branch_name,
        help="同じリポジトリで統合先と異なる送信先の短縮名またはrefs/heads/から始まる完全名。"
        "指定時は--destination-headか--destination-absentで送信直前に観測した状態を渡す。"
        "統合先と同じbranchへ送る時は--destination・--destination-head・--destination-absentを3つとも省き、"
        "--baseだけを渡す（--branchへ送る）",
    )
    observed = parser.add_mutually_exclusive_group()
    observed.add_argument(
        "--destination-head",
        help="--destinationの指定時だけ渡す、git ls-remoteで観測した既存の送信先の先端の完全OID（--baseにも同じ値を渡す）",
    )
    observed.add_argument(
        "--destination-absent",
        action="store_true",
        help="--destinationの指定時だけ、git ls-remoteで送信先が無いと確かめた時に指定する"
        "（--baseには統合先の取得済み追跡refの先端を渡す）",
    )
    parser.add_argument(
        "--base",
        required=True,
        help="取得済み公開先の追跡refが示す基点の完全OID。統合先と同じbranchへ送る時は、観測の代わりにこれだけを渡す。"
        "--destinationでは既存の送信先の先端か、新規なら統合先の追跡refの先端",
    )
    parser.add_argument(
        "--candidate",
        required=True,
        help="固定する公開候補の完全OID。公開先branchの先端か、その祖先（後続の統合で先端が進んだ時）を渡す",
    )


def parse_arguments(parser: argparse.ArgumentParser, argv: Sequence[str] | None) -> argparse.Namespace:
    args = parser.parse_args(argv)
    if args.destination is not None and args.destination_head is None and not args.destination_absent:
        parser.error(Check.MISTAKE.explain("--destinationには--destination-headか--destination-absentを指定する"))
    if args.destination is None and (args.destination_head is not None or args.destination_absent):
        parser.error(
            Check.MISTAKE.explain(
                "--destination-head・--destination-absentは統合先と異なるbranchを--destinationで指定する時だけ渡す。"
                "統合先と同じbranchへ送る時は--destination・--destination-head・--destination-absentを3つとも省き、"
                "観測の代わりに--baseへ統合先の取得済み追跡refの先端の完全OIDを渡す"
            )
        )
    return args


_NEXT_ACTION_RECHECK = "公開先の追跡refを取得し直し、基点・候補・送信先の観測を確かめて、現在の値で同じコマンドを再実行する"


def report_check_failure(error: Exception) -> None:
    report_failure(
        f"公開候補を渡せない: {error}",
        next_action=error.next_action if isinstance(error, ActionableError) else _NEXT_ACTION_RECHECK,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script check-lane-publication",
        description="公開範囲（基点から候補まで）のcommitの`WI:` trailerが示すWIが全て処置を終えているかと、"
        "基点が公開先の先端かを照合し、公開に渡す固定候補をJSONで返す。push・同期は行わない。"
        "処置済みは、採用（adopted）、不採用（rejected）、反映後の観測だけが残る再開記録（observation）、"
        "範囲のcommitを全て含む途中成果の統合記録（partial）のどれかで、`wis`の`settlement`に示す。"
        "`commits_without_wi`はtrailerのないcommit（mergeを除く）の件数である。",
    )
    add_arguments(parser)
    args = parse_arguments(parser, argv)
    try:
        result = check(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report_check_failure(error)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
