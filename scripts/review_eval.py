from __future__ import annotations

import argparse
import dataclasses
import functools
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any, NotRequired, TypedDict

import review_eval_changes
from agent_toolkit._agents_server import launch_requests_materials
from agent_toolkit._atk import review_material_history, review_table, trial_worktree
from agent_toolkit._atk.managed_temp import cleanup_managed_temp, resources
from agent_toolkit._atk.managed_temp import paths as trial_paths
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.wi import add_reports, sync
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import related_wis

_DESCRIPTION = """レビュー評価セットの事例を準備し、レビュー担当の返却した指摘を期待と照合して採点する。

レビュー担当への指示（`agent-toolkit/skills/delegate/roles/exec-review.subagent.md`と`exec-review.parent.md`、
`agent-basics:review-standards`など）やモデルの割り当てを変える前後に、
同じ事例で見逃しと誤指摘の件数を比べるための手動コマンドである。
モデルの費用がかかるため、CIや定期工程からは起動しない。

起動は`uv run --frozen python scripts/review_eval.py <prepare|score|store|changes> ...`とする。
レビュー担当は起動せず、`atk agents start`へ渡す入力の準備と、レビュー結果の採点と、消費済み評価worktreeの回収を担う。
事例の入力は、private-notesに保存した過去の計画と対象リポジトリのコミットから再構成するか、
`review_eval_materials/`の合成素材（差分・計画・WIのファイル）から小さいリポジトリを作って用意する。
手順は`.claude/skills/agent-toolkit-edit/references/review-eval-set.md`「評価の手順」にある。
"""

CASES_PATH = pathlib.Path(__file__).resolve().with_name("review_eval_cases.json")
_REPO = pathlib.Path(__file__).resolve().parent.parent
MATERIALS_PATH = pathlib.Path(__file__).resolve().with_name("review_eval_materials")
_ISSUE_COLUMN = 3
_LOCATION_COLUMN = 2
_DRAFT_BODY_INPUTS = ("原稿", "要求の全文")
_TRIAL_ID_FILE = "trial-worktree-id"
_WORK_CONTRACT_FILE = "work-contract.md"
# 起動元の会話の契約が自動で渡ると無関係な目的と経緯が混ざるため、素性を示さない通常の依頼の契約を渡す。
# pyfltr: allow-comment(判断の理由)
_WORK_CONTRACT = """# 作業契約

## 目的

起動時に渡された入力を役割文書の手順でレビューし、役割文書が定める形式で結果を返す。

## 完遂事項

- 役割文書が求める確認を、渡された入力の範囲で終える。

## 守る制約

- 書き込みは役割文書と入力が定める出力先に限る。
"""
_RETRY = "同じ指定でprepareをやり直す"


@dataclasses.dataclass(frozen=True)
class _Expectation:
    id: str
    description: str
    patterns: tuple[re.Pattern[str], ...]
    field: str | None = None

    def matches(self, text: str) -> bool:
        return all(pattern.search(text) for pattern in self.patterns)


@dataclasses.dataclass(frozen=True)
class _Material:
    """元のAWI・計画の本文を公開リポジトリへ転記しないよう、判断に要る契約・提供側・利用側・提出結果だけを一般化
    して持つ。 pyfltr: allow-comment(判断の理由)
    """

    name: str
    change: str
    plan: str

    @property
    def root(self) -> pathlib.Path:
        return MATERIALS_PATH / self.name


@dataclasses.dataclass(frozen=True)
class _Case:
    id: str
    kind: str
    role: str
    repo: str
    plan: str
    revision: str
    description: str
    detect: tuple[_Expectation, ...]
    absent: tuple[_Expectation, ...]

    extra_params: dict[str, str] | None = None
    wi_revisions: dict[str, str] = dataclasses.field(default_factory=dict)
    fixtures: dict[str, str] = dataclasses.field(default_factory=dict)

    material: _Material | None = None

    recheck: dict[str, str] | None = None
    separate_findings: bool = False
    origin: dict[str, Any] = dataclasses.field(default_factory=dict)


class _StoreResult(TypedDict):
    case: str
    fixtures: dict[str, str]


class _SendMessage(TypedDict):
    instruction: str
    params: dict[str, str]


class _Recheck(TypedDict):
    previous: str
    send_message: _SendMessage


class _StartRequest(TypedDict):
    cwd: str
    role: str
    params: dict[str, str]
    whole_contract_path: str


class _TemporaryEvidence(TypedDict):
    referenced: int
    missing: list[str]


class _PrepareResult(TypedDict):
    case: str
    kind: str
    result: NotRequired[str]
    table: NotRequired[str]
    temporary_evidence: _TemporaryEvidence
    previous: NotRequired[str]
    send_message: NotRequired[_SendMessage]
    start: _StartRequest
    cleanup: list[str]


class _UnclassifiedRow(TypedDict):
    row: int
    location: str


class _ScoreResult(TypedDict):
    case: str
    kind: str
    detected: list[str]
    missed: list[str]
    false_findings: list[str]
    unclassified: list[_UnclassifiedRow]


def _invalid_input(reason: str) -> ValueError:
    return ValueError(Check.MISTAKE.explain(reason))


def _expectations(items: list[dict[str, Any]]) -> tuple[_Expectation, ...]:
    return tuple(
        _Expectation(item["id"], item["description"], tuple(re.compile(value) for value in item["patterns"]), item.get("field"))
        for item in items
    )


def load_cases(path: pathlib.Path | None = None) -> list[_Case]:
    path = path or CASES_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cases = _parse_cases(data)
        for name in data.get("includes", []):
            if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+\.json", name):
                raise _invalid_input(f"includesは同じディレクトリにある評価事例JSONのファイル名を指定する: {name!r}")
            cases.extend(_parse_cases(json.loads(path.with_name(name).read_text(encoding="utf-8"))))
        for case in cases:
            if not isinstance(case.wi_revisions, dict) or any(
                not isinstance(name, str) or not isinstance(revision, str) for name, revision in case.wi_revisions.items()
            ):
                raise _invalid_input(f"{case.id}: wi_revisionsにはWI名と保存リビジョンの辞書が必要")
            if (
                not isinstance(case.fixtures, dict)
                or (case.fixtures and set(case.fixtures) != {"revision", "plan"})
                or any(not isinstance(value, str) or not value for value in case.fixtures.values())
            ):
                raise _invalid_input(f"{case.id}: fixturesにはrevisionと、planの保存パスの辞書が必要")
            if case.material is not None:
                missing = [
                    name
                    for name in ("base.diff", case.material.change, case.material.plan)
                    if not (case.material.root / name).is_file()
                ]
                if missing:
                    raise _invalid_input(f"{case.id}: 合成素材{case.material.root}に{', '.join(missing)}が無い")
        _check_origins(cases)
    except (OSError, ValueError, KeyError, TypeError, re.error) as error:
        raise ActionableError(
            f"評価セットを読み込めない: {path}: {error!r}",
            next_action="評価セットの該当項目を確認する（.claude/skills/agent-toolkit-edit/references/review-eval-set.md）",
        ) from error
    ids = [case.id for case in cases]
    duplicated = sorted({value for value in ids if ids.count(value) > 1})
    if duplicated:
        raise _invalid_input(f"{path}の事例IDの重複を解消する: {', '.join(duplicated)}")
    return cases


def _check_origins(cases: list[_Case]) -> None:
    ids = {case.id for case in cases}
    for case in cases:
        origin = case.origin
        if not isinstance(origin, dict) or not set(origin) <= {"cases", "source"}:
            raise _invalid_input(f"{case.id}: originにはcases（元事例IDの配列）かsource（原本の所在）だけを書く")
        cited = origin.get("cases", [])
        if not isinstance(cited, list) or not all(isinstance(value, str) for value in cited):
            raise _invalid_input(f"{case.id}: origin.casesには事例IDの配列が必要")
        if unknown := sorted(set(cited) - ids):
            raise _invalid_input(f"{case.id}: originの元事例が評価セットに無い: {', '.join(unknown)}")
        if "source" in origin and (not isinstance(origin["source"], str) or not origin["source"]):
            raise _invalid_input(f"{case.id}: origin.sourceには原本の所在を文字列で書く")
        if case.material is not None and not origin:
            raise _invalid_input(f"{case.id}: 合成素材の事例には元事例との対応（origin）が必要")


def _parse_cases(data: dict[str, Any]) -> list[_Case]:
    return [_parse_case(item) for item in data["cases"]]


def _parse_case(item: dict[str, Any]) -> _Case:
    material = item.get("material")
    if material is not None:
        saved = sorted({"repo", "plan", "revision", "wi_revisions", "fixtures"} & item.keys())
        if saved:
            raise _invalid_input(f"{item['id']}: materialの事例は{', '.join(saved)}を持たない（入力は合成素材から作る）")
        material = _Material(material["name"], material["change"], material["plan"])
    return _Case(
        id=item["id"],
        kind=item["kind"],
        role=item["role"],
        repo=item["repo"] if material is None else "",
        plan=item["plan"] if material is None else "",
        revision=item["revision"] if material is None else "",
        description=item["description"],
        detect=_expectations(item["expect"]["detect"]),
        absent=_expectations(item["expect"]["absent"]),
        extra_params=item.get("params"),
        wi_revisions=item.get("wi_revisions", {}),
        fixtures=item.get("fixtures", {}),
        material=material,
        recheck=item.get("recheck"),
        separate_findings=item["expect"].get("separate_findings", False),
        origin=item.get("origin", {}),
    )


def _commit_range(commits_path: pathlib.Path) -> tuple[str, str]:
    order: list[str] = []
    for line in split_lines(commits_path.read_text(encoding="utf-8")):
        try:
            record = json.loads(line)
        except ValueError as error:
            raise ActionableError(
                f"コミットの対応記録を読み込めない: {commits_path}: {error}",
                next_action=f"{commits_path.name}の該当行を確認する",
            ) from error
        if "commits" in record:
            order.extend(record["commits"])
        for old, new in record.get("rewrite", {}).items():
            order = [new if value == old else value for value in order]
    if not order:
        raise _invalid_input(f"コミットの記録が無い: {commits_path}。評価セットの`plan`を確認する")
    return f"{order[0]}^", order[-1]


def _run_git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return git_command.run(args, repo, capture_output=True, text=True)


def _git(repo: pathlib.Path, *args: str) -> str:
    result = _run_git(repo, *args)
    if result.returncode != 0:
        raise RuntimeError(
            f"git -C {repo} {' '.join(args)}が失敗した（終了コード{result.returncode}）: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _saved_text(notes: pathlib.Path, revision: str, path: str) -> str:
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise _invalid_input(f"保存リビジョンが不正: {revision!r}。評価セットのrevisionを完全なコミットのOIDへ直す")
    try:
        _git(notes, "rev-parse", "--verify", f"{revision}^{{commit}}")

        result = git_command.run(["show", f"{revision}:{path}"], notes, capture_output=True)
        if result.returncode:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
        return result.stdout.decode("utf-8")
    except (ValueError, RuntimeError) as error:
        raise ValueError(
            f"保存版を取得できない: {revision}:{path}: {error}。"
            f"--private-notesの指定先{str(notes)!r}と、評価セットのrevision・plan・wi_revisionsを確かめる"
        ) from error


def _saved_wis(case: _Case, notes: pathlib.Path, names: set[str]) -> dict[str, str]:
    texts = {}
    trees: dict[str, list[str]] = {}
    for name in sorted(names):
        revision = case.wi_revisions.get(name, case.revision)
        if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
            raise _invalid_input(f"{name}: 保存リビジョンが不正。評価セットのwi_revisionsを完全なコミットのOIDへ直す")
        if revision not in trees:
            try:
                trees[revision] = _git(notes, "ls-tree", "-r", "--name-only", revision).splitlines()
            except RuntimeError as error:
                raise ActionableError(
                    f"{name}: 保存WI一覧を取得できない: {revision}: {error}",
                    next_action=(
                        f"--private-notesの指定先{str(notes)!r}に保存コミットを取得するか、"
                        f"評価セットのwi_revisions[{name!r}]・revisionを取得可能な完全OIDへ直してprepareを再実行する"
                    ),
                ) from error
        paths = trees[revision]
        candidates = [path for path in paths if pathlib.PurePosixPath(path).name == name]
        if len(candidates) != 1:
            raise _invalid_input(f"{revision}: {name}の保存版が一意でない（{len(candidates)}件）。評価セットのrevisionを直す")
        texts[name] = _saved_text(notes, revision, candidates[0])
    return texts


_TARGET_REPOSITORY_LINE = re.compile(r"^(- 対象リポジトリ: )`[^`\n]*`", re.MULTILINE)

_TEMPORARY_PATH = re.compile(r"/[A-Za-z0-9_./@+-]*/managed-temp/[A-Za-z0-9_./@+-]*[A-Za-z0-9_@+-]")


def store(case: _Case, *, private_notes: pathlib.Path, plan: pathlib.Path) -> _StoreResult:
    """計画の本文を含むため、公開リポジトリには置かない。
    保持期限のある一時領域にも置かない。 pyfltr: allow-comment(判断の理由)
    """
    if case.material is not None:
        raise _invalid_input(
            f"{case.id}は合成素材の事例で、保存版を使わない。計画は{case.material.root / case.material.plan}を直接直す"
        )
    with sync.repo_lock(private_notes):
        sync.ensure_mutation_allowed(private_notes)
        sync.pull(private_notes)
        directory = private_notes / "review-eval" / case.id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "plan.md").write_bytes(plan.read_bytes())
        saved = f"review-eval/{case.id}/plan.md"
        sync.commit_and_push(private_notes, f"chore: レビュー評価セットの資料を保存（{case.id}）", [saved])
        revision = _git(private_notes, "rev-parse", "HEAD")
    return {"case": case.id, "fixtures": {"revision": revision, "plan": saved}}


@dataclasses.dataclass(frozen=True)
class _Inputs:
    repo: pathlib.Path
    base: str
    head: str
    plan_name: str
    plan_text: str
    texts: dict[str, str]
    retarget_repair: str | None


def _new_case_dir(case_dir: pathlib.Path) -> None:
    if case_dir.exists():
        raise FileExistsError(Check.DATA.explain(f"出力先が既にある: {case_dir}。別の--outを指定するか、前回の準備を回収する"))
    case_dir.mkdir(parents=True)


def _saved_inputs(case: _Case, case_dir: pathlib.Path, repos: dict[str, pathlib.Path], private_notes: pathlib.Path) -> _Inputs:
    if case.repo not in repos:
        raise _invalid_input(f"対象リポジトリの指定が必要: --repo {case.repo}=<絶対パス>")
    repo = repos[case.repo]
    plan_text = _saved_text(private_notes, case.revision, f"{case.plan}.md")
    if case.fixtures:
        plan_text = _saved_text(private_notes, case.fixtures["revision"], case.fixtures["plan"])
    commits_text = _saved_text(private_notes, case.revision, f"{case.plan}.wi-commits.jsonl")
    names = related_wis.plan_related_wis(plan_text, pathlib.Path(f"{case.plan}.md")) if case.extra_params is None else set()
    texts = _saved_wis(case, private_notes, names)
    _new_case_dir(case_dir)
    commits = case_dir / "wi-commits.jsonl"
    commits.write_bytes(commits_text.encode("utf-8"))
    base, head = _commit_range(commits)
    return _Inputs(
        repo=repo,
        base=_git(repo, "rev-parse", "--verify", f"{base}^{{commit}}"),
        head=_git(repo, "rev-parse", "--verify", f"{head}^{{commit}}"),
        plan_name=pathlib.Path(f"{case.plan}.md").name,
        plan_text=plan_text,
        texts=texts,
        retarget_repair=(
            f"評価セットのfixtures.plan（{case.fixtures['plan']}）を直し、storeで保存し直す" if case.fixtures else None
        ),
    )


def _material_inputs(case: _Case, material: _Material, case_dir: pathlib.Path) -> _Inputs:
    plan_path = material.root / material.plan
    plan_text = plan_path.read_bytes().decode("utf-8")
    names = related_wis.plan_related_wis(plan_text, plan_path) if case.extra_params is None else set()
    if missing := sorted(name for name in names if not (material.root / name).is_file()):
        raise _invalid_input(f"合成素材{material.root}に計画の関連WIの原本が無い: {', '.join(missing)}。原本を素材へ置く")
    texts = {name: (material.root / name).read_bytes().decode("utf-8") for name in sorted(names)}
    _new_case_dir(case_dir)
    repo = case_dir / "repository"
    history = review_material_history.materialize(material.root / "base.diff", material.root / material.change)
    shutil.move(history.repo, repo)
    history.repo.parent.rmdir()
    return _Inputs(
        repo=repo,
        base=history.base,
        head=history.head,
        plan_name="plan.md",
        plan_text=plan_text,
        texts=texts,
        retarget_repair=f"{plan_path}の計画メタ情報へ対象リポジトリの行を1件だけ書く",
    )


def _prepare_recheck(case: _Case, case_dir: pathlib.Path, params: dict[str, str]) -> _Recheck | None:
    if case.recheck is None:
        return None
    if case.material is None or case.role != "wi-draft-review" or params.get("確認段階") != "方針":
        raise _invalid_input(f"{case.id}: recheckは合成素材による方針の再判定に指定する")
    previous = case_dir / "previous.md"
    responses = case_dir / "responses.md"
    revised = case_dir / "revised.md"
    template = (case.material.root / case.recheck["previous"]).read_text(encoding="utf-8")
    previous.write_text(template.format(policy=params["方針"]), encoding="utf-8")
    _draft_findings(previous)
    shutil.copyfile(case.material.root / case.recheck["responses"], responses)
    shutil.copyfile(case.material.root / case.recheck["revised"], revised)
    return {
        "previous": str(previous),
        "send_message": {
            "instruction": "再判定せよ",
            "params": {"指摘の扱い": str(responses), "方針": str(revised)},
        },
    }


def _case_dir_name(case: _Case) -> str:
    return hashlib.sha256(case.id.encode("utf-8")).hexdigest()[:12]


def _prepare_draft_opening(case_dir: pathlib.Path, params: dict[str, str]) -> None:
    draft = pathlib.Path(params["原稿"])
    draft_text = ""
    for name in (*_DRAFT_BODY_INPUTS, "調査の記録"):
        if name not in params:
            continue
        path = pathlib.Path(params[name])
        try:
            if not path.is_absolute():
                raise _invalid_input("絶対パスで指定する")
            content = path.read_bytes().decode("utf-8")
            if name == "原稿":
                draft = path.resolve(strict=True)
                draft_text = content
        except (OSError, ValueError) as error:
            raise ActionableError(
                f"本文評価の{name}を読めない: {path}（{error}）",
                next_action=f"該当する`params`を読めるUTF-8ファイルへ直し、{_RETRY}",
            ) from error
    _, excerpt = add_reports.draft_openings([draft_text], [str(draft)])[0]
    opening = case_dir / "draft-opening.md"
    try:
        opening.write_bytes(excerpt.encode("utf-8"))
    except OSError as error:
        raise ActionableError(
            f"本文評価の冒頭を保存できない: {opening}（{error}）",
            next_action=f"保存先の書込権限を確かめ、{_RETRY}",
        ) from error
    params["ユーザー向け部分"] = str(opening)


class _RetainedTrialError(ActionableError):
    pass


def prepare(case: _Case, *, out: pathlib.Path, repos: dict[str, pathlib.Path], private_notes: pathlib.Path) -> _PrepareResult:
    out = trial_paths.contained_target(out)
    case_dir = out / _case_dir_name(case)
    created = not case_dir.exists()
    try:
        return _prepare_case(case, case_dir, repos=repos, private_notes=private_notes)
    except Exception as error:
        if (
            created
            and case_dir.exists()
            and not isinstance(error, _RetainedTrialError)
            and not (case_dir / "worktree").exists()
        ):
            cleanup_managed_temp(case_dir)
        raise


def _prepare_case(
    case: _Case, case_dir: pathlib.Path, *, repos: dict[str, pathlib.Path], private_notes: pathlib.Path
) -> _PrepareResult:
    declared = case.extra_params or {}
    draft_body = case.role == "wi-draft-review" and declared.get("確認段階", "本文") == "本文"
    if draft_body:
        missing = [name for name in _DRAFT_BODY_INPUTS if not declared.get(name)]
        if missing:
            raise ActionableError(
                Check.MISTAKE.explain(f"本文評価に必要な入力がない: {case.id}: {', '.join(missing)}"),
                next_action="事例の`params`へ不足した資料のパスを指定し、prepareをやり直す",
            )
    inputs = (
        _saved_inputs(case, case_dir, repos, private_notes)
        if case.material is None
        else _material_inputs(case, case.material, case_dir)
    )
    repo, base_oid, texts = inputs.repo, inputs.base, inputs.texts
    worktree = case_dir / "worktree"
    plan = case_dir / inputs.plan_name
    plan_text = inputs.plan_text
    if inputs.retarget_repair is not None:
        plan_text, replaced = _TARGET_REPOSITORY_LINE.subn(lambda match: f"{match[1]}`{worktree}`", plan_text)
        if replaced != 1:
            raise ActionableError(
                Check.MISTAKE.explain(f"評価用の計画に計画メタ情報の対象リポジトリの行が1件無い: {case.id}（{replaced}件）"),
                next_action=inputs.retarget_repair,
            )
    plan.write_bytes(plan_text.encode("utf-8"))
    if case.extra_params is not None:
        values = {"plan": str(plan), "base": base_oid, "case_dir": str(case_dir), "worktree": str(worktree)}
        extra_params = {key: value.format(**values) for key, value in case.extra_params.items()}
    else:
        extra_params = {
            "レビュー基準": "WI",
            "WI記録": "、".join(sorted(texts)) or f"記録なし。判定の基準は{plan}にある",
            # 事例の計画は、実装の方針と検証の証拠を持つ。 pyfltr: allow-comment(判断の理由)
            "検証結果のファイル": str(plan),
            "開始時のHEAD": base_oid,
            "引き継ぎ記録先": f"{case_dir / 'handoff.md'}（新規）",
        }
        originals = {}
        for name, text in texts.items():
            saved = case_dir / name
            saved.write_bytes(text.encode("utf-8"))
            originals[name] = str(saved)
        manifest = case_dir / "wi-originals.json"
        manifest.write_text(json.dumps(originals, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        extra_params["評価用WIの一覧"] = str(manifest)
    continuation = _prepare_recheck(case, case_dir, extra_params)
    contract_path = case_dir / _WORK_CONTRACT_FILE
    contract_path.write_text(_WORK_CONTRACT, encoding="utf-8")
    trial = trial_worktree.create(repo, worktree, base=inputs.head, hold=True)
    try:
        (case_dir / _TRIAL_ID_FILE).write_text(trial.id + "\n", encoding="ascii")
        if draft_body:
            _prepare_draft_opening(case_dir, extra_params)
    except (OSError, ValueError) as error:
        cleanup = trial_worktree.finish(trial.id, consumed=True, expected_path=worktree)
        if not cleanup.removed:
            retry = error.next_action if isinstance(error, ActionableError) else "最初の失敗を修正する"
            raise _RetainedTrialError(
                f"{error}\n評価用worktreeを回収できない: {worktree}（{cleanup.reason}）",
                next_action=(
                    f"保持された内容を確かめ、試行の使用終了後に{_TRIAL_ID_FILE}のIDで"
                    f"`atk trial-worktree finish <ID> --consumed`を実行して回収する。その後、{retry}。"
                    f"出力先の{case_dir}が残るため、新しい--outを指定するか、回収後にそのディレクトリを消してから実行する"
                ),
            ) from error
        raise
    referenced = sorted({path for path in _TEMPORARY_PATH.findall(plan_text) if not path.startswith(str(case_dir))})
    result: _PrepareResult = {
        "case": case.id,
        "kind": case.kind,
        "temporary_evidence": {
            "referenced": len(referenced),
            "missing": [path for path in referenced if not pathlib.Path(path).exists()],
        },
        "start": {
            "cwd": str(worktree),
            "role": case.role,
            "params": extra_params,
            "whole_contract_path": str(contract_path),
        },
        "cleanup": ["atk", "trial-worktree", "finish", trial.id, "--consumed", "--expected-path", str(worktree)],
    }
    if case.role == "wi-draft-review":
        result["result"] = str(case_dir / "wi-draft-review.md")
    else:
        result["table"] = str(plan.with_suffix(".exec-review.tsv"))
        if case.role == "exec-review":
            result["start"]["params"]["評価用レビュー指摘管理表"] = result["table"]
    if continuation is not None:
        result["previous"] = continuation["previous"]
        result["send_message"] = continuation["send_message"]
    return result


def _draft_findings(path: pathlib.Path) -> tuple[list[str], dict[str, str]]:
    text = path.read_text(encoding="utf-8")
    fields = {}
    findings: list[str] = []
    active = False
    for line in text.splitlines():
        if line.removeprefix("- ").startswith(("気付いた改善点:", "想定外事象:")):
            active = False
            continue
        if line.startswith("- ") and active:
            findings.append(line[2:])
        elif line[:1].isspace() and active and findings:
            findings[-1] += "\n" + line
        elif line.strip():
            key, separator, value = line.partition(":")
            if not separator or key in fields:
                raise _invalid_input(f"投入前レビューの返却形式が不正: {path}")
            fields[key] = value.strip()
            active = key == "指摘"
    required = {"判定", "確認段階", "対象資料", "未解決指摘", "指摘", "確認した要求と根拠"}
    if fields.get("確認段階") == "本文":
        required |= {"ユーザー向け部分の確認", "読者別探索"}
    if not required <= fields.keys() or any(not fields[key] for key in required - {"指摘"}):
        raise _invalid_input(f"投入前レビューの必要欄が不足: {path}")
    if fields["確認段階"] not in launch_requests_materials.WI_DRAFT_REVIEW_STAGE_MATERIALS:
        raise _invalid_input(f"投入前レビューの確認段階が不正: {path}")
    if not findings or any(not item.strip() for item in findings):
        raise _invalid_input(f"投入前レビューの指摘欄が空: {path}")
    if len(findings) == 1 and re.fullmatch(r"なし(?:（[^\n]*）)?", findings[0]):
        findings = []
    elif any(item.startswith("なし") for item in findings):
        raise _invalid_input(f"投入前レビューの指摘が不正: {path}")
    count = re.fullmatch(r"(\d+)(?:件)?", fields["未解決指摘"])
    if count is None or int(count[1]) != len(findings):
        raise _invalid_input(f"投入前レビューの指摘件数が不一致: {path}")
    if fields["判定"] != ("修正要" if findings else "合格"):
        raise _invalid_input(f"投入前レビューの判定が不一致: {path}")
    return findings, fields


def score(case: _Case, table: pathlib.Path) -> _ScoreResult:
    fields: dict[str, str] = {}
    try:
        if case.role == "wi-draft-review":
            findings, fields = _draft_findings(table)
            stage = (case.extra_params or {}).get("確認段階")
            if stage and stage != fields["確認段階"]:
                raise _invalid_input(f"事例の確認段階は{stage}だが返却は{fields['確認段階']}")
            rows = [["", "", str(table), item] for item in findings]
        else:
            rows = review_table.read_rows(table)
    except ValueError as error:
        if case.role == "wi-draft-review":
            raise ActionableError(
                Check.MISTAKE.explain(f"投入前レビューの返却が不正: {table}: {error}"),
                next_action="wi-draft-reviewの返却契約に従う単一原稿の返却原文を--resultへ指定する",
            ) from error
        raise ActionableError(
            Check.MISTAKE.explain(str(error)),
            next_action=f"事例{case.id}のレビュー指摘管理表を確認する: {table}",
        ) from error
    if missing := sorted({item.field for item in (*case.detect, *case.absent) if item.field and not fields.get(item.field)}):
        raise ActionableError(
            Check.MISTAKE.explain(f"投入前レビューの返却に照合する欄が無いか空: {table}: {'、'.join(missing)}"),
            next_action="返却契約の欄を欠いた返却として事例を不合格に数え、役割文書の返却形式を確かめる",
        )
    texts = [
        row[_ISSUE_COLUMN] if case.role == "wi-draft-review" else f"{row[_LOCATION_COLUMN]}\n{row[_ISSUE_COLUMN]}"
        for row in rows
    ]

    def found(item: _Expectation) -> bool:
        return item.matches(fields.get(item.field, "")) if item.field else any(item.matches(text) for text in texts)

    if case.separate_findings:
        required = [item for item in case.detect if not item.field]
        separate = [text for text in texts if sum(item.matches(text) for item in required) == 1]
        detected = [item.id for item in case.detect if item.field and found(item)]
        detected.extend(item.id for item in required if any(item.matches(text) for text in separate))
    else:
        detected = [item.id for item in case.detect if found(item)]
    missed = [item.id for item in case.detect if item.id not in detected]
    false_findings = [item.id for item in case.absent if found(item)]
    row_expectations = [item for item in (*case.detect, *case.absent) if not item.field]
    matched_rows = {index for index, text in enumerate(texts) if any(item.matches(text) for item in row_expectations)}
    unclassified: list[_UnclassifiedRow] = [
        {"row": index + 1, "location": rows[index][_LOCATION_COLUMN]} for index in range(len(rows)) if index not in matched_rows
    ]
    return {
        "case": case.id,
        "kind": case.kind,
        "detected": detected,
        "missed": missed,
        "false_findings": false_findings,
        "unclassified": unclassified,
    }


def _parse_repos(values: list[str]) -> dict[str, pathlib.Path]:
    repos = {"dotfiles": _REPO, "glatasks": pathlib.Path.home() / "glatasks"}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path:
            raise _invalid_input(f"--repoは<名前>=<絶対パス>で指定する: {value}")
        repos[name] = pathlib.Path(path)
    return repos


def _cleanup_retained_environment(worktree: pathlib.Path) -> str:
    try:
        registered = _git(worktree, "worktree", "list", "--porcelain")
        if f"worktree {worktree}" not in registered.splitlines():
            return f"登録を確認できないため環境を保持: {worktree}"
        result = resources.cleanup_regenerable(worktree, references=functools.cache(resources.process_references))
        return json.dumps(result, ensure_ascii=False)
    except (OSError, RuntimeError) as error:
        return f"再生成環境の回収を保留: {error}"


def _cleanup_scored(case: _Case, table: pathlib.Path, *, retain: bool) -> dict[str, str]:
    worktree = table.resolve().parent / "worktree"
    if not worktree.exists():
        return {"status": "absent"}
    if worktree.parent.name != _case_dir_name(case):
        return {
            "status": "retained",
            "reason": (
                f"{worktree}: 現行の事例ディレクトリ名と異なり、準備時の対象と確認できないため保持。"
                "git worktree listで登録元を調べ、準備時の対象コミットと事例IDを照合する"
            ),
        }
    if not (worktree / ".git").is_file():
        return {"status": "retained", "reason": "評価用worktreeの配置を確認できない"}
    if retain:
        return {"status": "retained", "reason": "後続参照あり。" + _cleanup_retained_environment(worktree)}
    try:
        trial_id = worktree.with_name(_TRIAL_ID_FILE)
        if trial_id.exists():
            cleanup = trial_worktree.finish(trial_id.read_text(encoding="ascii").strip(), consumed=True, expected_path=worktree)
            return {"status": "removed"} if cleanup.removed else {"status": "retained", "reason": cleanup.reason}
        common = pathlib.Path(_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        _git(common, "worktree", "remove", str(worktree))
    except (OSError, RuntimeError, ValueError) as error:
        return {"status": "retained", "reason": str(error) + "。" + _cleanup_retained_environment(worktree)}
    return {"status": "removed"}


def _select(cases: list[_Case], ids: list[str]) -> list[_Case]:
    if not ids:
        return cases
    known = {case.id: case for case in cases}
    unknown = [value for value in ids if value not in known]
    if unknown:
        raise _invalid_input(f"評価セットに無い事例ID: {', '.join(unknown)}。{CASES_PATH}と参照先の`id`から選ぶ")
    return [known[value] for value in ids]


def _run_changes(args: argparse.Namespace) -> int:
    changes = [
        change for change in review_eval_changes.load_changes(review_eval_changes.CHANGES_PATH) if change.role == args.role
    ]
    if unknown := sorted(set(args.case) - {change.id for change in changes}):
        raise _invalid_input(f"評価セットのchangesに、{args.role}の題材として無いID: {', '.join(unknown)}")
    if (args.judge_model or args.model).startswith(review_eval_changes.AGY):
        raise _invalid_input("判定はClaudeで行う。--judge-modelにClaudeのモデル名を指定する")
    reviewer = review_eval_changes.Reviewer(
        args.model, args.effort, args.norms, args.private_notes, args.judge_model or args.model
    )
    selected = [
        change
        for change in changes
        if (not args.case or change.id in args.case) and (args.group is None or change.group == args.group)
    ]
    results, failures = review_eval_changes.run(selected, reviewer, _REPO, args.out, args.parallel)
    for result in results:
        print(json.dumps(result, ensure_ascii=False))
    print(json.dumps({"total": review_eval_changes.summarize(results)}, ensure_ascii=False))
    for case, reason in failures.items():
        print(f"{case}の評価に失敗したため、合計に含めていない: {reason}", file=sys.stderr)
    if failures:
        print("同じ引数で再実行すると、終わった題材の結果を使い、失敗した題材だけを評価する", file=sys.stderr)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="事例の作業ツリーと計画を再構成し、レビュー担当の起動値をJSON Linesで出す")
    prep.add_argument("--out", required=True, type=pathlib.Path, help="準備物を置くディレクトリの絶対パス")
    prep.add_argument("--case", action="append", default=[], help="対象の事例ID（反復指定。省略時は全件）")
    prep.add_argument("--repo", action="append", default=[], help="<名前>=<絶対パス>。省略時はdotfilesと~/glatasks")
    prep.add_argument("--private-notes", type=pathlib.Path, default=pathlib.Path.home() / "private-notes")
    sc = sub.add_parser(
        "score", help="投入前レビューの返却原文か他のレビューのレビュー指摘管理表を採点し、事例別の結果と合計をJSON Linesで出す"
    )
    sc.add_argument(
        "--result",
        action="append",
        required=True,
        help="<事例ID>=<絶対パス>（反復指定）。投入前レビューは単一原稿の返却原文、他の役割はレビュー指摘管理表を指定する",
    )
    sc.add_argument("--retain-worktree", action="store_true", help="後続参照のため評価worktreeを保持する")
    st = sub.add_parser("store", help="評価用の計画をprivate-notesへ保存し、事例定義のfixturesへ書く値をJSONで出す")
    st.add_argument("--case", required=True, help="対象の事例ID")
    st.add_argument("--plan", required=True, type=pathlib.Path, help="評価用の計画の絶対パス")
    st.add_argument("--private-notes", type=pathlib.Path, default=pathlib.Path.home() / "private-notes")
    ch = sub.add_parser(
        "changes",
        help="後で不具合が見つかった過去の変更を隔離した場所でレビューさせ、見つけた件数を出す（利用枠を使う。Linuxだけ）",
    )
    ch.add_argument("--out", required=True, type=pathlib.Path, help="出力先の絶対パス。同じ条件の結果があれば再利用する")
    ch.add_argument("--case", action="append", default=[], help="対象の題材ID（反復指定。省略時は全件）")
    ch.add_argument(
        "--role", choices=review_eval_changes.ROLES, default=review_eval_changes.EXEC_REVIEW, help="読ませるレビューの役割"
    )
    ch.add_argument(
        "--group", choices=review_eval_changes.GROUPS, help="直しの案作りに使う題材か、案を確かめる題材（省略時は両方）"
    )
    ch.add_argument("--norms", type=pathlib.Path, default=_REPO, help="レビューの手順書を読む作業ツリー")
    ch.add_argument("--model", required=True, help="Claudeのモデル名か、agy:<agyのモデル名>")
    ch.add_argument("--judge-model", help="同じ不具合かを判定するモデル（省略時は--model。モデルを比べる時は固定する）")
    ch.add_argument("--effort", default="medium")
    ch.add_argument("--parallel", type=int, default=2)
    ch.add_argument("--private-notes", type=pathlib.Path, default=pathlib.Path.home() / "private-notes")
    args = parser.parse_args(argv)
    try:
        if args.command == "changes":
            return _run_changes(args)
        cases = load_cases()
        if args.command == "prepare":
            repos = _parse_repos(args.repo)
            for case in _select(cases, args.case):
                print(
                    json.dumps(prepare(case, out=args.out, repos=repos, private_notes=args.private_notes), ensure_ascii=False)
                )
            return 0
        if args.command == "store":
            case = _select(cases, [args.case])[0]
            result = store(case, private_notes=args.private_notes, plan=args.plan)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        totals = {"detected": 0, "missed": 0, "false_findings": 0, "unclassified": 0}
        for value in args.result:
            case_id, separator, path = value.partition("=")
            if not separator:
                raise _invalid_input(f"--resultは<事例ID>=<絶対パス>で指定する: {value}")
            case = _select(cases, [case_id])[0]
            result = score(case, pathlib.Path(path))
            pathlib.Path(path).with_suffix(".score.json").write_text(
                json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            cleanup = _cleanup_scored(case, pathlib.Path(path), retain=args.retain_worktree or bool(result["unclassified"]))
            if cleanup["status"] == "retained":
                print(f"評価worktreeを保持: {cleanup['reason']}", file=sys.stderr)
            totals["detected"] += len(result["detected"])
            totals["missed"] += len(result["missed"])
            totals["false_findings"] += len(result["false_findings"])
            totals["unclassified"] += len(result["unclassified"])
            print(json.dumps(result, ensure_ascii=False))
        print(json.dumps({"total": totals}, ensure_ascii=False))
        return 0
    except ActionableError as error:
        print(f"失敗: {error.message}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, ManagedTempError) as error:
        print(f"失敗: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
